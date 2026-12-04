"""Staff home: the work queue and the room plates (R-028, R-003, R-024).

Queue order: proofs awaiting verification (oldest upload first), late invoices (most days
late first), missing meter readings (earliest cycle first), new damage reports (oldest
first). A metered invoice without a reading is a meter task even when it is late: the
Tenant cannot see it yet (R-015), so a reminder would point at nothing. Every query goes
through core.scoping; an Owner may narrow to one location.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import quote_plus

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.urls import reverse
from django.utils import timezone

from core.formats import format_wa, month_name, rupiah
from core.models import KostLocation, Room
from core.scoping import NoLocation, location_for, scoped
from finance import billing, income
from finance.models import Invoice, Payment
from tenants.models import MaintenanceTicket, TenantContract

EMPTY_QUEUE = "Tidak ada yang perlu dikerjakan. Semua kamar beres."

type User = AbstractBaseUser | AnonymousUser


@dataclass(frozen=True, slots=True)
class Task:
    """One row of the work queue; `title` and `action` are used when it is the next task."""

    kind: str  # proof | late | meter | report
    room_number: str
    tenant_name: str
    title: str
    detail: str
    side: str
    url: str
    action: str
    plate_state: str
    wa_url: str = ""


@dataclass(frozen=True, slots=True)
class Plate:
    room_id: int
    number: str
    state: str  # a key of LEGEND
    url: str


@dataclass(frozen=True, slots=True)
class LegendRow:
    state: str
    label: str
    has_mark: bool
    count: int


@dataclass(frozen=True, slots=True)
class LocationSummary:
    """Per-location occupancy, verified monthly income, waiting proofs, and late invoices."""

    location: KostLocation
    occupied_rooms: int
    total_rooms: int
    income_this_month: Decimal
    proofs_waiting: int
    late_invoices: int


@dataclass(frozen=True, slots=True)
class OwnerSummary:
    """Cross-location totals plus one LocationSummary per KostLocation."""

    locations: list[LocationSummary]
    occupied_rooms: int
    total_rooms: int
    income_this_month: Decimal
    proofs_waiting: int
    late_invoices: int


# state -> (legend label, has a corner mark)
LEGEND: dict[str, tuple[str, bool]] = {
    "paid": ("Lunas", True),
    "wait": ("Menunggu", True),
    "late": ("Telat", True),
    "meter": ("Meteran", True),
    "unpaid": ("Belum dibayar", False),
    "empty": ("Kosong", False),
}

_ROOM_LOCATION = "contract__room__kost_location"


def _in_scope[T: Invoice | Payment | MaintenanceTicket | Room](
    qs: QuerySet[T], user: User, path: str, location: KostLocation | None
) -> QuerySet[T]:
    qs = scoped(qs, user, path)
    return qs.filter(**{path: location}) if location is not None else qs


def _short(day: date) -> str:
    """Short Indonesian date, e.g. '20 Nov'."""
    return f"{day.day} {month_name(day.month)[:3]}"


def _reminder_url(invoice: Invoice) -> str:
    tenant = invoice.contract.tenant
    phone = format_wa(tenant.phone_number)
    if not phone:
        return ""
    period = invoice.billing_period_start
    text = (
        f"Halo {tenant.full_name}, tagihan kost {month_name(period.month)} {period.year} "
        f"sebesar {rupiah(invoice.total_amount)} sudah lewat jatuh tempo. "
        "Mohon segera dibayar dan unggah bukti transfernya. Terima kasih."
    )
    return f"https://wa.me/{phone}?text={quote_plus(text)}"


def _invoice_task(inv: Invoice, **fields: str) -> Task:
    return Task(
        room_number=inv.contract.room.room_number,
        tenant_name=inv.contract.tenant.full_name,
        url=reverse("invoice_detail", args=[inv.pk]),
        **fields,
    )


def room_plates(user: User, location: KostLocation | None = None) -> list[Plate]:
    """Every room in scope with its plate state, from one annotated query.

    Priority when a room has several open invoices: wait > late > meter > unpaid > paid.
    A late invoice still waiting for its meter reading counts as meter, not late.
    """

    def has(status: str) -> Exists:
        return Exists(
            Invoice.objects.filter(
                contract__room=OuterRef("pk"), contract__is_active=True, status=status
            )
        )

    unread = billing.invoices_needing_meter(None).filter(
        contract__room=OuterRef("pk"), contract__is_active=True
    )
    rows = (
        _in_scope(Room.objects.all(), user, "kost_location", location)
        .annotate(
            occupied=Exists(TenantContract.objects.filter(room=OuterRef("pk"), is_active=True)),
            has_wait=has("MENUNGGU_VERIFIKASI"),
            has_late=Exists(
                Invoice.objects.filter(
                    contract__room=OuterRef("pk"), contract__is_active=True, status="TELAT_BAYAR"
                ).exclude(pk__in=billing.invoices_needing_meter(None).values("pk"))
            ),
            has_unread=Exists(unread),
            has_unpaid=has("BELUM_LUNAS"),
        )
        .order_by("kost_location__name", "room_number")
        .values("pk", "room_number", "occupied", "has_wait", "has_late", "has_unread", "has_unpaid")
    )
    plates: list[Plate] = []
    for row in rows:
        if not row["occupied"]:
            state = "empty"
        elif row["has_wait"]:
            state = "wait"
        elif row["has_late"]:
            state = "late"
        elif row["has_unread"]:
            state = "meter"
        elif row["has_unpaid"]:
            state = "unpaid"
        else:
            state = "paid"
        plates.append(
            Plate(row["pk"], row["room_number"], state, reverse("room_edit", args=[row["pk"]]))
        )
    return plates


def _tasks(user: User, location: KostLocation | None, room_state: dict[int, str]) -> list[Task]:
    today = timezone.localdate()
    tasks: list[Task] = []

    proofs = _in_scope(
        Payment.objects.filter(status="PENDING", invoice__status="MENUNGGU_VERIFIKASI"),
        user,
        "invoice__" + _ROOM_LOCATION,
        location,
    ).select_related("invoice__contract__tenant", "invoice__contract__room")
    seen: set[int] = set()
    for p in proofs.order_by("uploaded_at", "pk"):
        if p.invoice_id in seen:
            continue  # one task per invoice, at its oldest pending proof
        seen.add(p.invoice_id)
        inv = p.invoice
        tasks.append(
            _invoice_task(
                inv,
                kind="proof",
                title=f"Periksa bukti transfer {inv.contract.tenant.full_name}",
                detail="Bukti transfer menunggu diperiksa",
                side=rupiah(inv.total_amount),
                action="Periksa bukti",
                plate_state="wait",
            )
        )

    # Late invoices and missing meter readings come from one query, split by `unread`
    needs_meter = billing.invoices_needing_meter(location)
    rows = list(
        _in_scope(
            Invoice.objects.filter(contract__is_active=True)
            .filter(Q(status="TELAT_BAYAR") | Q(pk__in=needs_meter.values("pk")))
            .annotate(unread=Exists(needs_meter.filter(pk=OuterRef("pk")))),
            user,
            _ROOM_LOCATION,
            location,
        )
        .select_related("contract__tenant", "contract__room")
        .order_by("due_date", "contract__room__room_number", "pk")
    )
    unread = [inv for inv in rows if vars(inv)["unread"]]
    late = [inv for inv in rows if not vars(inv)["unread"]]

    for inv in late:
        days = (today - inv.due_date).days
        tasks.append(
            _invoice_task(
                inv,
                kind="late",
                title=f"Ingatkan {inv.contract.tenant.full_name}, telat {days} hari",
                detail=f"Telat {days} hari",
                side=rupiah(inv.total_amount),
                action="Kirim pengingat",
                plate_state="late",
                wa_url=_reminder_url(inv),
            )
        )

    unread.sort(key=lambda i: (i.billing_period_start, i.contract.room.room_number))
    for inv in unread:
        tasks.append(
            _invoice_task(
                inv,
                kind="meter",
                title=f"Catat meteran kamar {inv.contract.room.room_number}",
                detail="Meteran belum diisi",
                side=f"siklus {_short(inv.billing_period_start)}",
                action="Catat meteran",
                plate_state="meter",
            )
        )

    reports = _in_scope(
        MaintenanceTicket.objects.filter(status="PENDING"), user, _ROOM_LOCATION, location
    ).select_related("contract__tenant", "contract__room")
    for t in reports.order_by("created_at", "pk"):
        tasks.append(
            Task(
                kind="report",
                room_number=t.contract.room.room_number,
                tenant_name=t.contract.tenant.full_name,
                title=f"Tanggapi laporan: {t.title}",
                detail=f"Lapor kerusakan: {t.title}",
                side=_short(timezone.localtime(t.created_at).date()),
                url=reverse("ticket_update", args=[t.pk]),
                action="Lihat laporan",
                plate_state=room_state.get(t.contract.room.pk, "unpaid"),
            )
        )
    return tasks


def staff_home(user: User, location: KostLocation | None = None) -> tuple[list[Task], list[Plate]]:
    """The work queue and the room plates for `user`, optionally narrowed to one location."""
    plates = room_plates(user, location)
    return _tasks(user, location, {p.room_id: p.state for p in plates}), plates


def work_queue(user: User, location: KostLocation | None = None) -> list[Task]:
    """The work queue alone (see staff_home)."""
    return staff_home(user, location)[0]


def legend(plates: list[Plate]) -> list[LegendRow]:
    """Count of rooms per plate state, in legend order."""
    return [
        LegendRow(state, label, mark, sum(1 for p in plates if p.state == state))
        for state, (label, mark) in LEGEND.items()
    ]


def owner_home(user: User) -> OwnerSummary:
    """Per-location summary and totals for the Owner home (R-028, R-001, R-026)."""
    try:
        user_location = location_for(user)
    except NoLocation as exc:
        raise PermissionDenied(
            "Hanya Pemilik yang dapat mengakses ringkasan semua lokasi."
        ) from exc
    if user_location is not None:
        raise PermissionDenied("Hanya Pemilik yang dapat mengakses ringkasan semua lokasi.")

    locations = list(KostLocation.objects.order_by("name"))

    room_rows = (
        Room.objects.annotate(
            is_occupied=Exists(TenantContract.objects.filter(room=OuterRef("pk"), is_active=True))
        )
        .values("kost_location_id")
        .annotate(
            total=Count("pk"),
            occupied=Count("pk", filter=Q(is_occupied=True)),
        )
        .order_by()
    )
    rooms_by_loc: dict[int, tuple[int, int]] = {
        int(r["kost_location_id"]): (int(r["occupied"]), int(r["total"])) for r in room_rows
    }

    invoice_rows = (
        Invoice.objects.values("contract__room__kost_location_id")
        .annotate(
            proofs_waiting=Count(
                "pk",
                filter=Q(status="MENUNGGU_VERIFIKASI", payments__status="PENDING"),
                distinct=True,
            ),
            late_invoices=Count(
                "pk",
                filter=Q(contract__is_active=True, status="TELAT_BAYAR"),
                distinct=True,
            ),
        )
        .order_by()
    )
    invoices_by_loc: dict[int, tuple[int, int]] = {
        int(r["contract__room__kost_location_id"]): (
            int(r["proofs_waiting"]),
            int(r["late_invoices"]),
        )
        for r in invoice_rows
    }

    income_by_loc = income.income_this_month_by_location()

    summaries: list[LocationSummary] = []
    for loc in locations:
        occupied, total = rooms_by_loc.get(loc.pk, (0, 0))
        proofs_waiting, late_invoices = invoices_by_loc.get(loc.pk, (0, 0))
        summaries.append(
            LocationSummary(
                location=loc,
                occupied_rooms=occupied,
                total_rooms=total,
                income_this_month=income_by_loc.get(loc.pk, Decimal("0")),
                proofs_waiting=proofs_waiting,
                late_invoices=late_invoices,
            )
        )

    return OwnerSummary(
        locations=summaries,
        occupied_rooms=sum(s.occupied_rooms for s in summaries),
        total_rooms=sum(s.total_rooms for s in summaries),
        income_this_month=sum((s.income_this_month for s in summaries), Decimal("0")),
        proofs_waiting=sum(s.proofs_waiting for s in summaries),
        late_invoices=sum(s.late_invoices for s in summaries),
    )
