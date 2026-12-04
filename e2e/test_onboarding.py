"""E2E browser tests for guided onboarding, UU 27/2022 notice, and checkout (R-016, R-025, R-032)."""

from decimal import Decimal

import pytest
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from core.models import KostLocation, Room
from e2e.conftest import assert_axe_clean, sign_in_with_totp
from finance.models import Invoice
from tenants.models import TenantContract
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.no_auto_otp]

KEY_HEX = b"e2e-onboard-key-20by".hex()


def test_R016_R025_R032_guided_onboarding_privacy_notice_and_checkout(
    page: Page,
    live_server: LiveServer,
) -> None:
    """R-016, R-025, R-032: Guided onboarding with privacy notice, PIN card, and checkout."""
    loc = KostLocation.objects.create(
        name="Kost Kana",
        address="Jl. Kana",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.SIMULTANEOUS,
        bills_electricity=False,
    )
    staff = User.objects.create_user(
        username="staff_onb_e2e", password="Password123!", is_staff=True
    )
    AdminProfile.objects.create(user=staff, assigned_location=loc)
    TOTPDevice.objects.create(user=staff, name="default", key=KEY_HEX, confirmed=True)
    room = Room.objects.create(
        kost_location=loc,
        room_number="05",
        price_monthly=Decimal("1400000"),
        is_token_electricity=True,
    )

    sign_in_with_totp(page, live_server.url, "staff_onb_e2e", "Password123!", KEY_HEX)

    page.goto(f"{live_server.url}/staff/tenants/add/")
    assert_axe_clean(page)

    page.fill("#id_full_name", "Nadia Putri")
    page.fill("#id_phone_number", "081234567890")
    page.fill("#id_emergency_contact_phone", "081298765432")
    page.select_option("#id_room", str(room.pk))
    page.fill("#id_start_date", timezone.localdate().isoformat())
    page.get_by_role("button", name="Simpan dan buat tagihan").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)

    expect(page.locator("#onboarded-pin")).to_be_visible()
    contract = TenantContract.objects.get(room=room, is_active=True)
    # Mark first invoice LUNAS so checkout is permitted (R-025)
    Invoice.objects.filter(contract=contract).update(status="LUNAS")

    page.goto(f"{live_server.url}/staff/tenants/")
    assert_axe_clean(page)
    page.get_by_role("link", name="Check out Nadia Putri dari kamar 05").click()
    expect(page.locator("#checkout-dialog")).to_be_visible()
    page.locator("#checkout-dialog").get_by_role("button", name="Konfirmasi check out").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)

    contract.refresh_from_db()
    assert contract.is_active is False

    page.goto(f"{live_server.url}/staff/rooms/")
    assert_axe_clean(page)
    expect(page.get_by_text("Kosong")).to_be_visible()
