import re
from decimal import Decimal
from typing import cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Prefetch
from django.forms import ModelChoiceField
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core import queue
from core.models import OWNER_ONLY_LOCATION_FIELDS, KostLocation, Room
from core.scoping import (
    NoLocation,
    effective_location,
    get_scoped_or_404,
    location_for,
    scoped,
)
from finance import income
from tenants.models import TenantContract

from .forms import KostLocationForm, KostLocationOwnerForm, RoomForm, audit_location_setting_changes


# --- VIEW 1: LANDING PAGE (YANG HILANG) ---
def home(request):
    """
    Landing Page (Halaman Depan)
    """
    # Jika user sudah login sebagai admin, langsung ke dashboard saja
    if request.user.is_authenticated:
        return redirect("dashboard")

    return render(request, "home.html")


# --- VIEW 2: OWNER / STAFF HOME ---
@login_required(login_url="/accounts/login/")
def admin_dashboard(request):
    """Owner home (per-location summary) or Staff home (work queue and room plates, R-028)."""
    picked: KostLocation | None = None
    if request.user.is_superuser:
        try:
            picked = KostLocation.objects.filter(pk=int(request.GET.get("location", ""))).first()
        except ValueError:
            picked = None
        if picked is None:
            summary = queue.owner_home(request.user)
            return render(
                request,
                "core/owner_home.html",
                {
                    "summary": summary,
                    "income_this_month": summary.income_this_month,
                    "income_label": income.LABEL,
                },
            )

    try:
        income_location = effective_location(request.user, picked)
    except NoLocation:
        has_location, income_location = False, None
    else:
        has_location = True

    tasks, plates = queue.staff_home(request.user, picked)
    context = {
        "next_task": tasks[0] if tasks else None,
        "tasks": tasks[1:],
        "empty_queue": queue.EMPTY_QUEUE,
        "plates": plates,
        "legend": queue.legend(plates),
        "occupied": sum(1 for p in plates if p.state != "empty"),
        "income_this_month": (
            income.income_this_month(income_location) if has_location else Decimal("0")
        ),
        "income_label": income.LABEL,
        "picked": picked,
    }
    return render(request, "core/dashboard.html", context)


@login_required(login_url="/accounts/login/")
def location_list(request):
    """
    Halaman Daftar Lokasi (Hanya untuk Superuser)
    """
    try:
        user_location = location_for(request.user)
    except NoLocation:
        return redirect("dashboard")
    if user_location is not None:
        return redirect("location_update", pk=user_location.pk)

    locations = KostLocation.objects.all()
    return render(request, "core/location_list.html", {"locations": locations})


@login_required(login_url="/accounts/login/")
def location_update(request, pk):
    """Edit location details; only Owner may edit billing mode and bank fields."""
    location = get_scoped_or_404(KostLocation.objects.all(), request.user, "pk", pk=pk)
    is_owner = bool(request.user.is_superuser)
    back_url = reverse("location_list" if is_owner else "dashboard")

    if (
        not is_owner
        and request.method == "POST"
        and any(field in request.POST for field in OWNER_ONLY_LOCATION_FIELDS)
    ):
        return HttpResponseForbidden(
            "Hanya Pemilik yang dapat mengubah pengaturan penagihan atau rekening."
        )

    form_cls = KostLocationOwnerForm if is_owner else KostLocationForm
    if request.method == "POST":
        before = {field: getattr(location, field) for field in OWNER_ONLY_LOCATION_FIELDS}
        form = form_cls(request.POST, instance=location)
        if form.is_valid():
            saved = form.save()
            if is_owner:
                audit_location_setting_changes(request, saved, before)
            messages.success(request, f"Pengaturan '{location.name}' berhasil diperbarui.")
            return redirect(back_url)
    else:
        form = form_cls(instance=location)

    return render(
        request,
        "core/location_form.html",
        {"form": form, "location": location, "back_url": back_url},
    )


# --- ROOM MANAGEMENT (B-CRUD-04) ---


@login_required(login_url="/accounts/login/")
def room_list(request):
    """
    Halaman Daftar Kamar (B-CRUD-04)
    """
    rooms = (
        Room.objects.all()
        .select_related("kost_location")
        .prefetch_related(
            Prefetch(
                "contracts",
                queryset=TenantContract.objects.filter(is_active=True).select_related("tenant"),
                to_attr="active_contracts",
            )
        )
        .order_by("kost_location__name", "room_number")
    )

    # Filter Lokasi (Security)
    rooms = scoped(rooms, request.user, "kost_location")

    rooms = list(rooms)

    def room_sort_key(room):
        parts = re.split(r"(\d+)", (room.room_number or "").lower())
        key_parts = []
        for part in parts:
            if not part:
                continue
            if part.isdigit():
                key_parts.append((0, int(part)))
            else:
                key_parts.append((1, part))
        return key_parts

    rooms.sort(key=room_sort_key)

    # B-02 fix: Gunakan prefetched data (tanpa N+1)
    plate_states = {p.room_id: p.state for p in queue.room_plates(request.user)}
    for room in rooms:
        room.active_contract = room.active_contracts[0] if room.active_contracts else None
        room.plate_state = plate_states.get(room.pk, "empty")

    context = {
        "rooms": rooms,
        "total_rooms": len(rooms),
        "occupied_rooms": sum(1 for r in rooms if r.active_contract),
    }
    return render(request, "core/room_list.html", context)


@login_required(login_url="/accounts/login/")
def room_create(request):
    """
    Form Tambah Kamar (B-CRUD-04)
    """
    try:
        user_location = location_for(request.user)
    except NoLocation:
        msg = (
            "Akses ditolak. Hanya admin/staff yang dapat menambah kamar."
            if not request.user.is_staff
            else "Akses ditolak. Akun admin belum ditugaskan ke lokasi manapun."
        )
        messages.error(request, msg)
        return redirect("dashboard")

    if request.method == "POST":
        form = RoomForm(request.POST)
        if form.is_valid():
            room = form.save(commit=False)
            # Security: Jika bukan superuser, paksa lokasi
            if user_location is not None:
                room.kost_location = user_location
            room.save()
            messages.success(request, f"Kamar {room.room_number} berhasil ditambahkan.")
            return redirect("room_list")
    else:
        form = RoomForm()
        # Pre-fill lokasi untuk admin biasa
        if user_location is not None:
            form.fields["kost_location"].initial = user_location
            cast(
                ModelChoiceField, form.fields["kost_location"]
            ).queryset = KostLocation.objects.filter(pk=user_location.pk)

    return render(request, "core/room_form.html", {"form": form, "title": "Tambah Kamar"})


@login_required(login_url="/accounts/login/")
def room_update(request, pk):
    """
    Edit Data Kamar (B-CRUD-04)
    """
    room = get_scoped_or_404(Room.objects.all(), request.user, "kost_location", pk=pk)
    user_location = location_for(request.user)

    if request.method == "POST":
        form = RoomForm(request.POST, instance=room)
        if form.is_valid():
            updated_room = form.save(commit=False)
            if user_location is not None:
                updated_room.kost_location = user_location
            updated_room.save()
            messages.success(request, f"Kamar {room.room_number} berhasil diperbarui.")
            return redirect("room_list")
    else:
        form = RoomForm(instance=room)
        if user_location is not None:
            cast(
                ModelChoiceField, form.fields["kost_location"]
            ).queryset = KostLocation.objects.filter(pk=user_location.pk)

    return render(
        request, "core/room_form.html", {"form": form, "title": f"Edit Kamar {room.room_number}"}
    )


@require_POST
@login_required(login_url="/accounts/login/")
def room_delete(request, pk):
    """
    Hapus Kamar (B-CRUD-04) — Hanya jika tidak ada kontrak aktif
    """
    room = get_scoped_or_404(Room.objects.all(), request.user, "kost_location", pk=pk)

    # Cek apakah kamar sedang ditempati
    if room.contracts.filter(is_active=True).exists():
        messages.error(
            request, f"Kamar {room.room_number} tidak bisa dihapus karena masih ada penghuni aktif."
        )
        return redirect("room_list")

    # W11b/BQ-9: histori kontrak (termasuk yang sudah tidak aktif) juga melindungi kamar
    if room.contracts.exists():
        messages.error(
            request, f"Kamar {room.room_number} tidak bisa dihapus karena memiliki riwayat kontrak."
        )
        return redirect("room_list")

    room_number = room.room_number
    room.delete()
    messages.success(request, f"Kamar '{room_number}' berhasil dihapus.")
    return redirect("room_list")


@login_required(login_url="/accounts/login/")
def styleguide(request):
    """Owner-only Plat Nomor component styleguide (not linked in navigation)."""
    if not request.user.is_superuser:
        raise Http404
    return render(request, "styleguide.html")
