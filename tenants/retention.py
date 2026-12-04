"""UU 27/2022 data retention and full tenant media/record purge (EKM-35)."""

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from typing import cast

from dateutil.relativedelta import relativedelta
from django.core.files.storage import Storage
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from finance.models import Invoice, Payment
from tenants.models import MaintenanceTicket, Tenant, TenantContract

KTP_RETENTION_DAYS = 30
RECORD_RETENTION_YEARS = 5

security_logger = logging.getLogger("security")


@dataclass(frozen=True)
class PurgeResult:
    contracts_deleted: int
    invoices_deleted: int
    payments_deleted: int
    tickets_deleted: int
    files_deleted: int


@dataclass(frozen=True)
class RetentionResult:
    ktp_photos_removed: int
    tenants_deleted: int
    contracts_deleted: int
    invoices_deleted: int
    payments_deleted: int
    tickets_deleted: int
    files_deleted: int


def _delete_stored_file(storage: Storage, name: str) -> None:
    if name and storage.exists(name):
        storage.delete(name)


def _collect_tenant_files(tenant: Tenant) -> list[tuple[Storage, str]]:
    files: list[tuple[Storage, str]] = []
    if tenant.ktp_photo and tenant.ktp_photo.name:
        files.append((tenant.ktp_photo.storage, tenant.ktp_photo.name))

    for payment in Payment.objects.filter(invoice__contract__tenant=tenant):
        if payment.payment_proof_file and payment.payment_proof_file.name:
            files.append((payment.payment_proof_file.storage, payment.payment_proof_file.name))

    for ticket in MaintenanceTicket.objects.filter(contract__tenant=tenant):
        if ticket.photo and ticket.photo.name:
            files.append((ticket.photo.storage, ticket.photo.name))

    return files


@transaction.atomic
def purge_tenant(tenant: Tenant) -> PurgeResult:
    """Delete a tenant, all cascaded records, and all associated media files on commit."""
    files = _collect_tenant_files(tenant)
    contracts_count = TenantContract.objects.filter(tenant=tenant).count()
    invoices_count = Invoice.objects.filter(contract__tenant=tenant).count()
    payments_count = Payment.objects.filter(invoice__contract__tenant=tenant).count()
    tickets_count = MaintenanceTicket.objects.filter(contract__tenant=tenant).count()

    tenant.delete()

    for storage, name in files:
        transaction.on_commit(partial(_delete_stored_file, storage, name))

    return PurgeResult(
        contracts_deleted=contracts_count,
        invoices_deleted=invoices_count,
        payments_deleted=payments_count,
        tickets_deleted=tickets_count,
        files_deleted=len(files),
    )


@transaction.atomic
def apply_retention(today: date | None = None) -> RetentionResult:
    """Enforce 30-day KTP photo deletion and >5-year full tenant purge."""
    ref_day = today if today is not None else timezone.localdate()
    ktp_cutoff = ref_day - timedelta(days=KTP_RETENTION_DAYS)
    purge_cutoff = ref_day - relativedelta(years=RECORD_RETENTION_YEARS)

    candidates = (
        Tenant.objects.filter(~Q(contracts__is_active=True))
        .annotate(last_end_date=Max("contracts__end_date"))
        .filter(last_end_date__isnull=False)
    )

    tenants_deleted = 0
    contracts_deleted = 0
    invoices_deleted = 0
    payments_deleted = 0
    tickets_deleted = 0
    files_deleted = 0
    ktp_removed = 0

    for tenant in candidates.filter(last_end_date__lt=purge_cutoff):
        purge = purge_tenant(tenant)
        tenants_deleted += 1
        contracts_deleted += purge.contracts_deleted
        invoices_deleted += purge.invoices_deleted
        payments_deleted += purge.payments_deleted
        tickets_deleted += purge.tickets_deleted
        files_deleted += purge.files_deleted

    for tenant in (
        candidates.filter(
            last_end_date__gte=purge_cutoff,
            last_end_date__lte=ktp_cutoff,
        )
        .exclude(ktp_photo="")
        .exclude(ktp_photo__isnull=True)
    ):
        if tenant.ktp_photo and tenant.ktp_photo.name:
            storage = cast(Storage, tenant.ktp_photo.storage)
            name = tenant.ktp_photo.name
            Tenant.objects.filter(pk=tenant.pk).update(ktp_photo=None)
            transaction.on_commit(partial(_delete_stored_file, storage, name))
            ktp_removed += 1
            files_deleted += 1

    security_logger.info(
        "AUDIT | user=system | ip=local | action=RETENTION_APPLIED | target=retention "
        "| detail=ktp_photos_removed=%d tenants_deleted=%d files_deleted=%d",
        ktp_removed,
        tenants_deleted,
        files_deleted,
    )

    return RetentionResult(
        ktp_photos_removed=ktp_removed,
        tenants_deleted=tenants_deleted,
        contracts_deleted=contracts_deleted,
        invoices_deleted=invoices_deleted,
        payments_deleted=payments_deleted,
        tickets_deleted=tickets_deleted,
        files_deleted=files_deleted,
    )
