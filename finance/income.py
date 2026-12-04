"""Income and operating costs on one basis for dashboard, report and export (R-026).

Income is the total of every invoice with an APPROVED payment, dated by when Staff first
approved a payment for it (cash basis), in the project time zone (Asia/Jakarta). Each
invoice counts once, even if older data holds several approved payments for it.
"""

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Min, OuterRef, QuerySet, Subquery, Sum
from django.db.models.functions import ExtractMonth
from django.utils import timezone

from core.models import KostLocation
from finance.models import Invoice, OperationCost, Payment

LABEL = "Pemasukan (tanggal pembayaran diverifikasi)"


def _start_of(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.get_current_timezone())


def _by_month(rows: Iterable[dict[str, object]]) -> dict[int, Decimal]:
    by_month = dict.fromkeys(range(1, 13), Decimal("0"))
    for row in rows:
        month, total = row["month"], row["total"]
        assert isinstance(month, int) and isinstance(total, Decimal)
        by_month[month] = total
    return by_month


def paid_invoices(location: KostLocation | None, start: date, end: date) -> QuerySet[Invoice]:
    """Invoices whose first APPROVED payment was verified in [start, end), with `paid_at`."""
    first_approval = (
        Payment.objects.filter(invoice=OuterRef("pk"), status="APPROVED")
        .values("invoice")
        .annotate(first=Min("verified_at"))
        .values("first")
    )
    qs = Invoice.objects.annotate(paid_at=Subquery(first_approval)).filter(
        paid_at__gte=_start_of(start), paid_at__lt=_start_of(end)
    )
    if location is not None:
        qs = qs.filter(contract__room__kost_location=location)
    return qs


def income(location: KostLocation | None, start: date, end: date) -> Decimal:
    """Income verified in [start, end)."""
    total = paid_invoices(location, start, end).aggregate(t=Sum("total_amount"))["t"]
    return total or Decimal("0")


def income_this_month(location: KostLocation | None) -> Decimal:
    """Income verified in the current calendar month."""
    start = timezone.localdate().replace(day=1)
    return income(location, start, (start + timedelta(days=32)).replace(day=1))


def income_this_month_by_location() -> dict[int, Decimal]:
    """Income verified in the current calendar month, grouped by KostLocation pk."""
    start = timezone.localdate().replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    rows = (
        paid_invoices(None, start, end)
        .values("contract__room__kost_location_id")
        .annotate(total=Sum("total_amount"))
        .order_by()
    )
    out: dict[int, Decimal] = {}
    for row in rows:
        loc_id = row["contract__room__kost_location_id"]
        total = row["total"]
        if isinstance(loc_id, int) and isinstance(total, Decimal):
            out[loc_id] = total
    return out


def income_by_month(location: KostLocation | None, year: int) -> dict[int, Decimal]:
    """Income per month 1..12 of `year`, in one grouped query."""
    return _by_month(
        paid_invoices(location, date(year, 1, 1), date(year + 1, 1, 1))
        .annotate(month=ExtractMonth("paid_at", tzinfo=timezone.get_current_timezone()))
        .values("month")
        .annotate(total=Sum("total_amount"))
        .order_by()
    )


def costs(location: KostLocation | None, year: int) -> QuerySet[OperationCost]:
    """Operating costs incurred in `year`, optionally at one location."""
    qs = OperationCost.objects.filter(incurred_date__year=year)
    if location is not None:
        qs = qs.filter(kost_location=location)
    return qs


def costs_by_month(location: KostLocation | None, year: int) -> dict[int, Decimal]:
    """Operating costs per month 1..12 of `year`, in one grouped query."""
    return _by_month(
        costs(location, year)
        .annotate(month=ExtractMonth("incurred_date"))
        .values("month")
        .annotate(total=Sum("amount"))
        .order_by()
    )
