"""E2E browser tests for monthly billing, meter gating, and late marking (R-012, R-013, R-014, R-015, R-023, R-024)."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from core.models import KostLocation, Room
from e2e.conftest import assert_axe_clean, sign_in_with_totp
from finance.models import Invoice
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.no_auto_otp]

KEY_HEX = b"e2e-billing-key-20by".hex()


def _create_staff(username: str, location: KostLocation) -> User:
    staff = User.objects.create_user(username=username, password="Password123!", is_staff=True)
    AdminProfile.objects.create(user=staff, assigned_location=location)
    TOTPDevice.objects.create(user=staff, name="default", key=KEY_HEX, confirmed=True)
    return staff


def test_R012_R014_R024_ancol_per_room_cycle_and_meter_gating(
    page: Page,
    live_server: LiveServer,
) -> None:
    """R-002, R-012, R-014, R-024: Per-room cycle issuing and meter-reading gate."""
    today = timezone.localdate()
    ancol = KostLocation.objects.create(
        name="Kost Ancol",
        address="Jl. Ancol",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE,
        bills_electricity=True,
    )
    _create_staff("staff_ancol_e2e", ancol)
    room = Room.objects.create(
        kost_location=ancol,
        room_number="04",
        price_monthly=Decimal("1500000"),
        is_token_electricity=False,
    )
    tenant = Tenant.objects.create(
        full_name="Rani Wijaya",
        phone_number="081234567890",
        emergency_contact_phone="081298765432",
    )
    # Start date matching today's day-of-month so issue_due_invoices picks it up
    start_day = date(
        today.year - 1 if today.month == 1 else today.year,
        today.month - 1 or 12,
        min(today.day, 28),
    )
    contract = TenantContract.objects.create(
        tenant=tenant,
        room=room,
        start_date=start_day,
        monthly_rent_amount=Decimal("1500000"),
        is_active=True,
    )

    call_command("issue_due_invoices")
    inv = Invoice.objects.filter(contract=contract).order_by("-billing_period_start").first()
    assert inv is not None

    sign_in_with_totp(page, live_server.url, "staff_ancol_e2e", "Password123!", KEY_HEX)

    page.goto(f"{live_server.url}/invoice/{inv.pk}/")
    assert_axe_clean(page)
    expect(page.locator("#meter-heading")).to_be_visible()

    page.fill("#id_meter_reading_start", "100")
    page.fill("#id_meter_reading_end", "120")
    page.get_by_role("button", name="Hitung dan simpan").click()
    page.wait_for_load_state("networkidle")
    assert_axe_clean(page)

    inv.refresh_from_db()
    assert inv.electricity_bill_amount == Decimal("30000.00")
    assert inv.total_amount == Decimal("1530000.00")


def test_R013_R015_R023_simultaneous_issue_and_late_status(
    page: Page,
    live_server: LiveServer,
) -> None:
    """R-013, R-015, R-023: Simultaneous location batch issue without meter and late marking."""
    today = timezone.localdate()
    kana = KostLocation.objects.create(
        name="Kost Kana",
        address="Jl. Kana",
        electricity_rate_per_kwh=Decimal("1500.00"),
        billing_mode=KostLocation.BillingMode.SIMULTANEOUS,
        bills_electricity=False,
    )
    _create_staff("staff_kana_e2e", kana)

    for num, name in (("01", "Penghuni Satu"), ("02", "Penghuni Dua")):
        room = Room.objects.create(
            kost_location=kana,
            room_number=num,
            price_monthly=Decimal("1200000"),
            is_token_electricity=True,
        )
        t = Tenant.objects.create(
            full_name=name,
            phone_number="081200000001",
            emergency_contact_phone="081200000002",
        )
        c = TenantContract.objects.create(
            tenant=t,
            room=room,
            start_date=today - timedelta(days=40),
            monthly_rent_amount=Decimal("1200000"),
            is_active=True,
        )
        if num == "01":
            # Past-due unpaid invoice for R-023 late check
            Invoice.objects.create(
                contract=c,
                billing_period_start=today.replace(day=1) - timedelta(days=32),
                due_date=today - timedelta(days=5),
                base_rent_amount=Decimal("1200000"),
                status="BELUM_LUNAS",
            )

    call_command("mark_late_invoices")

    sign_in_with_totp(page, live_server.url, "staff_kana_e2e", "Password123!", KEY_HEX)

    page.goto(f"{live_server.url}/invoice/")
    assert_axe_clean(page)
    expect(page.get_by_text("Telat Bayar")).to_be_visible()

    page.get_by_role("link", name="Terbitkan tagihan").click()
    page.wait_for_url("**/invoice/issue/**")
    assert_axe_clean(page)
    page.get_by_role("button", name="Terbitkan tagihan").click()
    page.wait_for_url("**/invoice/**")
    assert_axe_clean(page)

    assert (
        Invoice.objects.filter(
            contract__room__kost_location=kana,
            billing_period_year=today.year,
            billing_period_month=today.month,
        ).count()
        == 2
    )
