"""Tests for checkout service rules, confirmation dialog, and no-JS confirm page (EKM-26, R-025)."""

import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.urls import reverse

from core.models import KostLocation, Room
from finance.models import Invoice
from finance.payments import checkout
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User


@pytest.mark.django_db
class TestCheckoutSeam:
    """Unit tests on finance.payments.checkout (R-025)."""

    def setup_method(self) -> None:
        self.loc = KostLocation.objects.create(
            name="Kost Ancol",
            address="Jl. Ancol",
            billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE.value,
            bills_electricity=True,
        )
        self.other_loc = KostLocation.objects.create(
            name="Kost Kana",
            address="Jl. Kana",
            billing_mode=KostLocation.BillingMode.SIMULTANEOUS.value,
            bills_electricity=False,
        )
        self.room = Room.objects.create(
            kost_location=self.loc, room_number="A-01", price_monthly=Decimal("1500000.00")
        )
        self.staff = User.objects.create_user(username="staff_co", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.loc)
        self.other_staff = User.objects.create_user(
            username="staff_other", password="x", is_staff=True
        )
        AdminProfile.objects.create(user=self.other_staff, assigned_location=self.other_loc)

        self.tenant = Tenant.objects.create(
            full_name="Siti Aminah",
            phone_number="081234567890",
            emergency_contact_phone="081298765432",
        )
        self.contract = TenantContract.objects.create(
            tenant=self.tenant,
            room=self.room,
            start_date=date(2026, 8, 1),
            monthly_rent_amount=Decimal("1500000.00"),
            is_active=True,
        )

    def test_checkout_succeeds_when_all_invoices_paid_and_uses_jakarta_date_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        Invoice.objects.create(
            contract=self.contract,
            billing_period_start=date(2026, 10, 1),
            due_date=date(2026, 10, 11),
            base_rent_amount=Decimal("1500000.00"),
            status="LUNAS",
        )
        # 2026-10-31 18:00 UTC == 2026-11-01 01:00 Asia/Jakarta
        utc_dt = datetime(2026, 10, 31, 18, 0, tzinfo=UTC)
        with (
            caplog.at_level(logging.INFO, logger="security"),
            patch("django.utils.timezone.now", return_value=utc_dt),
        ):
            updated = checkout(self.contract, by=self.staff)

        assert updated.is_active is False
        assert updated.end_date == date(2026, 11, 1)
        assert not TenantContract.objects.filter(room=self.room, is_active=True).exists()
        assert Invoice.objects.filter(contract=self.contract).count() == 1
        assert any("TENANT_CHECKOUT" in r.message for r in caplog.records)

    @pytest.mark.parametrize(
        "blocking_status", ["BELUM_LUNAS", "TELAT_BAYAR", "MENUNGGU_VERIFIKASI"]
    )
    def test_checkout_refused_for_open_invoice_and_names_blocking_months(
        self, blocking_status: str
    ) -> None:
        Invoice.objects.create(
            contract=self.contract,
            billing_period_start=date(2026, 9, 1),
            due_date=date(2026, 9, 11),
            base_rent_amount=Decimal("1500000.00"),
            status="LUNAS",
        )
        Invoice.objects.create(
            contract=self.contract,
            billing_period_start=date(2026, 10, 1),
            due_date=date(2026, 10, 11),
            base_rent_amount=Decimal("1500000.00"),
            status=blocking_status,
        )
        Invoice.objects.create(
            contract=self.contract,
            billing_period_start=date(2026, 11, 1),
            due_date=date(2026, 11, 11),
            base_rent_amount=Decimal("1500000.00"),
            status="TELAT_BAYAR",
        )

        with pytest.raises(ValidationError) as exc_info:
            checkout(self.contract, by=self.staff)

        msg = " ".join(exc_info.value.messages)
        assert "Oktober 2026" in msg
        assert "November 2026" in msg
        assert "September 2026" not in msg
        self.contract.refresh_from_db()
        assert self.contract.is_active is True
        assert self.contract.end_date is None

    def test_checkout_rejects_staff_from_other_location_and_inactive_contract(self) -> None:
        with pytest.raises(PermissionDenied):
            checkout(self.contract, by=self.other_staff)

        self.contract.is_active = False
        self.contract.save()
        with pytest.raises(ValidationError):
            checkout(self.contract, by=self.staff)


@pytest.mark.django_db
class TestCheckoutViewsAndDialog:
    """View, scoping, in-page <dialog>, and no-JS confirm page tests (EKM-26, R-025)."""

    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def setup_method(self) -> None:
        self.loc_a = KostLocation.objects.create(
            name="Kost Ancol",
            address="Jl. Ancol",
            billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE.value,
            bills_electricity=True,
        )
        self.loc_b = KostLocation.objects.create(
            name="Kost Kana",
            address="Jl. Kana",
            billing_mode=KostLocation.BillingMode.SIMULTANEOUS.value,
            bills_electricity=False,
        )
        self.room_a = Room.objects.create(
            kost_location=self.loc_a, room_number="A-01", price_monthly=Decimal("1500000.00")
        )
        self.room_b = Room.objects.create(
            kost_location=self.loc_b, room_number="K-01", price_monthly=Decimal("1400000.00")
        )
        self.tenant_a = Tenant.objects.create(
            full_name="Penghuni Ancol",
            phone_number="081234567890",
            emergency_contact_phone="081298765432",
        )
        self.contract_a = TenantContract.objects.create(
            tenant=self.tenant_a,
            room=self.room_a,
            start_date=date(2026, 8, 1),
            monthly_rent_amount=Decimal("1500000.00"),
            is_active=True,
        )
        self.tenant_b = Tenant.objects.create(
            full_name="Penghuni Kana",
            phone_number="081334567890",
            emergency_contact_phone="081398765432",
        )
        self.contract_b = TenantContract.objects.create(
            tenant=self.tenant_b,
            room=self.room_b,
            start_date=date(2026, 8, 1),
            monthly_rent_amount=Decimal("1400000.00"),
            is_active=True,
        )
        self.staff_a = User.objects.create_user(username="staff_coa", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff_a, assigned_location=self.loc_a)
        self.staff_client = Client()
        self.staff_client.force_login(self.staff_a)

    def test_tenant_list_has_dialog_and_no_js_confirm_link(self) -> None:
        resp = self.staff_client.get(reverse("tenant_list"))
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        confirm_url = reverse("tenant_checkout_confirm", args=[self.tenant_a.pk])
        assert "<dialog" in body
        assert confirm_url in body

    def test_confirm_page_names_tenant_and_room_and_blocks_foreign_staff(self) -> None:
        resp = self.staff_client.get(reverse("tenant_checkout_confirm", args=[self.tenant_a.pk]))
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "Penghuni Ancol" in body
        assert "A-01" in body
        assert reverse("tenant_checkout", args=[self.tenant_a.pk]) in body
        for cdn in ("cdn.jsdelivr.net", "cdnjs.cloudflare.com"):
            assert cdn not in body

        foreign_resp = self.staff_client.get(
            reverse("tenant_checkout_confirm", args=[self.tenant_b.pk])
        )
        assert foreign_resp.status_code == 404

    def test_post_checkout_with_unpaid_invoice_names_blocking_month_in_message(self) -> None:
        Invoice.objects.create(
            contract=self.contract_a,
            billing_period_start=date(2026, 10, 1),
            due_date=date(2026, 10, 11),
            base_rent_amount=Decimal("1500000.00"),
            status="BELUM_LUNAS",
        )
        resp = self.staff_client.post(
            reverse("tenant_checkout", args=[self.tenant_a.pk]), follow=True
        )
        assert resp.status_code == 200
        assert "Oktober 2026" in resp.content.decode("utf-8")
        self.contract_a.refresh_from_db()
        assert self.contract_a.is_active is True

    def test_post_checkout_when_all_paid_frees_room_plate_in_room_list(self) -> None:
        Invoice.objects.create(
            contract=self.contract_a,
            billing_period_start=date(2026, 10, 1),
            due_date=date(2026, 10, 11),
            base_rent_amount=Decimal("1500000.00"),
            status="LUNAS",
        )
        resp = self.staff_client.post(
            reverse("tenant_checkout", args=[self.tenant_a.pk]), follow=True
        )
        assert resp.status_code == 200
        self.contract_a.refresh_from_db()
        assert self.contract_a.is_active is False

        rooms_resp = self.staff_client.get(reverse("room_list"))
        assert rooms_resp.status_code == 200
        assert "Kosong" in rooms_resp.content.decode("utf-8")
