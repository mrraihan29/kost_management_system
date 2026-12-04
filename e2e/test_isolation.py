"""E2E browser tests for location isolation and Owner-only settings (R-007, R-027)."""

from datetime import date
from decimal import Decimal

import pytest
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from core.models import KostLocation, Room
from e2e.conftest import assert_axe_clean, sign_in_with_totp
from finance.models import Invoice
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.no_auto_otp]

STAFF_KEY_HEX = b"e2e-iso-staff-20byte".hex()
OWNER_KEY_HEX = b"e2e-iso-owner-20byte".hex()


def test_R007_R027_location_isolation_and_owner_only_settings(
    page: Page,
    live_server: LiveServer,
) -> None:
    """R-007, R-027: Staff isolated to assigned location and cannot edit Owner-only settings."""
    ancol = KostLocation.objects.create(
        name="Kost Ancol",
        address="Jl. Ancol",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE,
        bills_electricity=True,
    )
    kana = KostLocation.objects.create(
        name="Kost Kana",
        address="Jl. Kana",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.SIMULTANEOUS,
        bills_electricity=False,
    )
    staff = User.objects.create_user(
        username="staff_iso_e2e", password="Password123!", is_staff=True
    )
    AdminProfile.objects.create(user=staff, assigned_location=ancol)
    TOTPDevice.objects.create(user=staff, name="default", key=STAFF_KEY_HEX, confirmed=True)

    owner = User.objects.create_superuser(
        username="owner_iso_e2e", email="o@example.com", password="Password123!"
    )
    TOTPDevice.objects.create(user=owner, name="default", key=OWNER_KEY_HEX, confirmed=True)

    r_kana = Room.objects.create(
        kost_location=kana, room_number="K1", price_monthly=Decimal("1200000")
    )
    t_kana = Tenant.objects.create(
        full_name="Penghuni Kana Rahasia",
        phone_number="081111111111",
        emergency_contact_phone="081111111112",
    )
    c_kana = TenantContract.objects.create(
        tenant=t_kana,
        room=r_kana,
        start_date=date(2026, 1, 1),
        monthly_rent_amount=Decimal("1200000"),
        is_active=True,
    )
    inv_kana = Invoice.objects.create(
        contract=c_kana,
        billing_period_start=date(2026, 2, 1),
        due_date=date(2026, 2, 11),
        base_rent_amount=Decimal("1200000"),
        status="BELUM_LUNAS",
    )

    sign_in_with_totp(page, live_server.url, "staff_iso_e2e", "Password123!", STAFF_KEY_HEX)

    page.goto(f"{live_server.url}/invoice/")
    assert_axe_clean(page)
    expect(page.get_by_text("Penghuni Kana Rahasia")).to_have_count(0)

    resp = page.goto(f"{live_server.url}/invoice/{inv_kana.pk}/")
    assert resp is not None and resp.status == 404

    page.goto(f"{live_server.url}/staff/settings/locations/{ancol.pk}/edit/")
    assert_axe_clean(page)
    expect(page.locator("input[name='billing_mode']")).to_have_count(0)
    expect(page.locator("#id_bank_account_number")).to_have_count(0)

    # Owner signs in in a clean context and sees both locations + editable settings
    owner_ctx = page.context.browser.new_context(viewport=page.viewport_size)  # type: ignore[union-attr]  # live Chromium context always has a browser
    owner_page = owner_ctx.new_page()
    try:
        sign_in_with_totp(
            owner_page, live_server.url, "owner_iso_e2e", "Password123!", OWNER_KEY_HEX
        )
        owner_page.goto(f"{live_server.url}/staff/dashboard/")
        assert_axe_clean(owner_page)
        expect(owner_page.get_by_role("heading", name="Kost Ancol")).to_be_visible()
        expect(owner_page.get_by_role("heading", name="Kost Kana")).to_be_visible()

        owner_page.goto(f"{live_server.url}/staff/settings/locations/{ancol.pk}/edit/")
        assert_axe_clean(owner_page)
        expect(owner_page.locator("input[name='billing_mode']").first).to_be_enabled()
        owner_page.fill("#id_bank_account_number", "9999888877")
        owner_page.get_by_role("button", name="Simpan").click()
        owner_page.wait_for_load_state("networkidle")
    finally:
        owner_ctx.close()

    ancol.refresh_from_db()
    assert ancol.bank_account_number == "9999888877"
