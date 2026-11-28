import os
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Length, Trim
from django.db.models.lookups import GreaterThan

from core.models import KostLocation
from tenants.models import TenantContract

if TYPE_CHECKING:
    from django.db.models.manager import RelatedManager

# --- Fungsi Utilitas Upload Path (Security NFR-02) ---


def payment_proof_upload_path(instance, filename):
    ext = filename.split(".")[-1]
    filename = f"{uuid.uuid4()}.{ext}"
    # Simpan di: media/payment_proofs/UUID.jpg
    return os.path.join("payment_proofs", filename)


def operation_cost_upload_path(instance, filename):
    ext = filename.split(".")[-1]
    filename = f"{uuid.uuid4()}.{ext}"
    # Simpan di: media/operation_costs/UUID.jpg
    return os.path.join("operation_costs", filename)


# --- Model Inti Keuangan ---


class Invoice(models.Model):
    if TYPE_CHECKING:
        id: int
        payments: RelatedManager[Payment]

    # Mengambil Status dari State Diagram (Phase 2)
    STATUS_CHOICES = [
        ("BELUM_LUNAS", "Belum Lunas"),
        ("MENUNGGU_VERIFIKASI", "Menunggu Verifikasi"),
        ("LUNAS", "Lunas"),
        ("TELAT_BAYAR", "Telat Bayar"),
    ]

    contract = models.ForeignKey(TenantContract, on_delete=models.CASCADE, related_name="invoices")
    billing_period_start = models.DateField(db_index=True)
    due_date = models.DateField(
        help_text="Jatuh tempo default: +10 hari dari tanggal tagihan", db_index=True
    )

    base_rent_amount = models.DecimalField(max_digits=12, decimal_places=2)
    electricity_bill_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0")
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="BELUM_LUNAS", db_index=True
    )

    total_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True, editable=False)

    # W4/BQ-6: periode tagihan ternormalisasi — sumber tunggal untuk idempotensi + constraint unik
    billing_period_year = models.PositiveSmallIntegerField(editable=False)
    billing_period_month = models.PositiveSmallIntegerField(editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "billing_period_year", "billing_period_month"],
                name="uniq_invoice_contract_period",
            )
        ]

    def __str__(self):
        return f"Tagihan {self.contract.tenant.full_name} ({self.billing_period_start})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Selalu hitung ulang total saat save (A-DATA-01 fix)
        self.total_amount = self.base_rent_amount + self.electricity_bill_amount
        # W4/BQ-6: turunkan periode ternormalisasi dari billing_period_start
        if self.billing_period_start:
            self.billing_period_year = self.billing_period_start.year
            self.billing_period_month = self.billing_period_start.month
        super().save(*args, **kwargs)


class ElectricityReading(models.Model):
    if TYPE_CHECKING:
        invoice_id: int | None

    # Relasi 1-to-1: 1 Tagihan = 1 Catatan Listrik (Sesuai ERD)
    invoice = models.OneToOneField(
        Invoice, on_delete=models.CASCADE, related_name="electricity_reading"
    )
    meter_reading_start = models.IntegerField()
    meter_reading_end = models.IntegerField()
    rate_per_kwh = models.DecimalField(max_digits=10, decimal_places=2)
    calculated_amount = models.DecimalField(max_digits=12, decimal_places=2, blank=True)

    def __str__(self):
        return f"Listrik Tagihan #{self.invoice.id}"

    def save(self, *args, **kwargs):
        # W2: serialize electricity writes against payment approval on the invoice row.
        # The model is the single enforcement point: every caller (view, admin, scripts)
        # acquires the Invoice lock first and re-checks LUNAS against the fresh locked row.
        # Lock order for the whole app: Invoice first (the only locked row in this path).
        with transaction.atomic():
            invoice = None
            if self.invoice_id:
                invoice = Invoice.objects.select_for_update().get(pk=self.invoice_id)
                if invoice.status in ("LUNAS", "MENUNGGU_VERIFIKASI"):
                    raise ValidationError(
                        "Nilai listrik tidak dapat diubah pada tagihan yang sudah dibayar atau menunggu verifikasi."
                    )

            # 1. Hitung pemakaian
            usage = self.meter_reading_end - self.meter_reading_start

            # 2. Safety check jika admin salah input (Akhir < Awal)
            if usage < 0:
                usage = 0

            self.calculated_amount = usage * self.rate_per_kwh

            # 3. Simpan data diri sendiri dulu
            super().save(*args, **kwargs)

            # 4. UPDATE OTOMATIS KE INVOICE INDUK — memakai baris ter-lock yang segar
            #    (mencegah overwrite status/amount stale dari objek lama)
            if invoice is not None:
                invoice.electricity_bill_amount = self.calculated_amount
                invoice.save()  # Invoice.save() akan otomatis hitung ulang total
                # Caller-side objects are intentionally NOT mutated: the DB row is
                # the source of truth; callers must refresh if they re-read values.


class Payment(models.Model):
    if TYPE_CHECKING:
        id: int
        invoice_id: int

    STATUS_CHOICES = [
        ("PENDING", "Menunggu Keputusan"),
        ("APPROVED", "Disetujui"),
        ("REJECTED", "Ditolak"),
    ]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    payment_proof_file = models.ImageField(upload_to=payment_proof_upload_path)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    # W1/BQ-8: keputusan verifikasi bersifat final per Payment (rejected tidak bisa di-approve ulang)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="PENDING", db_index=True
    )

    # Siapa admin yang memverifikasi? (Sesuai ERD)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    # null kept: PENDING/APPROVED rows carry no note; REJECTED requires one (constraint below)
    rejection_note = models.TextField(blank=True, null=True)  # noqa: DJ001 null means "no decision note", distinct from an empty reason

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(status="REJECTED")
                | (
                    models.Q(rejection_note__isnull=False)
                    & models.Q(GreaterThan(Length(Trim("rejection_note")), 0))
                ),
                name="payment_rejected_has_reason",
            )
        ]

    def __str__(self):
        return f"Pembayaran untuk Tagihan #{self.invoice.id}"


class OperationCost(models.Model):
    if TYPE_CHECKING:

        def get_category_display(self) -> str: ...

    CATEGORY_CHOICES = [
        ("LISTRIK", "Listrik"),
        ("PAM", "PAM (Air)"),
        ("INTERNET", "Internet"),
        ("MAINTENANCE", "Maintenance"),
        ("LAINNYA", "Lainnya"),
    ]

    kost_location = models.ForeignKey(KostLocation, on_delete=models.PROTECT, related_name="costs")
    admin = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)

    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.TextField()
    proof_file = models.ImageField(upload_to=operation_cost_upload_path)
    incurred_date = models.DateField(help_text="Tanggal pengeluaran terjadi", db_index=True)

    def __str__(self):
        return f"{self.get_category_display()} - {self.kost_location.name} - {self.amount}"
