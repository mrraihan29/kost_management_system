"""Staff home work queue and room plates (EKM-30, R-028, R-003, R-024)."""

import time
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import unquote_plus

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import KostLocation, Room
from core.queue import EMPTY_QUEUE, legend, room_plates, work_queue
from finance.models import ElectricityReading, Invoice, Payment
from tenants.models import MaintenanceTicket, Tenant, TenantContract
from users.models import AdminProfile, User


class _Kost:
    def setup_method(self) -> None:
        self.today = timezone.localdate()
        self.ancol = KostLocation.objects.create(
            name="Kost Ancol", address="Jl. A", bills_electricity=True
        )
        self.kana = KostLocation.objects.create(name="Kost Kana", address="Jl. K")
        self.staff = User.objects.create_user(username="staff_q", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.ancol)
        self._n = 0

    def _room(self, location: KostLocation, number: str, token: bool = False) -> Room:
        return Room.objects.create(
            kost_location=location,
            room_number=number,
            price_monthly=Decimal("1500000"),
            is_token_electricity=token,
        )

    def _contract(self, room: Room, name: str) -> TenantContract:
        self._n += 1
        tenant = Tenant.objects.create(
            full_name=name, phone_number="081234567890", emergency_contact_phone="0812"
        )
        return TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2025, 1, 1),
            monthly_rent_amount=Decimal("1500000"),
            payment_pin=f"{200000 + self._n}",
            is_active=True,
        )

    def _invoice(
        self, contract: TenantContract, status: str, due: date, read: bool = True
    ) -> Invoice:
        inv = Invoice.objects.create(
            contract=contract,
            billing_period_start=due.replace(day=1),
            due_date=due,
            base_rent_amount=Decimal("1500000"),
        )
        if read:
            ElectricityReading.objects.create(
                invoice=inv, meter_reading_start=0, meter_reading_end=0, rate_per_kwh=1
            )
        Invoice.objects.filter(pk=inv.pk).update(status=status)
        inv.refresh_from_db()
        return inv


@pytest.mark.django_db
class TestWorkQueue(_Kost):
    def test_queue_order_and_links(self) -> None:
        d = self.today
        # Proofs: oldest upload first
        p_new = self._invoice(
            self._contract(self._room(self.ancol, "02"), "Baru"), "MENUNGGU_VERIFIKASI", d
        )
        p_old = self._invoice(
            self._contract(self._room(self.ancol, "01"), "Lama"), "MENUNGGU_VERIFIKASI", d
        )
        Payment.objects.create(invoice=p_old, payment_proof_file="payment_proofs/a.jpg")
        Payment.objects.create(invoice=p_new, payment_proof_file="payment_proofs/b.jpg")
        # Late: most days late first
        l_4 = self._invoice(
            self._contract(self._room(self.ancol, "21"), "Agus"),
            "TELAT_BAYAR",
            d - timedelta(days=4),
        )
        l_9 = self._invoice(
            self._contract(self._room(self.ancol, "22"), "Budi"),
            "TELAT_BAYAR",
            d - timedelta(days=9),
        )
        # Meter missing: earliest cycle first. 33 days apart puts the two invoices in
        # different billing periods whatever today is; room 07 sorts first by number.
        m_late = self._invoice(
            self._contract(self._room(self.ancol, "07"), "Dimas"),
            "BELUM_LUNAS",
            d + timedelta(days=35),
            read=False,
        )
        m_early = self._invoice(
            self._contract(self._room(self.ancol, "15"), "Yoga"),
            "BELUM_LUNAS",
            d + timedelta(days=2),
            read=False,
        )
        # Reports: oldest first; finished reports do not show
        c3 = self._contract(self._room(self.ancol, "03"), "Sari")
        t_old = MaintenanceTicket.objects.create(contract=c3, title="Keran bocor", description="x")
        t_new = MaintenanceTicket.objects.create(contract=c3, title="Lampu mati", description="x")
        MaintenanceTicket.objects.create(
            contract=c3, title="Selesai", description="x", status="SELESAI"
        )

        queue = work_queue(self.staff)

        assert [t.kind for t in queue] == [
            "proof",
            "proof",
            "late",
            "late",
            "meter",
            "meter",
            "report",
            "report",
        ]
        assert [t.url for t in queue] == [
            reverse("invoice_detail", args=[p_old.pk]),
            reverse("invoice_detail", args=[p_new.pk]),
            reverse("invoice_detail", args=[l_9.pk]),
            reverse("invoice_detail", args=[l_4.pk]),
            reverse("invoice_detail", args=[m_early.pk]),
            reverse("invoice_detail", args=[m_late.pk]),
            reverse("ticket_update", args=[t_old.pk]),
            reverse("ticket_update", args=[t_new.pk]),
        ]
        assert queue[2].detail == "Telat 9 hari"

    def test_late_row_has_whatsapp_reminder_with_month_and_amount(self) -> None:
        due = date(2026, 10, 11)
        self._invoice(
            self._contract(self._room(self.ancol, "21"), "Agus Setiawan"), "TELAT_BAYAR", due
        )

        (task,) = work_queue(self.staff)

        assert task.wa_url.startswith("https://wa.me/6281234567890?text=")
        text = unquote_plus(task.wa_url.split("text=", 1)[1])
        assert "Agus Setiawan" in text
        assert "Oktober 2026" in text
        assert "Rp 1.500.000" in text

    def test_queue_is_scoped_to_the_staff_location(self) -> None:
        self._invoice(
            self._contract(self._room(self.kana, "K1"), "Lain"),
            "TELAT_BAYAR",
            self.today - timedelta(days=3),
        )

        assert work_queue(self.staff) == []
        owner = User.objects.create_superuser(username="owner_q", email="", password="x")
        assert len(work_queue(owner)) == 1
        assert work_queue(owner, location=self.ancol) == []

    def test_token_room_and_non_metered_location_never_ask_for_meter(self) -> None:
        self._invoice(
            self._contract(self._room(self.ancol, "T1", token=True), "Token"),
            "BELUM_LUNAS",
            self.today,
            read=False,
        )
        self._invoice(
            self._contract(self._room(self.kana, "K1"), "Kana"),
            "BELUM_LUNAS",
            self.today,
            read=False,
        )
        owner = User.objects.create_superuser(username="owner_q", email="", password="x")

        assert work_queue(owner) == []

    def test_late_metered_invoice_without_reading_is_a_meter_task_without_reminder(self) -> None:
        contract = self._contract(self._room(self.ancol, "07"), "Dimas")
        self._invoice(contract, "TELAT_BAYAR", self.today - timedelta(days=5), read=False)

        (task,) = work_queue(self.staff)
        (plate,) = room_plates(self.staff)

        assert task.kind == "meter"
        assert task.wa_url == ""
        assert plate.state == "meter"

    def test_invoice_with_two_pending_proofs_is_one_task(self) -> None:
        inv = self._invoice(
            self._contract(self._room(self.ancol, "12"), "Rina"), "MENUNGGU_VERIFIKASI", self.today
        )
        Payment.objects.create(invoice=inv, payment_proof_file="payment_proofs/a.jpg")
        Payment.objects.create(invoice=inv, payment_proof_file="payment_proofs/b.jpg")

        assert [t.kind for t in work_queue(self.staff)] == ["proof"]

    def test_tenant_without_phone_gets_no_whatsapp_link(self) -> None:
        contract = self._contract(self._room(self.ancol, "21"), "Agus")
        Tenant.objects.filter(pk=contract.tenant.pk).update(phone_number="")
        self._invoice(contract, "TELAT_BAYAR", self.today - timedelta(days=5))

        (task,) = work_queue(self.staff)

        assert task.wa_url == ""

    def test_report_row_plate_shows_the_rooms_real_state(self) -> None:
        contract = self._contract(self._room(self.ancol, "03"), "Sari")
        self._invoice(contract, "LUNAS", self.today)
        MaintenanceTicket.objects.create(contract=contract, title="Keran bocor", description="x")

        (task,) = work_queue(self.staff)

        assert task.kind == "report"
        assert task.plate_state == "paid"


@pytest.mark.django_db
class TestRoomPlates(_Kost):
    def test_six_states_with_priority_and_legend_counts(self) -> None:
        d = self.today
        c_wait = self._contract(self._room(self.ancol, "01"), "A")
        self._invoice(c_wait, "MENUNGGU_VERIFIKASI", d)
        self._invoice(c_wait, "TELAT_BAYAR", d - timedelta(days=40))  # wait beats late
        c_late = self._contract(self._room(self.ancol, "02"), "B")
        self._invoice(c_late, "TELAT_BAYAR", d - timedelta(days=35))
        self._invoice(c_late, "BELUM_LUNAS", d, read=False)  # late beats meter
        self._invoice(
            self._contract(self._room(self.ancol, "03"), "C"), "BELUM_LUNAS", d, read=False
        )
        self._invoice(self._contract(self._room(self.ancol, "04"), "D"), "BELUM_LUNAS", d)
        self._invoice(self._contract(self._room(self.ancol, "05"), "E"), "LUNAS", d)
        self._contract(self._room(self.ancol, "06"), "F")  # no invoice yet counts as paid
        self._room(self.ancol, "07")  # empty
        self._room(self.kana, "K1")  # other location

        plates = room_plates(self.staff)

        assert [(p.number, p.state) for p in plates] == [
            ("01", "wait"),
            ("02", "late"),
            ("03", "meter"),
            ("04", "unpaid"),
            ("05", "paid"),
            ("06", "paid"),
            ("07", "empty"),
        ]
        assert plates[0].url == reverse("room_edit", args=[Room.objects.get(room_number="01").pk])
        counts = {row.state: row.count for row in legend(plates)}
        assert counts == {"paid": 2, "wait": 1, "late": 1, "meter": 1, "unpaid": 1, "empty": 1}

    def test_checked_out_contract_leaves_the_room_empty(self) -> None:
        contract = self._contract(self._room(self.ancol, "01"), "A")
        self._invoice(contract, "TELAT_BAYAR", self.today - timedelta(days=5))
        TenantContract.objects.filter(pk=contract.pk).update(is_active=False)

        assert [p.state for p in room_plates(self.staff)] == ["empty"]


@pytest.mark.django_db
class TestStaffHome(_Kost):
    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def _client(self) -> Client:
        client = Client()
        client.force_login(self.staff)
        return client

    def test_next_task_shows_first_item_with_its_action(self) -> None:
        inv = self._invoice(
            self._contract(self._room(self.ancol, "12"), "Rina Wulandari"),
            "MENUNGGU_VERIFIKASI",
            self.today,
        )
        Payment.objects.create(invoice=inv, payment_proof_file="payment_proofs/a.jpg")
        self._invoice(
            self._contract(self._room(self.ancol, "21"), "Agus"),
            "TELAT_BAYAR",
            self.today - timedelta(days=4),
        )

        html = self._client().get(reverse("dashboard")).content.decode()

        assert "Periksa bukti transfer Rina Wulandari" in html
        assert html.index("Periksa bukti transfer Rina Wulandari") < html.index("Agus")
        assert f'href="{reverse("invoice_detail", args=[inv.pk])}"' in html
        assert "https://wa.me/" in html
        assert "Semua kamar" in html

    def test_empty_queue_says_all_rooms_are_fine(self) -> None:
        self._invoice(self._contract(self._room(self.ancol, "05"), "E"), "LUNAS", self.today)

        html = self._client().get(reverse("dashboard")).content.decode()

        assert EMPTY_QUEUE == "Tidak ada yang perlu dikerjakan. Semua kamar beres."
        assert EMPTY_QUEUE in html

    def test_eighty_rooms_with_a_year_of_invoices_is_fast_and_bounded(self) -> None:
        """R-005: 80 rooms x 12 months responds under 1000 ms with O(1) queries."""
        start = self.today.replace(day=1)
        statuses = ["LUNAS"] * 9 + ["TELAT_BAYAR", "MENUNGGU_VERIFIKASI", "BELUM_LUNAS"]
        invoices: list[Invoice] = []
        for n in range(1, 81):
            room = self._room(self.ancol, f"{n:02d}")
            if n % 7 == 0:
                continue  # some empty rooms
            contract = self._contract(room, f"Penghuni {n}")
            for m in range(12):
                period = (start - timedelta(days=31 * m)).replace(day=1)
                invoices.append(
                    Invoice(
                        contract=contract,
                        billing_period_start=period,
                        billing_period_year=period.year,
                        billing_period_month=period.month,
                        due_date=period + timedelta(days=10),
                        base_rent_amount=Decimal("1500000"),
                        total_amount=Decimal("1500000"),
                        status=statuses[(n + m) % 12],
                    )
                )
        Invoice.objects.bulk_create(invoices)
        client = self._client()
        client.get(reverse("dashboard"))  # warm caches (templates, content types)

        began = time.perf_counter()
        with CaptureQueriesContext(connection) as queries:
            resp = client.get(reverse("dashboard"))
        elapsed_ms = (time.perf_counter() - began) * 1000

        assert resp.status_code == 200
        # SAVEPOINT/RELEASE wrap the session save (SESSION_SAVE_EVERY_REQUEST); they are
        # transaction control, not data queries, so they do not count toward the budget.
        # Budget includes +1 constant PK lookup from OTPMiddleware (EKM-34).
        data_queries = [q for q in queries.captured_queries if "SAVEPOINT" not in q["sql"].upper()]
        assert len(data_queries) <= 11, [q["sql"][:110] for q in data_queries]
        assert elapsed_ms < 1000
        assert resp.content.decode().count('class="plate ') >= 80
