"""Payment verification and contract checkout rules (R-025)."""

import logging

from django.contrib.auth.base_user import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from core.formats import month_name
from core.scoping import NoLocation, location_for
from finance.models import Invoice
from tenants.models import TenantContract

BLOCKING_INVOICE_STATUSES: tuple[str, ...] = (
    "BELUM_LUNAS",
    "TELAT_BAYAR",
    "MENUNGGU_VERIFIKASI",
)

security_logger = logging.getLogger("security")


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
