"""Tests for payment submit, approve and reject on the invoice page (EKM-27, R-017)."""

import importlib
import logging
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse

from core.models import KostLocation, Room
from finance.models import Invoice, Payment
from finance.payments import REASON_REQUIRED, approve, reject, submit_proof
from tenants.models import Tenant, TenantContract
from users.models import AdminProfile, User


class _AwaitingPayment:
    """One invoice awaiting verification with one pending payment."""

    def setup_method(self) -> None:
        loc = KostLocation.objects.create(
            name="Kost Ancol",
            address="Jl. Ancol",
            billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE.value,
            bills_electricity=False,
        )
        room = Room.objects.create(
            kost_location=loc, room_number="A-01", price_monthly=Decimal("1500000.00")
        )
        self.staff = User.objects.create_user(username="staff_pay", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=loc)
        tenant = Tenant.objects.create(
            full_name="Siti Aminah",
            phone_number="081234567890",
            emergency_contact_phone="081298765432",
        )
        contract = TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2026, 10, 1),
            monthly_rent_amount=Decimal("1500000.00"),
            is_active=True,
        )
        self.invoice = Invoice.objects.create(
            contract=contract,
            billing_period_start=date(2026, 11, 1),
            due_date=date(2026, 11, 11),
            base_rent_amount=Decimal("1500000.00"),
            status="MENUNGGU_VERIFIKASI",
        )
        self.payment = Payment.objects.create(
            invoice=self.invoice, payment_proof_file="payment_proofs/test.jpg"
        )

    def _refresh(self) -> None:
        self.invoice.refresh_from_db()
        self.payment.refresh_from_db()


@pytest.mark.django_db
class TestDecisionSeam(_AwaitingPayment):
    """Unit tests on finance.payments.approve / reject (R-017)."""

    @pytest.mark.parametrize("reason", ["", "   "])
    def test_reject_without_reason_changes_nothing(self, reason: str) -> None:
        with pytest.raises(ValidationError) as exc:
            reject(self.payment, by=self.staff, reason=reason)

        assert exc.value.messages == [
            "Tulis alasan penolakan agar penghuni tahu apa yang harus diperbaiki."
        ]
        assert REASON_REQUIRED == exc.value.messages[0]
        self._refresh()
        assert self.payment.status == "PENDING"
        assert self.payment.rejection_note is None
        assert self.invoice.status == "MENUNGGU_VERIFIKASI"

    @pytest.mark.parametrize(
        ("today", "expected"),
        [(date(2026, 11, 11), "BELUM_LUNAS"), (date(2026, 11, 12), "TELAT_BAYAR")],
    )
    def test_reject_records_reason_and_reopens_invoice_by_due_date(
        self, today: date, expected: str
    ) -> None:
        with patch("django.utils.timezone.localdate", return_value=today):
            reject(self.payment, by=self.staff, reason="  Nominal kurang Rp 50.000  ")

        self._refresh()
        assert self.payment.status == "REJECTED"
        assert self.payment.rejection_note == "Nominal kurang Rp 50.000"
        assert self.payment.verified_by == self.staff
        assert self.payment.verified_at is not None
        assert self.invoice.status == expected

    def test_approve_marks_paid_with_verifier(self) -> None:
        approve(self.payment, by=self.staff)

        self._refresh()
        assert self.payment.status == "APPROVED"
        assert self.payment.verified_by == self.staff
        assert self.payment.verified_at is not None
        assert self.invoice.status == "LUNAS"

    def test_second_decision_is_refused_without_writes(self) -> None:
        approve(self.payment, by=self.staff)
        with pytest.raises(ValidationError):
            reject(self.payment, by=self.staff, reason="Terlambat")
        self._refresh()
        assert self.payment.status == "APPROVED"
        assert self.payment.rejection_note is None

    @pytest.mark.parametrize("note", [None, "", "   "])
    def test_database_forbids_rejected_without_reason(self, note: str | None) -> None:
        with pytest.raises(IntegrityError), transaction.atomic():
            Payment.objects.filter(pk=self.payment.pk).update(
                status="REJECTED", rejection_note=note
            )

    def test_backfill_fills_blank_rejection_notes(self) -> None:
        # SQL TRIM strips spaces only, so a tab-only note passes the constraint yet is blank.
        Payment.objects.filter(pk=self.payment.pk).update(status="REJECTED", rejection_note="	")
        migration = importlib.import_module("finance.migrations.0009_rejection_note_required")

        migration.backfill_rejection_notes(django_apps, None)

        self._refresh()
        assert self.payment.rejection_note == "Ditolak (alasan tidak tercatat)"


@pytest.mark.django_db
class TestSubmitProof(_AwaitingPayment):
    """finance.payments.submit_proof keeps the R-015 gate and status move."""

    def test_submit_moves_invoice_to_awaiting_once(self) -> None:
        Payment.objects.all().delete()
        Invoice.objects.filter(pk=self.invoice.pk).update(status="BELUM_LUNAS")

        payment = submit_proof(self.invoice.contract, self.invoice, "payment_proofs/new.jpg")

        self.invoice.refresh_from_db()
        assert payment.status == "PENDING"
        assert self.invoice.status == "MENUNGGU_VERIFIKASI"
        with pytest.raises(ValidationError):
            submit_proof(self.invoice.contract, self.invoice, "payment_proofs/again.jpg")


@pytest.mark.django_db
class TestInvoicePageDecision(_AwaitingPayment):
    """Staff decide on the invoice detail page (R-017)."""

    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def setup_method(self) -> None:
        super().setup_method()
        self.client = Client()
        self.client.force_login(self.staff)
        self.url = reverse("invoice_detail", args=[self.invoice.pk])

    def test_page_shows_proof_amount_upload_time_and_both_actions(self) -> None:
        resp = self.client.get(self.url)

        html = resp.content.decode()
        assert resp.status_code == 200
        assert self.payment.payment_proof_file.url in html
        assert "Rp 1.500.000" in html
        assert "Diunggah" in html
        assert reverse("verify_payment", args=[self.payment.pk, "approve"]) in html
        assert reverse("verify_payment", args=[self.payment.pk, "reject"]) in html
        assert 'name="rejection_note"' in html
        assert "required" in html.split('name="rejection_note"')[1].split(">")[0]

    def test_reject_without_reason_rerenders_with_field_message(self) -> None:
        resp = self.client.post(
            reverse("verify_payment", args=[self.payment.pk, "reject"]),
            {"rejection_note": "  "},
        )

        assert resp.status_code == 400
        assert REASON_REQUIRED in resp.content.decode()
        self.payment.refresh_from_db()
        assert self.payment.status == "PENDING"

    def test_decision_returns_to_invoice_page_and_audits_with_ip(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="security"):
            resp = self.client.post(
                reverse("verify_payment", args=[self.payment.pk, "reject"]),
                {"rejection_note": "Foto buram"},
            )

        assert resp.status_code == 302
        assert resp["Location"] == self.url
        line = caplog.records[-1].getMessage()
        assert "user=staff_pay" in line
        assert "ip=127.0.0.1" in line
        assert "action=PAYMENT_REJECTED" in line
        assert f"Invoice #{self.invoice.pk}" in line
        assert "Reason: Foto buram" in line

    def test_approve_audits_decision(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="security"):
            self.client.post(reverse("verify_payment", args=[self.payment.pk, "approve"]))

        assert "action=PAYMENT_APPROVED" in caplog.records[-1].getMessage()

    def test_dashboard_and_list_link_to_invoice_page_without_prompt(self) -> None:
        for name in ("dashboard", "invoice_list"):
            html = self.client.get(reverse(name)).content.decode()
            assert self.url in html, name
            assert "/verify/" not in html, name
            assert "prompt(" not in html, name

    def test_meter_form_prefills_rate_in_a_value_the_form_accepts(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(status="BELUM_LUNAS")
        loc = self.invoice.contract.room.kost_location
        KostLocation.objects.filter(pk=loc.pk).update(bills_electricity=True)

        html = self.client.get(self.url).content.decode()

        assert 'value="1500.00"' in html
