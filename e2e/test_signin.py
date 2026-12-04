"""E2E browser tests for mandatory TOTP 2FA enrolment and sign-in verification (R-031)."""

from decimal import Decimal

import pytest
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from core.models import KostLocation
from e2e.conftest import assert_axe_clean, totp_code_now
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.no_auto_otp]

ENROLLED_KEY_HEX = b"e2e-signin-key-20byt".hex()


def test_R031_totp_enrolment_and_verification_required(
    page: Page,
    live_server: LiveServer,
) -> None:
    """R-031: Unenrolled Staff enrols with QR/secret + gets 8 backup codes; enrolled Staff verifies."""
    loc = KostLocation.objects.create(
        name="Kost Ancol", address="Jl. Ancol", electricity_rate_per_kwh=Decimal("1500.00")
    )
    unenrolled = User.objects.create_user(
        username="staff_enrol_e2e", password="Password123!", is_staff=True
    )
    AdminProfile.objects.create(user=unenrolled, assigned_location=loc)

    enrolled = User.objects.create_user(
        username="staff_verify_e2e", password="Password123!", is_staff=True
    )
    AdminProfile.objects.create(user=enrolled, assigned_location=loc)
    TOTPDevice.objects.create(user=enrolled, name="default", key=ENROLLED_KEY_HEX, confirmed=True)

    # 1. Unenrolled Staff -> /accounts/otp/enrol/
    page.goto(f"{live_server.url}/accounts/login/")
    assert_axe_clean(page)
    page.fill("#id_username", "staff_enrol_e2e")
    page.fill("#id_password", "Password123!")
    page.get_by_role("button", name="Masuk", exact=True).click()

    page.wait_for_url("**/accounts/otp/enrol/**")
    assert_axe_clean(page)
    expect(page.locator("code")).to_be_visible()
    expect(page.locator("img[alt*='Kode QR']")).to_be_visible()

    device = TOTPDevice.objects.get(user=unenrolled, confirmed=False)
    page.fill("#id_token", totp_code_now(device.key))
    page.get_by_role("button", name="Aktifkan 2FA").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)
    expect(page.locator("ol li")).to_have_count(8)

    page.get_by_role("link", name="Lanjut ke beranda").click()
    page.wait_for_url("**/staff/dashboard/**")
    assert_axe_clean(page)

    # 2. Enrolled Staff in clean context -> /accounts/otp/verify/
    ctx2 = page.context.browser.new_context(viewport=page.viewport_size)  # type: ignore[union-attr]  # live Chromium context always has a browser
    page2 = ctx2.new_page()
    try:
        page2.goto(f"{live_server.url}/accounts/login/")
        page2.fill("#id_username", "staff_verify_e2e")
        page2.fill("#id_password", "Password123!")
        page2.get_by_role("button", name="Masuk", exact=True).click()

        page2.wait_for_url("**/accounts/otp/verify/**")
        assert_axe_clean(page2)
        page2.fill("#id_token", "000000")
        page2.get_by_role("button", name="Verifikasi", exact=True).click()
        assert_axe_clean(page2)
        expect(page2.locator("#id_token-err")).to_be_visible()

        page2.fill("#id_token", totp_code_now(ENROLLED_KEY_HEX))
        page2.get_by_role("button", name="Verifikasi", exact=True).click()
        page2.wait_for_url("**/staff/dashboard/**")
        assert_axe_clean(page2)
    finally:
        ctx2.close()
