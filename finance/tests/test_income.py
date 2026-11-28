"""Income on one basis, the payment verification date, everywhere (EKM-29, R-026)."""

import io
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import KostLocation, Room
from finance.income import costs_by_month, income, income_by_month
from finance.models import Invoice, OperationCost, Payment
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User

JKT = ZoneInfo("Asia/Jakarta")
LABEL = "Pemasukan (tanggal pembayaran diverifikasi)"


class _Ledger:
    """Two locations; helpers to create invoices paid (or not) at a given moment."""

    def setup_method(self) -> None:
        self.ancol = KostLocation.objects.create(name="Kost Ancol", address="Jl. A")
        self.kana = KostLocation.objects.create(name="Kost Kana", address="Jl. K")
        self.staff = User.objects.create_user(username="staff_inc", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.ancol)
        self._n = 0

    def _invoice(self, location: KostLocation, period: date, total: str) -> Invoice:
        self._n += 1
        room = Room.objects.create(
            kost_location=location, room_number=f"R{self._n}", price_monthly=Decimal(total)
        )
        tenant = Tenant.objects.create(
            full_name=f"Penghuni {self._n}", phone_number="0811", emergency_contact_phone="0812"
        )
        contract = TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal(total),
            payment_pin=f"{100000 + self._n}",
            is_active=True,
        )
        return Invoice.objects.create(
            contract=contract,
            billing_period_start=period,
            due_date=period.replace(day=11),
            base_rent_amount=Decimal(total),
            status="LUNAS",
        )

    def _pay(self, invoice: Invoice, status: str, at: datetime | None) -> Payment:
        return Payment.objects.create(
            invoice=invoice,
            payment_proof_file="payment_proofs/p.jpg",
            status=status,
            verified_at=at,
            rejection_note="Buram" if status == "REJECTED" else None,
        )


@pytest.mark.django_db
class TestIncomeSeam(_Ledger):
    def test_payment_verified_in_march_for_february_invoice_counts_in_march(self) -> None:
        inv = self._invoice(self.ancol, date(2026, 2, 1), "1500000")
        self._pay(inv, "APPROVED", datetime(2026, 3, 2, 9, 0, tzinfo=JKT))

        assert income(self.ancol, date(2026, 2, 1), date(2026, 3, 1)) == Decimal("0")
        assert income(self.ancol, date(2026, 3, 1), date(2026, 4, 1)) == Decimal("1500000")
        by_month = income_by_month(self.ancol, 2026)
        assert by_month[2] == Decimal("0")
        assert by_month[3] == Decimal("1500000")

    def test_month_boundary_follows_jakarta_time(self) -> None:
        inv = self._invoice(self.ancol, date(2026, 3, 1), "1000000")
        # 31 March 23:30 UTC is already 1 April in Jakarta
        self._pay(inv, "APPROVED", datetime(2026, 3, 31, 23, 30, tzinfo=ZoneInfo("UTC")))

        by_month = income_by_month(self.ancol, 2026)
        assert by_month[3] == Decimal("0")
        assert by_month[4] == Decimal("1000000")
        assert income(self.ancol, date(2026, 4, 1), date(2026, 5, 1)) == Decimal("1000000")

    def test_rejected_and_pending_never_count_and_invoice_counts_once(self) -> None:
        paid = self._invoice(self.ancol, date(2026, 5, 1), "1200000")
        self._pay(paid, "REJECTED", datetime(2026, 5, 3, tzinfo=JKT))
        self._pay(paid, "APPROVED", datetime(2026, 5, 5, tzinfo=JKT))
        waiting = self._invoice(self.ancol, date(2026, 5, 1), "900000")
        self._pay(waiting, "PENDING", None)

        assert income(self.ancol, date(2026, 5, 1), date(2026, 6, 1)) == Decimal("1200000")
        assert income_by_month(self.ancol, 2026)[5] == Decimal("1200000")

    def test_invoice_with_two_approved_payments_counts_once_at_first_approval(self) -> None:
        # Older data may hold two approvals for one invoice; it still counts once
        legacy = self._invoice(self.ancol, date(2026, 7, 1), "1000000")
        self._pay(legacy, "APPROVED", datetime(2026, 7, 4, tzinfo=JKT))
        self._pay(legacy, "APPROVED", datetime(2026, 8, 2, tzinfo=JKT))

        by_month = income_by_month(self.ancol, 2026)
        assert by_month[7] == Decimal("1000000")
        assert by_month[8] == Decimal("0")
        assert income(self.ancol, date(2026, 7, 1), date(2026, 9, 1)) == Decimal("1000000")

    def test_location_filter_and_all_locations(self) -> None:
        for loc, total in ((self.ancol, "1000000"), (self.kana, "700000")):
            inv = self._invoice(loc, date(2026, 6, 1), total)
            self._pay(inv, "APPROVED", datetime(2026, 6, 10, tzinfo=JKT))

        assert income(self.kana, date(2026, 6, 1), date(2026, 7, 1)) == Decimal("700000")
        assert income(None, date(2026, 6, 1), date(2026, 7, 1)) == Decimal("1700000")

    def test_yearly_income_and_costs_are_one_grouped_query_each(
        self, django_assert_num_queries: Any
    ) -> None:
        for month in (1, 4, 9):
            inv = self._invoice(self.ancol, date(2026, month, 1), "100000")
            self._pay(inv, "APPROVED", datetime(2026, month, 15, tzinfo=JKT))

        for month in (2, 2, 7):
            OperationCost.objects.create(
                kost_location=self.ancol,
                category="LISTRIK",
                amount=Decimal("50000"),
                description="Token",
                proof_file="operation_costs/c.jpg",
                incurred_date=date(2026, month, 5),
            )

        with django_assert_num_queries(2):
            by_month = income_by_month(self.ancol, 2026)
            cost_months = costs_by_month(self.ancol, 2026)

        assert sorted(by_month) == list(range(1, 13))
        assert sum(by_month.values()) == Decimal("300000")
        assert cost_months[2] == Decimal("100000")
        assert cost_months[7] == Decimal("50000")


@pytest.mark.django_db
class TestIncomeAgreesEverywhere(_Ledger):
    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def _seed_this_month(self) -> datetime:
        now = timezone.localtime()
        this_month = now.date().replace(day=1)
        earlier = date(now.year - 1, 12, 1)
        # An older invoice paid now, a current one paid now, one rejected, one elsewhere
        for period, total in ((earlier, "1500000"), (this_month, "1250000")):
            self._pay(self._invoice(self.ancol, period, total), "APPROVED", now)
        self._pay(self._invoice(self.ancol, this_month, "999000"), "REJECTED", now)
        self._pay(self._invoice(self.kana, this_month, "800000"), "APPROVED", now)
        return now

    def _three_numbers(self, client: Client, location: KostLocation | None) -> list[Decimal]:
        now = timezone.localtime()
        dash_q = {"location": location.pk} if location else {}
        report_q: dict[str, Any] = {"year": now.year}
        if location:
            report_q["kost_location"] = location.pk
        dashboard = client.get(reverse("dashboard"), dash_q)
        report = client.get(reverse("finance_report"), report_q)
        export = client.get(reverse("export_finance_excel"), report_q)
        ws = openpyxl.load_workbook(io.BytesIO(export.content))["Ringkasan Bulanan"]
        assert ws.cell(row=1, column=2).value == LABEL
        for resp in (dashboard, report):
            assert LABEL in resp.content.decode()
        return [
            dashboard.context["income_this_month"],
            Decimal(str(report.context["monthly_data"][now.month - 1]["income"])),
            Decimal(str(ws.cell(row=now.month + 1, column=2).value)),
        ]

    def test_staff_dashboard_report_and_export_agree_for_the_same_month(self) -> None:
        self._seed_this_month()
        client = Client()
        client.force_login(self.staff)

        assert self._three_numbers(client, None) == [Decimal("2750000")] * 3

    @pytest.mark.parametrize(("pick", "expected"), [("kana", "800000"), (None, "3550000")])
    def test_owner_numbers_agree_per_location_and_overall(
        self, pick: str | None, expected: str
    ) -> None:
        self._seed_this_month()
        owner = User.objects.create_superuser(username="owner_inc", email="", password="x")
        client = Client()
        client.force_login(owner)
        location = self.kana if pick == "kana" else None

        assert self._three_numbers(client, location) == [Decimal(expected)] * 3

    def test_report_query_count_does_not_grow_with_months(
        self, django_assert_num_queries: Any
    ) -> None:
        client = Client()
        client.force_login(self.staff)
        url = reverse("finance_report")
        self._pay(
            self._invoice(self.ancol, date(2026, 1, 1), "100"),
            "APPROVED",
            datetime(2026, 1, 9, tzinfo=JKT),
        )
        with CaptureQueriesContext(connection) as one_month:
            client.get(url, {"year": 2026})
        for month in range(2, 13):
            inv = self._invoice(self.ancol, date(2026, month, 1), "100")
            self._pay(inv, "APPROVED", datetime(2026, month, 9, tzinfo=JKT))
        with django_assert_num_queries(len(one_month.captured_queries)):
            client.get(url, {"year": 2026})
