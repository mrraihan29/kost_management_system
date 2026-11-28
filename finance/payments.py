"""Payment submit/verification (R-017) and contract checkout rules (R-025).

Lock order in every flow: Invoice first, then Payment. Decisions are audited by the
caller through config.security.log_action, which also records the client IP (T-007).
"""

import logging
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from core.formats import month_name
from core.scoping import NoLocation, location_for
from finance import billing
from finance.models import ElectricityReading, Invoice, Payment
from tenants.models import TenantContract

REASON_REQUIRED = "Tulis alasan penolakan agar penghuni tahu apa yang harus diperbaiki."
NOT_PAYABLE = "Tidak ada tagihan aktif yang perlu dibayar."
NOT_DECIDABLE = "Pembayaran ini tidak dapat diproses (status tidak sesuai)."

BLOCKING_INVOICE_STATUSES: tuple[str, ...] = (
    "BELUM_LUNAS",
    "TELAT_BAYAR",
    "MENUNGGU_VERIFIKASI",
)

security_logger = logging.getLogger("security")


def submit_proof(contract: TenantContract, invoice: Invoice, file: Any) -> Payment:
    """Attach a transfer proof to `invoice` and move it to MENUNGGU_VERIFIKASI."""
    with transaction.atomic():
        locked = (
            Invoice.objects.select_for_update()
            .select_related("contract__room__kost_location")
            .filter(pk=invoice.pk, contract=contract)
            .first()
        )
        # Re-check INSIDE the lock: decided meanwhile or unread metered invoice (R-015)
        if (
            locked is None
            or locked.status not in ("BELUM_LUNAS", "TELAT_BAYAR")
            or (
                billing.room_requires_meter(locked.contract.room)
                and not ElectricityReading.objects.filter(invoice=locked).exists()
            )
        ):
            raise ValidationError(NOT_PAYABLE)

        payment = Payment.objects.create(invoice=locked, payment_proof_file=file)
        # Status-only write: never rewrites totals from stale memory
        Invoice.objects.filter(pk=locked.pk).update(status="MENUNGGU_VERIFIKASI")
    return payment


def _decide(payment: Payment, by: AbstractBaseUser, approved: bool, reason: str = "") -> None:
    with transaction.atomic():
        invoice = (
            Invoice.objects.select_for_update()
            .select_related("contract__tenant")
            .get(pk=payment.invoice_id)
        )
        locked = Payment.objects.select_for_update().get(pk=payment.pk)
        # The losing request of a race performs zero writes
        if locked.status != "PENDING" or invoice.status != "MENUNGGU_VERIFIKASI":
            raise ValidationError(NOT_DECIDABLE)

        if approved:
            invoice.status = "LUNAS"
        elif invoice.due_date < timezone.localdate():
            invoice.status = "TELAT_BAYAR"
        else:
            invoice.status = "BELUM_LUNAS"
        invoice.save()

        locked.status = "APPROVED" if approved else "REJECTED"
        locked.verified_by = by
        locked.verified_at = timezone.now()
        locked.rejection_note = None if approved else reason
        locked.save()


def approve(payment: Payment, by: AbstractBaseUser) -> None:
    """Approve a pending payment: payment APPROVED, invoice LUNAS (R-017)."""
    _decide(payment, by, approved=True)


def reject(payment: Payment, by: AbstractBaseUser, reason: str) -> None:
    """Reject a pending payment with a required reason the Tenant will see (R-017)."""
    reason = reason.strip()
    if not reason:
        raise ValidationError(REASON_REQUIRED, code="reason_required")
    _decide(payment, by, approved=False, reason=reason)


def blocking_invoice_months(contract: TenantContract) -> list[str]:
    """Return ordered Indonesian month-year labels for open invoices blocking checkout."""
    periods = (
        Invoice.objects.filter(contract=contract, status__in=BLOCKING_INVOICE_STATUSES)
        .order_by("billing_period_year", "billing_period_month")
        .values_list("billing_period_year", "billing_period_month")
    )
    seen: set[tuple[int, int]] = set()
    labels: list[str] = []
    for year, month in periods:
        key = (year, month)
        if key not in seen:
            seen.add(key)
            labels.append(f"{month_name(month)} {year}")
    return labels


def checkout(contract: TenantContract, by: AbstractBaseUser) -> TenantContract:
    """Deactivate `contract` when every invoice is paid, freeing the room without refunds (R-025)."""
    try:
        user_location = location_for(by)
    except NoLocation as exc:
        raise PermissionDenied("Staff harus ditugaskan ke lokasi terlebih dahulu.") from exc

    if user_location is not None and contract.room.kost_location != user_location:
        raise PermissionDenied("Anda tidak memiliki akses ke kontrak di lokasi ini.")

    with transaction.atomic():
        locked = (
            TenantContract.objects.select_for_update()
            .select_related("tenant", "room__kost_location")
            .get(pk=contract.pk)
        )
        if not locked.is_active:
            raise ValidationError("Penghuni ini tidak memiliki kontrak aktif.")

        blocking = blocking_invoice_months(locked)
        if blocking:
            raise ValidationError(
                f"Tidak bisa checkout {locked.tenant.full_name}. Tagihan {', '.join(blocking)} belum lunas."
            )

        locked.is_active = False
        locked.end_date = timezone.localdate()
        locked.save()

    security_logger.info(
        "AUDIT | user=%s | action=TENANT_CHECKOUT | target=Tenant #%s | Name: %s, Room: %s",
        by.get_username(),
        locked.tenant.pk,
        locked.tenant.full_name,
        locked.room.room_number,
    )
    return locked
