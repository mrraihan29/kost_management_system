"""Tests for Owner home per-location summary and routing (EKM-31, R-028, R-001, R-026)."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import KostLocation, Room
from core.queue import owner_home
from finance import income
from finance.income import income_this_month_by_location
from finance.models import Invoice, Payment
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User


@pytest.mark.django_db
class TestOwnerHomeSummary:
    """Slice 1: grouped per-location summary, cash-basis income, and role enforcement."""

    def setup_method(self) -> None:
        self.ancol = KostLocation.objects.create(name="Kost Ancol", address="Jl. A")
        self.kana = KostLocation.objects.create(name="Kost Kana", address="Jl. K")
        self.owner = User.objects.create_superuser(username="owner_oh", email="", password="x")
        self.staff = User.objects.create_user(username="staff_oh", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.ancol)
        self.unassigned = User.objects.create_user(username="noloc_oh", password="x", is_staff=True)
        self._n = 0

    def _contract(self, room: Room, name: str, *, active: bool = True) -> TenantContract:
        self._n += 1
        tenant = Tenant.objects.create(
            full_name=name, phone_number="081234567890", emergency_contact_phone="0812"
        )
        return TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal("1500000"),
            payment_pin=f"{300000 + self._n}",
            is_active=active,
        )

    def _invoice(self, contract: TenantContract, amount: str, status: str, period: date) -> Invoice:
        inv = Invoice.objects.create(
            contract=contract,
            billing_period_start=period,
            due_date=period + timedelta(days=10),
            base_rent_amount=Decimal(amount),
        )
        Invoice.objects.filter(pk=inv.pk).update(status=status)
        inv.refresh_from_db()
        return inv

    def _pay(self, invoice: Invoice, status: str, verified_at: datetime | None = None) -> Payment:
        p = Payment.objects.create(invoice=invoice, payment_proof_file="payment_proofs/p.jpg")
        Payment.objects.filter(pk=p.pk).update(
            status=status,
            verified_at=verified_at,
            rejection_note="Buram" if status == "REJECTED" else None,
        )
        p.refresh_from_db()
        return p

    def test_summary_per_location_and_totals_with_bounded_queries(self) -> None:
        now = timezone.localtime()
        this_month = now.date().replace(day=1)
        prev_month = (this_month - timedelta(days=1)).replace(day=1)
        prev_verified = timezone.make_aware(datetime.combine(prev_month, datetime.min.time()))

        # Ancol: 3 rooms (2 occupied, 1 empty)
        r_a1 = Room.objects.create(
            kost_location=self.ancol, room_number="A-01", price_monthly=Decimal("1500000")
        )
        r_a2 = Room.objects.create(
            kost_location=self.ancol, room_number="A-02", price_monthly=Decimal("1500000")
        )
        Room.objects.create(
            kost_location=self.ancol, room_number="A-03", price_monthly=Decimal("1500000")
        )
        c_a1 = self._contract(r_a1, "Ani")
        c_a2 = self._contract(r_a2, "Budi")
        c_a_old = self._contract(r_a1, "Lama", active=False)

        # Previous-month invoice verified THIS month counts toward this month's cash income
        inv_a_paid = self._invoice(c_a1, "1500000", "LUNAS", prev_month)
        self._pay(inv_a_paid, "APPROVED", now)
        # Paid last month does NOT count this month
        inv_a_old = self._invoice(c_a_old, "1200000", "LUNAS", prev_month)
        self._pay(inv_a_old, "APPROVED", prev_verified)
        # Rejected payment does NOT count
        inv_a_wait = self._invoice(c_a2, "1600000", "MENUNGGU_VERIFIKASI", this_month)
        self._pay(inv_a_wait, "REJECTED", now)
        # Invoice with 2 pending proofs counts once
        self._pay(inv_a_wait, "PENDING")
        self._pay(inv_a_wait, "PENDING")
        # Late invoice on active contract counts; on inactive contract does not
        self._invoice(c_a1, "1500000", "TELAT_BAYAR", this_month)
        self._invoice(c_a_old, "1500000", "TELAT_BAYAR", this_month)

        # Kana: 2 rooms (1 occupied, 1 empty), 1 approved this month, 2 late
        r_k1 = Room.objects.create(
            kost_location=self.kana, room_number="K-01", price_monthly=Decimal("1400000")
        )
        Room.objects.create(
            kost_location=self.kana, room_number="K-02", price_monthly=Decimal("1400000")
        )
        c_k1 = self._contract(r_k1, "Citra")
        inv_k_paid = self._invoice(c_k1, "1400000", "LUNAS", this_month)
        self._pay(inv_k_paid, "APPROVED", now)
        self._invoice(c_k1, "1400000", "TELAT_BAYAR", prev_month)

        by_loc = income_this_month_by_location()
        assert by_loc == {self.ancol.pk: Decimal("1500000"), self.kana.pk: Decimal("1400000")}

        with CaptureQueriesContext(connection) as queries:
            summary = owner_home(self.owner)

        data_queries = [q for q in queries.captured_queries if "SAVEPOINT" not in q["sql"].upper()]
        assert len(data_queries) <= 6, [q["sql"][:110] for q in data_queries]

        assert [row.location.name for row in summary.locations] == ["Kost Ancol", "Kost Kana"]
        ancol_row, kana_row = summary.locations
        assert (
            ancol_row.occupied_rooms,
            ancol_row.total_rooms,
            ancol_row.income_this_month,
            ancol_row.proofs_waiting,
            ancol_row.late_invoices,
        ) == (2, 3, Decimal("1500000"), 1, 1)
        assert (
            kana_row.occupied_rooms,
            kana_row.total_rooms,
            kana_row.income_this_month,
            kana_row.proofs_waiting,
            kana_row.late_invoices,
        ) == (1, 2, Decimal("1400000"), 0, 1)

        assert summary.occupied_rooms == 3
        assert summary.total_rooms == 5
        assert summary.income_this_month == Decimal("2900000")
        assert summary.proofs_waiting == 1
        assert summary.late_invoices == 2

    def test_owner_home_rejects_staff_and_unassigned_users(self) -> None:
        with pytest.raises(PermissionDenied):
            owner_home(self.staff)
        with pytest.raises(PermissionDenied):
            owner_home(self.unassigned)


@pytest.mark.django_db
class TestOwnerHomeView:
    """Slice 2: Owner home rendering, location drill-down, and Staff isolation (R-028)."""

    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def setup_method(self) -> None:
        self.ancol = KostLocation.objects.create(name="Kost Ancol", address="Jl. A")
        self.kana = KostLocation.objects.create(name="Kost Kana", address="Jl. K")
        self.owner = User.objects.create_superuser(username="owner_v", email="", password="x")
        self.staff = User.objects.create_user(username="staff_v", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.ancol)

        r_a = Room.objects.create(
            kost_location=self.ancol, room_number="A-01", price_monthly=Decimal("1500000")
        )
        Room.objects.create(
            kost_location=self.kana, room_number="K-01", price_monthly=Decimal("1400000")
        )
        tenant = Tenant.objects.create(
            full_name="Siti", phone_number="081234567890", emergency_contact_phone="0812"
        )
        contract = TenantContract.objects.create(
            tenant=tenant,
            room=r_a,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal("1500000"),
            is_active=True,
        )
        inv = Invoice.objects.create(
            contract=contract,
            billing_period_start=timezone.localdate().replace(day=1),
            due_date=timezone.localdate() + timedelta(days=10),
            base_rent_amount=Decimal("1500000"),
        )
        Invoice.objects.filter(pk=inv.pk).update(status="LUNAS")
        p = Payment.objects.create(invoice=inv, payment_proof_file="payment_proofs/p.jpg")
        Payment.objects.filter(pk=p.pk).update(status="APPROVED", verified_at=timezone.now())

        self.owner_client = Client()
        self.owner_client.force_login(self.owner)
        self.staff_client = Client()
        self.staff_client.force_login(self.staff)

    def test_owner_dashboard_renders_owner_home_with_per_location_blocks_and_totals(self) -> None:
        resp = self.owner_client.get(reverse("dashboard"))
        assert resp.status_code == 200
        assert "core/owner_home.html" in [t.name for t in resp.templates]
        html = resp.content.decode()
        assert "Semua Lokasi" in html
        assert income.LABEL in html
        assert resp.context["income_this_month"] == Decimal("1500000")
        assert "Rp 1.500.000" in html
        assert "Kost Ancol" in html
        assert "Kost Kana" in html
        assert "1 dari 2 kamar" in html
        assert f"{reverse('dashboard')}?location={self.ancol.pk}" in html
        assert f"{reverse('dashboard')}?location={self.kana.pk}" in html
        for cdn in ("cdn.jsdelivr.net", "cdnjs.cloudflare.com"):
            assert cdn not in html

    def test_owner_picking_location_opens_staff_home_with_back_link(self) -> None:
        resp = self.owner_client.get(reverse("dashboard"), {"location": self.ancol.pk})
        assert resp.status_code == 200
        assert "core/dashboard.html" in [t.name for t in resp.templates]
        html = resp.content.decode()
        assert "Semua lokasi" in html
        assert f'href="{reverse("dashboard")}"' in html
        assert "A-01" in html
        assert "K-01" not in html

    def test_owner_invalid_location_param_falls_back_to_owner_home(self) -> None:
        for bad in ("abc", "999999"):
            resp = self.owner_client.get(reverse("dashboard"), {"location": bad})
            assert resp.status_code == 200
            assert "core/owner_home.html" in [t.name for t in resp.templates]

    def test_staff_always_lands_on_own_staff_home_even_with_location_param(self) -> None:
        for params in ({}, {"location": self.kana.pk}):
            resp = self.staff_client.get(reverse("dashboard"), params)
            assert resp.status_code == 200
            assert "core/dashboard.html" in [t.name for t in resp.templates]
            assert "core/owner_home.html" not in [t.name for t in resp.templates]
            html = resp.content.decode()
            assert "A-01" in html
            assert "K-01" not in html
            assert "Semua lokasi" not in html
