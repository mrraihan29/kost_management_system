"""E2E browser tests for Staff home work queue and 375px timed walkthroughs (R-003, R-009, R-019, R-028)."""

import time
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no stubs
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from core.models import KostLocation, Room
from e2e.conftest import assert_axe_clean, make_png, sign_in_with_totp
from finance.models import Invoice, Payment
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.no_auto_otp]

KEY_HEX = b"e2e-home-key-20bytes".hex()


@pytest.fixture
def viewport_size() -> dict[str, int]:
    """Run R-003 timed phone walkthroughs at 375px."""
    return {"width": 375, "height": 812}


def test_R028_R003_R019_staff_home_verify_and_meter_under_120s(
    page: Page,
    live_server: LiveServer,
    tmp_path: Path,
) -> None:
    """R-003, R-009, R-019, R-028: Staff verifies 1 proof + records 1 meter reading at 390px under 120s."""
    loc = KostLocation.objects.create(
        name="Kost Ancol",
        address="Jl. Ancol",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE,
        bills_electricity=True,
    )
    staff = User.objects.create_user(
        username="staff_home_e2e", password="Password123!", is_staff=True
    )
    AdminProfile.objects.create(user=staff, assigned_location=loc)
    TOTPDevice.objects.create(user=staff, name="default", key=KEY_HEX, confirmed=True)

    r1 = Room.objects.create(
        kost_location=loc,
        room_number="01",
        price_monthly=Decimal("1500000"),
        is_token_electricity=True,
    )
    r2 = Room.objects.create(
        kost_location=loc,
        room_number="02",
        price_monthly=Decimal("1500000"),
        is_token_electricity=False,
    )
    t1 = Tenant.objects.create(
        full_name="Penghuni Bukti",
        phone_number="081200000001",
        emergency_contact_phone="081200000002",
    )
    t2 = Tenant.objects.create(
        full_name="Penghuni Meter",
        phone_number="081200000003",
        emergency_contact_phone="081200000004",
    )
    c1 = TenantContract.objects.create(
        tenant=t1,
        room=r1,
        start_date=date(2026, 1, 1),
        monthly_rent_amount=Decimal("1500000"),
        is_active=True,
    )
    c2 = TenantContract.objects.create(
        tenant=t2,
        room=r2,
        start_date=date(2026, 1, 1),
        monthly_rent_amount=Decimal("1500000"),
        is_active=True,
    )
    inv_verify = Invoice.objects.create(
        contract=c1,
        billing_period_start=date(2026, 2, 1),
        due_date=date(2026, 2, 11),
        base_rent_amount=Decimal("1500000"),
        status="MENUNGGU_VERIFIKASI",
    )
    png_path = make_png(tmp_path, "proof_home.png")
    Payment.objects.create(
        invoice=inv_verify,
        payment_proof_file=ContentFile(png_path.read_bytes(), name="proof_home.png"),
        status="PENDING",
    )
    inv_meter = Invoice.objects.create(
        contract=c2,
        billing_period_start=date(2026, 2, 1),
        due_date=date(2026, 2, 11),
        base_rent_amount=Decimal("1500000"),
        status="BELUM_LUNAS",
    )

    sign_in_with_totp(page, live_server.url, "staff_home_e2e", "Password123!", KEY_HEX)

    started = time.monotonic()
    page.goto(f"{live_server.url}/staff/dashboard/")
    assert_axe_clean(page)
    expect(page.get_by_role("heading", name="Tugas berikutnya")).to_be_visible()

    # 1. Verify proof
    page.goto(f"{live_server.url}/invoice/{inv_verify.pk}/")
    assert_axe_clean(page)
    page.get_by_role("button", name="Setujui").click()
    page.wait_for_load_state("networkidle")

    # 2. Record meter reading
    page.goto(f"{live_server.url}/invoice/{inv_meter.pk}/")
    assert_axe_clean(page)
    page.fill("#id_meter_reading_start", "200")
    page.fill("#id_meter_reading_end", "215")
    page.get_by_role("button", name="Hitung dan simpan").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)
    elapsed = time.monotonic() - started

    assert elapsed < 120.0, f"Staff walkthrough took {elapsed:.2f}s (budget < 120s)"
    inv_verify.refresh_from_db()
    inv_meter.refresh_from_db()
    assert inv_verify.status == "LUNAS"
    assert inv_meter.electricity_bill_amount == Decimal("22500.00")


def test_R003_tenant_pin_to_upload_under_180s(
    page: Page,
    live_server: LiveServer,
    tmp_path: Path,
) -> None:
    """R-003: Tenant PIN entry to proof upload at 390px completes under 180s."""
    loc = KostLocation.objects.create(
        name="Kost Kana",
        address="Jl. Kana",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.SIMULTANEOUS,
        bills_electricity=False,
        bank_name="BCA",
        bank_account_number="1234567890",
        bank_account_holder="Ibu Evy",
    )
    room = Room.objects.create(
        kost_location=loc,
        room_number="09",
        price_monthly=Decimal("1200000"),
        is_token_electricity=True,
    )
    tenant = Tenant.objects.create(
        full_name="Sari Dewi", phone_number="081200000009", emergency_contact_phone="081200000010"
    )
    contract = TenantContract.objects.create(
        tenant=tenant,
        room=room,
        start_date=date(2026, 1, 1),
        monthly_rent_amount=Decimal("1200000"),
        payment_pin="789012",
        is_active=True,
    )
    inv = Invoice.objects.create(
        contract=contract,
        billing_period_start=date(2026, 2, 1),
        due_date=date(2026, 2, 11),
        base_rent_amount=Decimal("1200000"),
        status="BELUM_LUNAS",
    )
    proof_path = make_png(tmp_path, "tenant_fast.png")

    started = time.monotonic()
    page.goto(f"{live_server.url}/bayar/")
    assert_axe_clean(page)
    page.select_option("#id_kost_location", str(loc.pk))
    page.fill("#id_room_number", "09")
    page.fill("#id_pin", "789012")
    page.get_by_role("button", name="Lihat tagihan saya").click()
    page.wait_for_url("**/bayar/tagihan/**")
    assert_axe_clean(page)

    with page.expect_navigation():
        page.set_input_files(f"#proof-{inv.pk}", str(proof_path))
    assert_axe_clean(page)
    elapsed = time.monotonic() - started

    assert elapsed < 180.0, f"Tenant walkthrough took {elapsed:.2f}s (budget < 180s)"
    inv.refresh_from_db()
    assert inv.status == "MENUNGGU_VERIFIKASI"
