"""E2E browser tests for tenant portal proof upload and staff payment verification (R-017, R-018, R-021, R-022, R-032)."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from core.models import KostLocation, Room
from e2e.conftest import assert_axe_clean, make_png, sign_in_with_totp
from finance.models import Invoice
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.no_auto_otp]

KEY_HEX = b"e2e-verify-key-20byt".hex()


def _seed_portal_case() -> tuple[KostLocation, User, TenantContract, Invoice, Invoice]:
    loc = KostLocation.objects.create(
        name="Kost UNS",
        address="Jl. Sutami",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.SIMULTANEOUS,
        bills_electricity=False,
        bank_name="BCA",
        bank_account_number="8888123456",
        bank_account_holder="Ibu Evy",
    )
    staff = User.objects.create_user(
        username="staff_ver_e2e", password="Password123!", is_staff=True
    )
    AdminProfile.objects.create(user=staff, assigned_location=loc)
    TOTPDevice.objects.create(user=staff, name="default", key=KEY_HEX, confirmed=True)

    room = Room.objects.create(
        kost_location=loc,
        room_number="12",
        price_monthly=Decimal("1300000"),
        is_token_electricity=True,
    )
    tenant = Tenant.objects.create(
        full_name="Tono Prasetyo",
        phone_number="081234567890",
        emergency_contact_phone="081298765432",
    )
    contract = TenantContract.objects.create(
        tenant=tenant,
        room=room,
        start_date=date(2026, 1, 1),
        monthly_rent_amount=Decimal("1300000"),
        payment_pin="654321",
        is_active=True,
    )
    inv_old = Invoice.objects.create(
        contract=contract,
        billing_period_start=date(2026, 2, 1),
        due_date=date(2026, 2, 11),
        base_rent_amount=Decimal("1300000"),
        status="BELUM_LUNAS",
    )
    inv_new = Invoice.objects.create(
        contract=contract,
        billing_period_start=date(2026, 3, 1),
        due_date=date(2026, 3, 11),
        base_rent_amount=Decimal("1300000"),
        status="BELUM_LUNAS",
    )
    return loc, staff, contract, inv_old, inv_new


def test_R018_R021_R022_R032_tenant_portal_bank_details_and_proof_upload(
    page: Page,
    live_server: LiveServer,
    tmp_path: Path,
) -> None:
    """R-018, R-021, R-022, R-032: Tenant PIN sign-in, bank info, oldest-first list, and proof upload."""
    loc, _, _, inv_old, inv_new = _seed_portal_case()
    proof_file = make_png(tmp_path, "bukti1.png")

    page.goto(f"{live_server.url}/bayar/")
    assert_axe_clean(page)
    page.select_option("#id_kost_location", str(loc.pk))
    page.fill("#id_room_number", "12")
    page.fill("#id_pin", "654321")
    page.get_by_role("button", name="Lihat tagihan saya").click()

    page.wait_for_url("**/bayar/tagihan/**")
    assert_axe_clean(page)
    expect(page.get_by_text("Foto KTP dihapus 30 hari setelah Anda keluar")).to_be_visible()
    expect(page.locator("#bank-number")).to_contain_text("8888123456")
    # Oldest invoice appears first
    headings = page.locator("article h2").all_text_contents()
    assert len(headings) == 2
    assert "Februari" in headings[0] and "Maret" in headings[1]

    with page.expect_navigation():
        page.set_input_files(f"#proof-{inv_old.pk}", str(proof_file))
    assert_axe_clean(page)

    inv_old.refresh_from_db()
    inv_new.refresh_from_db()
    assert inv_old.status == "MENUNGGU_VERIFIKASI"
    assert inv_new.status == "BELUM_LUNAS"


def test_R017_staff_reject_needs_reason_and_approve_marks_lunas(
    page: Page,
    live_server: LiveServer,
    tmp_path: Path,
) -> None:
    """R-017: Staff rejects with reason, tenant re-uploads, staff approves to LUNAS."""
    loc, _, contract, inv_old, _ = _seed_portal_case()
    proof1 = make_png(tmp_path, "p1.png")
    proof2 = make_png(tmp_path, "p2.png")

    # Tenant uploads first proof
    page.goto(f"{live_server.url}/bayar/")
    page.select_option("#id_kost_location", str(loc.pk))
    page.fill("#id_room_number", "12")
    page.fill("#id_pin", contract.payment_pin)
    page.get_by_role("button", name="Lihat tagihan saya").click()
    page.wait_for_url("**/bayar/tagihan/**")
    with page.expect_navigation():
        page.set_input_files(f"#proof-{inv_old.pk}", str(proof1))

    # Staff rejects with reason
    sign_in_with_totp(page, live_server.url, "staff_ver_e2e", "Password123!", KEY_HEX)
    page.goto(f"{live_server.url}/invoice/{inv_old.pk}/")
    assert_axe_clean(page)
    page.fill("#rejection_note", "Foto buram, nominal tidak terbaca")
    page.get_by_role("button", name="Tolak").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)

    inv_old.refresh_from_db()
    assert inv_old.status in ("BELUM_LUNAS", "TELAT_BAYAR")

    # Tenant sees rejection reason and re-uploads
    page.goto(f"{live_server.url}/bayar/")
    page.select_option("#id_kost_location", str(loc.pk))
    page.fill("#id_room_number", "12")
    page.fill("#id_pin", contract.payment_pin)
    page.get_by_role("button", name="Lihat tagihan saya").click()
    page.wait_for_url("**/bayar/tagihan/**")
    assert_axe_clean(page)
    expect(page.get_by_text("Foto buram, nominal tidak terbaca")).to_be_visible()
    with page.expect_navigation():
        page.set_input_files(f"#proof-{inv_old.pk}", str(proof2))

    # Staff approves
    page.goto(f"{live_server.url}/invoice/{inv_old.pk}/")
    assert_axe_clean(page)
    page.get_by_role("button", name="Setujui").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)

    inv_old.refresh_from_db()
    assert inv_old.status == "LUNAS"
