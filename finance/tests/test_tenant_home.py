"""Tenant portal home: every unpaid invoice, per-invoice upload, bank details (EKM-28)."""

import io
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from PIL import Image

from core.models import KostLocation, Room
from finance.models import ElectricityReading, Invoice, Payment
from finance.portal import SESSION_CONTRACT_KEY
from tenants.models import MaintenanceTicket, Tenant, TenantContract

HOME_URL = "/bayar/tagihan/"


def _image_bytes(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color="blue").save(buf, format=fmt)
    return buf.getvalue()


PNG = _image_bytes("PNG")


def _png(name: str = "bukti.png", content: bytes = PNG) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, content, content_type="image/png")


@pytest.mark.django_db
class TestTenantHome:
    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any, tmp_path: Any) -> None:
        settings.MEDIA_ROOT = tmp_path
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def setup_method(self) -> None:
        cache.clear()
        self.location = KostLocation.objects.create(
            name="Kost Ancol",
            address="Jl. Ancol",
            bills_electricity=False,
            bank_name="BCA",
            bank_account_number="1234567890",
            bank_account_holder="Evy Kost Management",
        )
        room = Room.objects.create(
            kost_location=self.location, room_number="12", price_monthly=Decimal("1600000")
        )
        tenant = Tenant.objects.create(
            full_name="Rina", phone_number="0811", emergency_contact_phone="0812"
        )
        self.contract = TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2026, 8, 10),
            monthly_rent_amount=Decimal("1600000"),
            payment_pin="246810",
            is_active=True,
        )
        self.sep = self._invoice(date(2026, 9, 10), "LUNAS", "1790000")
        self.nov = self._invoice(date(2026, 11, 10), "BELUM_LUNAS", "1850000")
        self.okt = self._invoice(date(2026, 10, 10), "TELAT_BAYAR", "1820000")
        Payment.objects.create(
            invoice=self.okt,
            payment_proof_file="payment_proofs/old.jpg",
            status="REJECTED",
            rejection_note="Nominal kurang Rp 50.000",
        )
        self.client = Client()
        session = self.client.session
        session[SESSION_CONTRACT_KEY] = self.contract.pk
        session.save()

    def _invoice(self, start: date, status: str, total: str) -> Invoice:
        return Invoice.objects.create(
            contract=self.contract,
            billing_period_start=start,
            due_date=start.replace(day=20),
            base_rent_amount=Decimal(total),
            status=status,
        )

    def _html(self) -> str:
        resp = self.client.get(HOME_URL)
        assert resp.status_code == 200
        return resp.content.decode()

    def _upload_url(self, invoice: Invoice) -> str:
        return reverse("tenant_upload_proof", args=[invoice.pk])

    def test_correct_pin_lands_on_tagihan_anda(self) -> None:
        resp = Client().post(
            reverse("public_payment_step1"),
            {"kost_location": self.location.pk, "room_number": "12", "pin": "246810"},
        )

        assert resp.status_code == 302
        assert resp["Location"] == HOME_URL

    def test_pin_page_uses_design_system(self) -> None:
        html = Client().get(reverse("public_payment_step1")).content.decode()

        assert "bootstrap" not in html
        assert 'name="pin"' in html
        assert "rounded-control" in html

    def test_lists_every_unpaid_invoice_oldest_first(self) -> None:
        resp = self.client.get(HOME_URL)

        assert [c.invoice.pk for c in resp.context["open_invoices"]] == [self.okt.pk, self.nov.pk]
        html = resp.content.decode()
        assert "Anda punya 2 tagihan belum lunas" in html
        assert html.index("Tagihan Oktober 2026") < html.index("Tagihan November 2026")

    def test_metered_invoice_without_reading_is_hidden(self) -> None:
        KostLocation.objects.filter(pk=self.location.pk).update(bills_electricity=True)
        ElectricityReading.objects.create(
            invoice=self.okt, meter_reading_start=0, meter_reading_end=0, rate_per_kwh=1
        )

        resp = self.client.get(HOME_URL)

        assert [c.invoice.pk for c in resp.context["open_invoices"]] == [self.okt.pk]

    def test_upload_moves_only_that_invoice_and_keeps_tenant_signed_in(self) -> None:
        resp = self.client.post(
            self._upload_url(self.nov), {"payment_proof_file": _png()}, follow=True
        )

        self.okt.refresh_from_db()
        self.nov.refresh_from_db()
        assert resp.redirect_chain[-1][0] == HOME_URL
        assert self.nov.status == "MENUNGGU_VERIFIKASI"
        assert self.okt.status == "TELAT_BAYAR"
        html = resp.content.decode()
        assert "Bukti diterima, menunggu diperiksa." in html
        assert "Menunggu diperiksa" in html
        assert self.client.session[SESSION_CONTRACT_KEY] == self.contract.pk

    def test_upload_for_another_contracts_invoice_is_refused(self) -> None:
        other = TenantContract.objects.create(
            tenant=Tenant.objects.create(
                full_name="Lain", phone_number="0813", emergency_contact_phone="0814"
            ),
            room=Room.objects.create(
                kost_location=self.location, room_number="13", price_monthly=Decimal("1")
            ),
            start_date=date(2026, 8, 10),
            monthly_rent_amount=Decimal("1"),
            payment_pin="135790",
            is_active=True,
        )
        foreign = Invoice.objects.create(
            contract=other,
            billing_period_start=date(2026, 11, 10),
            due_date=date(2026, 11, 20),
            base_rent_amount=Decimal("1"),
        )

        self.client.post(self._upload_url(foreign), {"payment_proof_file": _png()})

        foreign.refresh_from_db()
        assert foreign.status == "BELUM_LUNAS"
        assert not Payment.objects.filter(invoice=foreign).exists()

    def test_rejected_proof_shows_reason_above_upload(self) -> None:
        html = self._html()

        reason = html.index("Nominal kurang Rp 50.000")
        assert reason < html.index("Unggah bukti transfer Oktober")
        assert html.count("Nominal kurang Rp 50.000") == 1

    def test_bank_details_with_copy_button(self) -> None:
        html = self._html()

        assert "BCA" in html
        assert "Evy Kost Management" in html
        assert "1234567890" in html
        assert "Salin" in html
        assert "navigator.clipboard" in html

    def test_bank_block_falls_back_when_location_has_no_account(self) -> None:
        KostLocation.objects.filter(pk=self.location.pk).update(bank_account_number="")

        html = self._html()

        assert "Hubungi staff untuk nomor rekening." in html
        assert "data-copy=" not in html

    def test_paid_history_reports_and_privacy_notice(self) -> None:
        MaintenanceTicket.objects.create(
            contract=self.contract, title="Keran bocor", description="Bocor", status="PROSES"
        )
        MaintenanceTicket.objects.create(
            contract=self.contract, title="Lampu", description="Mati", status="SELESAI"
        )

        html = self._html()

        assert "Sudah lunas" in html
        assert "September 2026" in html
        assert reverse("public_payment_history") in html
        assert reverse("public_report_create") in html
        assert "1 sedang diproses" in html
        assert "Foto KTP dihapus 30 hari setelah Anda keluar" in html

    @pytest.mark.parametrize(
        "upload",
        [
            _png("bukti.webp"),
            _png("bukti.png", _image_bytes("GIF")),
            _png("bukti.png", PNG + b"\x00" * (5 * 1024 * 1024)),
        ],
        ids=["webp", "gif-named-png", "over-5mb"],
    )
    def test_upload_rule_is_jpg_or_png_up_to_5mb(self, upload: SimpleUploadedFile) -> None:
        resp = self.client.post(self._upload_url(self.nov), {"payment_proof_file": upload})

        assert resp.status_code == 400
        assert "JPG atau PNG, maksimal 5 MB" in resp.content.decode()
        self.nov.refresh_from_db()
        assert self.nov.status == "BELUM_LUNAS"
