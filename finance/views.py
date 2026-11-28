import datetime
from decimal import Decimal
from typing import cast

import openpyxl
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.forms import ModelChoiceField
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl.styles import Font

from config.security import check_rate_limit, log_action, record_failed_attempt, reset_rate_limit
from core.formats import month_name
from core.models import KostLocation, Room
from core.scoping import NoLocation, get_scoped_or_404, location_for, scoped
from tenants.models import MaintenanceTicket, TenantContract

from . import billing, payments
from .forms import (
    ElectricityForm,
    MaintenanceForm,
    OperationCostForm,
    PaymentUploadForm,
    PinValidationForm,
    ReportFilterForm,
)
from .models import ElectricityReading, Invoice, OperationCost, Payment
from .portal import SESSION_CONTRACT_KEY, portal_contract


def public_payment_step1(request):
    """
    Langkah 1: Halaman Validasi PIN
    SEC-01: Dilindungi rate limiting (5 percobaan / 15 menit per IP)
    """
    # SEC-01: Cek apakah IP sudah diblokir karena terlalu banyak gagal
    is_blocked, attempts, retry_after = check_rate_limit(
        request, key_prefix="pin_attempt", max_attempts=5, window=900
    )
    if is_blocked:
        retry_minutes = max(1, retry_after // 60)
        messages.error(
            request, f"Terlalu banyak percobaan gagal. Coba lagi dalam {retry_minutes} menit."
        )
        form = PinValidationForm()
        return render(request, "finance/step1_pin.html", {"form": form})

    if request.method == "POST":
        form = PinValidationForm(request.POST)
        if form.is_valid():
            location = form.cleaned_data["kost_location"]
            room_num = form.cleaned_data["room_number"]
            pin = form.cleaned_data["pin"]

            # --- LOGIKA VALIDASI ---
            try:
                contract = TenantContract.objects.select_related("tenant", "room").get(
                    room__kost_location=location,
                    room__room_number__iexact=room_num,
                    payment_pin=pin,
                    is_active=True,
                )
            except TenantContract.DoesNotExist:
                # SEC-01: Catat percobaan gagal (pesan seragam cegah enumerasi kamar — T-001)
                record_failed_attempt(request, key_prefix="pin_attempt", window=900)
                messages.error(request, "Lokasi, nomor kamar atau PIN salah.")
                return render(request, "finance/step1_pin.html", {"form": form})

            # --- JIKA SUKSES ---
            # SEC-01: Reset counter karena berhasil
            reset_rate_limit(request, key_prefix="pin_attempt")

            # T-003: Rotasi session id sebelum menyimpan sesi kontrak
            request.session.cycle_key()
            request.session[SESSION_CONTRACT_KEY] = contract.id
            request.session.set_expiry(1800)  # 30 menit

            # SEC-12: Log successful PIN authentication
            log_action(
                request,
                "PIN_AUTH_SUCCESS",
                f"Contract #{contract.id}",
                f"Tenant: {contract.tenant.full_name}, Room: {contract.room.room_number}",
            )

            return redirect("tenant_home")

    else:
        form = PinValidationForm()

    return render(request, "finance/step1_pin.html", {"form": form})


OPEN_TICKET_STATUSES = ("PENDING", "PROSES")


def tenant_home(request):
    """Tenant home after the PIN: every unpaid invoice with its own upload (R-018, R-022)."""
    contract = portal_contract(request)
    if contract is None:
        messages.error(request, "Sesi habis. Silakan masukkan PIN ulang.")
        return redirect("public_payment_step1")
    return _render_tenant_home(request, contract)


@require_POST
def tenant_upload_proof(request, invoice_id):
    """Attach a proof to one invoice and return to the Tenant home (R-022)."""
    contract = portal_contract(request)
    if contract is None:
        messages.error(request, "Sesi habis. Silakan masukkan PIN ulang.")
        return redirect("public_payment_step1")

    invoice = billing.tenant_visible_invoices(contract).filter(pk=invoice_id).first()
    if invoice is None:
        messages.error(request, payments.NOT_PAYABLE)
        return redirect("tenant_home")

    form = PaymentUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        error = (form.errors.get("payment_proof_file") or [PaymentUploadForm.RULE])[0]
        return _render_tenant_home(
            request, contract, error_invoice_id=invoice.pk, error=str(error), status=400
        )
    try:
        payments.submit_proof(contract, invoice, form.cleaned_data["payment_proof_file"])
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        messages.success(request, "Bukti diterima, menunggu diperiksa.")
    return redirect("tenant_home")


def _render_tenant_home(request, contract, *, error_invoice_id=None, error="", status=200):
    open_invoices = billing.tenant_open_invoices(contract)
    for card in open_invoices:
        if card.invoice.pk == error_invoice_id:
            card.upload_error = error
    context = {
        "contract": contract,
        "location": contract.room.kost_location,
        "open_invoices": open_invoices,
        "paid_invoices": billing.tenant_visible_invoices(contract)
        .filter(status="LUNAS")
        .order_by("-billing_period_start")[:3],
        "open_ticket_count": MaintenanceTicket.objects.filter(
            contract=contract, status__in=OPEN_TICKET_STATUSES
        ).count(),
        "hide_sidebar": True,
    }
    return render(request, "finance/tenant_home.html", context, status=status)


def public_payment_history(request):
    """
    Halaman Riwayat Pembayaran (Publik - Session Based)
    """
    # 1. Cek Keamanan Sesi (Wajib sudah validasi PIN dan kontrak aktif)
    contract = portal_contract(request)
    if contract is None:
        messages.error(request, "Sesi habis. Silakan masukkan PIN ulang.")
        return redirect("public_payment_step1")

    # Ambil tagihan yang sudah boleh dilihat penghuni (R-015), urutkan dari yang terbaru
    invoices = billing.tenant_visible_invoices(contract).order_by("-billing_period_start")

    # E-05 fix: Pagination untuk riwayat pembayaran
    paginator = Paginator(invoices, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    context = {
        "contract": contract,
        "invoices": page_obj,
        "page_obj": page_obj,
        "hide_sidebar": True,  # Pastikan sidebar admin tidak muncul
    }
    return render(request, "finance/payment_history.html", context)


def public_logout(request):
    """
    Logout Portal Publik — Hapus session penghuni (B-FLOW-04)
    """
    request.session.pop(SESSION_CONTRACT_KEY, None)
    messages.info(request, "Anda telah keluar. Silakan masukkan PIN untuk masuk kembali.")
    return redirect("public_payment_step1")


@require_POST
@login_required(login_url="/accounts/login/")
def verify_payment(request, payment_id, action):
    """Approve or reject a payment from the invoice page (R-017)."""
    payment = get_scoped_or_404(
        Payment.objects.select_related("invoice__contract__tenant"),
        request.user,
        "invoice__contract__room__kost_location",
        id=payment_id,
    )
    if action not in ("approve", "reject"):
        messages.error(request, "Aksi tidak valid.")
        return redirect("dashboard")

    invoice = payment.invoice
    name = invoice.contract.tenant.full_name
    reason = request.POST.get("rejection_note", "")
    try:
        if action == "approve":
            payments.approve(payment, by=request.user)
        else:
            payments.reject(payment, by=request.user, reason=reason)
    except ValidationError as exc:
        if getattr(exc, "code", None) == "reason_required":
            return _render_invoice_detail(
                request, invoice, reject_error=payments.REASON_REQUIRED, status=400
            )
        messages.error(request, exc.messages[0])
        return redirect("invoice_detail", pk=invoice.pk)

    log_action(
        request,
        "PAYMENT_APPROVED" if action == "approve" else "PAYMENT_REJECTED",
        f"Invoice #{invoice.pk}",
        f"Tenant: {name}, Amount: {invoice.total_amount}, Reason: {reason.strip() or '-'}",
    )
    if action == "approve":
        messages.success(request, f"Pembayaran {name} disetujui.")
    else:
        messages.error(request, f"Pembayaran {name} ditolak. Alasan terlihat oleh penghuni.")
    return redirect("invoice_detail", pk=invoice.pk)


@login_required(login_url="/accounts/login/")
def invoice_list(request):
    """
    Halaman Daftar Semua Tagihan (Admin) - FIXED SECURITY
    """
    status_filter = request.GET.get("status")
    search_query = request.GET.get("q")

    # 1. Base Query (C-PERF-03 fix: select_related untuk menghindari N+1)
    invoices = (
        Invoice.objects.select_related("contract__tenant", "contract__room__kost_location")
        .prefetch_related("payments")
        .order_by("-due_date")
    )

    # 2. SECURITY FILTER (BUG FIX)
    # Admin biasa HANYA boleh melihat tagihan di lokasinya
    invoices = scoped(invoices, request.user, "contract__room__kost_location")

    # 3. Filter by Status
    if status_filter:
        invoices = invoices.filter(status=status_filter)

    # 4. Search
    if search_query:
        invoices = invoices.filter(
            Q(contract__tenant__full_name__icontains=search_query)
            | Q(contract__room__room_number__icontains=search_query)
        )

    # C-PAGE-02: Pagination
    paginator = Paginator(invoices, 25)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    can_issue_simultaneous = False
    try:
        user_location = location_for(request.user)
    except NoLocation:
        user_location = None
    else:
        if user_location is None:
            can_issue_simultaneous = KostLocation.objects.filter(
                billing_mode=KostLocation.BillingMode.SIMULTANEOUS
            ).exists()
        else:
            can_issue_simultaneous = (
                user_location.billing_mode == KostLocation.BillingMode.SIMULTANEOUS
            )

    context = {
        "invoices": page_obj,
        "page_obj": page_obj,
        "search_query": search_query,
        "current_status": status_filter,
        "can_issue_simultaneous": can_issue_simultaneous,
    }
    return render(request, "finance/invoice_list.html", context)


@login_required(login_url="/accounts/login/")
def invoice_detail(request, pk):
    """
    Halaman Detail Tagihan & Input Listrik (Admin)
    """
    invoice = get_scoped_or_404(
        Invoice.objects.all(), request.user, "contract__room__kost_location", pk=pk
    )

    form = None
    if request.method == "POST":
        # W2: serialize electricity writes against payment verification on the invoice row.
        # Lock order (all flows): Invoice first, then Payment (see finance/payments.py).
        with transaction.atomic():
            locked_invoice = (
                Invoice.objects.select_for_update()
                .select_related("contract__room__kost_location")
                .get(pk=pk)
            )

            # W2/W3/BQ-5: paid or awaiting-verification invoices are financially immutable
            if locked_invoice.status in ("LUNAS", "MENUNGGU_VERIFIKASI"):
                messages.error(
                    request,
                    "Nilai tagihan ini tidak dapat diubah karena sudah dibayar atau menunggu verifikasi.",
                )
                return redirect("invoice_detail", pk=pk)
            if not billing.room_requires_meter(locked_invoice.contract.room):
                messages.error(
                    request,
                    "Kamar atau lokasi ini tidak menagih listrik lewat aplikasi; input meteran tidak diperlukan.",
                )
                return redirect("invoice_detail", pk=pk)

            electricity = ElectricityReading.objects.filter(invoice=locked_invoice).first()
            if electricity:
                form = ElectricityForm(request.POST, instance=electricity)
            else:
                form = ElectricityForm(request.POST)

            if form.is_valid():
                reading = form.save(commit=False)
                reading.invoice = locked_invoice  # Hubungkan ke invoice ini
                try:
                    reading.save()  # Logic save() di models.py akan otomatis hitung total
                except ValidationError:
                    # W2: guard model menolak bila status berubah tanpa row-lock (mis. SQLite dev)
                    messages.error(
                        request,
                        "Nilai tagihan ini tidak dapat diubah karena sudah dibayar atau menunggu verifikasi.",
                    )
                    return redirect("invoice_detail", pk=pk)
                messages.success(request, "Data listrik berhasil disimpan & tagihan diupdate.")
                return redirect("invoice_detail", pk=pk)

            # Invalid form: fall through and re-render with the bound form (zero writes)
            invoice = locked_invoice

    return _render_invoice_detail(request, invoice, form=form)


def _render_invoice_detail(request, invoice, *, form=None, reject_error="", status=200):
    electricity = ElectricityReading.objects.filter(invoice=invoice).first()
    requires_meter = billing.room_requires_meter(invoice.contract.room)
    if form is None:
        form = (
            ElectricityForm(instance=electricity)
            if electricity
            else ElectricityForm(
                initial={
                    "rate_per_kwh": invoice.contract.room.kost_location.electricity_rate_per_kwh
                }
            )
        )
    context = {
        "invoice": invoice,
        "form": form,
        "electricity": electricity,
        "requires_meter": requires_meter,
        "plate_state": "meter"
        if requires_meter and not electricity and invoice.status in ("BELUM_LUNAS", "TELAT_BAYAR")
        else _INVOICE_PLATE_STATE.get(invoice.status, "unpaid"),
        "latest_payment": invoice.payments.order_by("-uploaded_at", "-pk").first(),
        "reject_error": reject_error,
    }
    return render(request, "finance/invoice_detail.html", context, status=status)


@login_required(login_url="/accounts/login/")
def operation_list(request):
    """
    Halaman Daftar Biaya Operasional
    """
    costs = OperationCost.objects.select_related("kost_location", "admin").order_by(
        "-incurred_date"
    )

    # Scope operating costs to Staff's assigned location
    costs = scoped(costs, request.user, "kost_location")

    total_expenses = costs.aggregate(Sum("amount"))["amount__sum"] or 0

    # A-05 fix: KPI "Total Bulan Ini" terpisah dari total keseluruhan
    now = timezone.now()
    monthly_expenses = (
        costs.filter(incurred_date__month=now.month, incurred_date__year=now.year).aggregate(
            Sum("amount")
        )["amount__sum"]
        or 0
    )

    # C-PAGE-03: Pagination
    paginator = Paginator(costs, 25)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    context = {
        "costs": page_obj,
        "page_obj": page_obj,
        "total_expenses": total_expenses,
        "monthly_expenses": monthly_expenses,
    }
    return render(request, "finance/operation_list.html", context)


@login_required(login_url="/accounts/login/")
def operation_create(request):
    """
    Form Tambah Biaya Baru
    """
    # W8: hanya superuser atau staff dengan lokasi yang boleh mencatat pengeluaran
    try:
        user_location = location_for(request.user)
    except NoLocation:
        msg = (
            "Akses ditolak. Hanya admin/staff yang dapat mencatat pengeluaran."
            if not request.user.is_staff
            else "Akses ditolak. Akun admin belum ditugaskan ke lokasi manapun."
        )
        messages.error(request, msg)
        return redirect("dashboard")

    if request.method == "POST":
        form = OperationCostForm(request.POST, request.FILES)
        if form.is_valid():
            cost = form.save(commit=False)
            cost.admin = request.user  # Catat siapa yang input

            # Security: Jika bukan superuser, paksa lokasi sesuai admin
            if user_location is not None:
                cost.kost_location = user_location

            cost.save()
            messages.success(request, "Pengeluaran berhasil dicatat.")
            return redirect("operation_list")
    else:
        form = OperationCostForm()
        # G-01 fix: Filter dropdown lokasi untuk admin biasa
        if user_location is not None:
            cast(
                ModelChoiceField, form.fields["kost_location"]
            ).queryset = KostLocation.objects.filter(pk=user_location.pk)
            form.fields["kost_location"].initial = user_location

    return render(
        request, "finance/operation_form.html", {"form": form, "title": "Catat Pengeluaran"}
    )


@login_required(login_url="/accounts/login/")
def operation_update(request, pk):
    """
    Form Edit Biaya Operasional (B-CRUD-02)
    """
    cost = get_scoped_or_404(OperationCost.objects.all(), request.user, "kost_location", pk=pk)
    user_location = location_for(request.user)

    if request.method == "POST":
        form = OperationCostForm(request.POST, request.FILES, instance=cost)
        if form.is_valid():
            updated_cost = form.save(commit=False)
            # Security: Jika bukan superuser, paksa lokasi sesuai admin
            if user_location is not None:
                updated_cost.kost_location = user_location
            updated_cost.save()
            messages.success(request, "Data pengeluaran berhasil diperbarui.")
            return redirect("operation_list")
    else:
        form = OperationCostForm(instance=cost)

    return render(
        request, "finance/operation_form.html", {"form": form, "title": "Edit Pengeluaran"}
    )


@require_POST
@login_required(login_url="/accounts/login/")
def operation_delete(request, pk):
    """
    Hapus Biaya Operasional (B-CRUD-02)
    """
    cost = get_scoped_or_404(OperationCost.objects.all(), request.user, "kost_location", pk=pk)

    cost.delete()
    # SEC-12: Audit log deletion
    log_action(
        request,
        "OPERATION_COST_DELETED",
        f"OperationCost #{pk}",
        f"Category: {cost.get_category_display()}, Amount: {cost.amount}",
    )
    messages.success(request, "Data pengeluaran berhasil dihapus.")
    return redirect("operation_list")


@login_required(login_url="/accounts/login/")
def print_receipt(request, pk):
    """
    Halaman Cetak Kwitansi (Hanya untuk yang LUNAS)
    """
    invoice = get_scoped_or_404(
        Invoice.objects.all(), request.user, "contract__room__kost_location", pk=pk
    )

    # Security: Hanya boleh cetak jika sudah LUNAS
    if invoice.status != "LUNAS":
        messages.error(request, "Hanya tagihan LUNAS yang bisa dicetak kwitansinya.")
        return redirect("invoice_list")

    context = {
        "invoice": invoice,
        "payment": invoice.payments.filter(status="APPROVED")
        .order_by("verified_at", "id")
        .last(),  # W1: hanya pembayaran yang disetujui
        "admin_name": request.user.get_full_name() or request.user.username,
        "print_date": timezone.now(),
    }
    return render(request, "finance/print_receipt.html", context)


def public_report_create(request):
    """
    Halaman Buat Laporan Kerusakan (Publik)
    """
    # Cek Sesi (Keamanan)
    contract = portal_contract(request)
    if contract is None:
        messages.error(request, "Sesi habis. Masukkan PIN ulang.")
        return redirect("public_payment_step1")

    if request.method == "POST":
        form = MaintenanceForm(request.POST, request.FILES)
        if form.is_valid():
            ticket = form.save(commit=False)
            ticket.contract = contract
            ticket.save()
            messages.success(
                request, "Laporan kerusakan berhasil dikirim! Admin akan segera mengecek."
            )
            return redirect("public_report_list")
    else:
        form = MaintenanceForm()

    return render(
        request,
        "finance/report_form.html",
        {"form": form, "contract": contract, "hide_sidebar": True},
    )


def public_report_list(request):
    """
    Halaman Riwayat Laporan Kerusakan (Publik)
    """
    contract = portal_contract(request)
    if contract is None:
        return redirect("public_payment_step1")
    tickets = MaintenanceTicket.objects.filter(contract=contract).order_by("-created_at")

    # H-03 fix: Pagination untuk riwayat laporan
    paginator = Paginator(tickets, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "finance/report_list.html",
        {"tickets": page_obj, "page_obj": page_obj, "contract": contract, "hide_sidebar": True},
    )


@login_required(login_url="/accounts/login/")
def admin_ticket_list(request):
    """
    Daftar Laporan Kerusakan (Dengan Filter Status & Kamar)
    """
    # 1. Base Query (C-PERF-05 fix: select_related)
    tickets = MaintenanceTicket.objects.select_related(
        "contract__tenant", "contract__room__kost_location"
    ).order_by("-created_at")

    # 2. Ambil Daftar Kamar untuk Dropdown Filter
    # (Hanya tampilkan kamar yang ada di lokasi admin tersebut)
    rooms = Room.objects.all().order_by("room_number")

    # 3. Security Filter (Lokasi)
    tickets = scoped(tickets, request.user, "contract__room__kost_location")
    rooms = scoped(rooms, request.user, "kost_location")

    # 4. Filter Status (URL ?status=...)
    status_filter = request.GET.get("status")
    if status_filter:
        tickets = tickets.filter(status=status_filter)

    # 5. Filter Kamar (URL ?room=ID) - FITUR BARU
    room_filter = request.GET.get("room")
    if room_filter:
        tickets = tickets.filter(contract__room_id=room_filter)

    # C-PAGE-04: Pagination
    paginator = Paginator(tickets, 25)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    context = {
        "tickets": page_obj,
        "page_obj": page_obj,
        "rooms": rooms,
        "current_status": status_filter,
        "current_room": int(room_filter) if room_filter else None,
    }
    return render(request, "finance/ticket_list.html", context)


@login_required(login_url="/accounts/login/")
def admin_ticket_update(request, pk):
    """
    Update Status Tiket & Catat Tanggal Selesai
    """
    ticket = get_scoped_or_404(
        MaintenanceTicket.objects.all(), request.user, "contract__room__kost_location", pk=pk
    )

    if request.method == "POST":
        new_status = request.POST.get("status")
        # A-03 fix: Tegakkan state machine transitions
        # PENDING → PROSES, DITOLAK
        # PROSES → SELESAI, PENDING (rollback)
        # SELESAI → final
        # DITOLAK → final
        VALID_TRANSITIONS = {
            "PENDING": ["PROSES", "DITOLAK"],
            "PROSES": ["SELESAI", "PENDING"],
            "SELESAI": [],  # final state
            "DITOLAK": [],  # final state
        }
        valid_statuses = dict(MaintenanceTicket.STATUS_CHOICES)
        allowed = VALID_TRANSITIONS.get(ticket.status, [])

        if new_status and new_status in valid_statuses:
            if new_status not in allowed:
                messages.error(
                    request,
                    f"Tidak bisa mengubah status dari '{ticket.get_status_display()}' ke '{valid_statuses[new_status]}'. "
                    f"Transisi yang diperbolehkan: {', '.join(valid_statuses[s] for s in allowed) if allowed else 'Tidak ada (status final)'}.",
                )
                return redirect("ticket_list")

            ticket.status = new_status

            # LOGIKA BARU: Jika Selesai, catat waktunya
            if new_status == "SELESAI":
                ticket.completion_date = timezone.now()
            elif new_status != "SELESAI":
                # Jika status dikembalikan ke Proses/Pending, hapus tanggal selesainya
                ticket.completion_date = None

            ticket.save()
            messages.success(request, f"Status laporan '{ticket.title}' diperbarui.")
            return redirect("ticket_list")
        elif new_status:
            messages.error(request, "Status yang dipilih tidak valid.")
            return redirect("ticket_list")

    # Pass valid transitions to template for dynamic dropdown
    VALID_TRANSITIONS = {
        "PENDING": ["PROSES", "DITOLAK"],
        "PROSES": ["SELESAI", "PENDING"],
        "SELESAI": [],
        "DITOLAK": [],
    }
    allowed = VALID_TRANSITIONS.get(ticket.status, [])
    status_labels = dict(MaintenanceTicket.STATUS_CHOICES)
    valid_options = [(s, status_labels[s]) for s in allowed]

    return render(
        request,
        "finance/ticket_detail.html",
        {
            "ticket": ticket,
            "valid_options": valid_options,
        },
    )


@login_required(login_url="/accounts/login/")
def finance_report(request):
    """
    Dashboard Analisis Keuangan (Multi-Chart & Filter)
    """
    # 1. Handle Filter
    current_year = datetime.datetime.now().year
    form = ReportFilterForm(request.GET or {"year": current_year})

    selected_year = current_year
    selected_location = None

    if form.is_valid():
        selected_year = int(form.cleaned_data["year"])
        selected_location = form.cleaned_data["kost_location"]

    # 2. Base Query
    invoices = Invoice.objects.filter(billing_period_start__year=selected_year, status="LUNAS")
    costs = OperationCost.objects.filter(incurred_date__year=selected_year)

    # Filter Lokasi (Logic Security + Logic Pilihan User)
    location_label = "Semua Lokasi"

    try:
        user_loc = location_for(request.user)
    except NoLocation:
        messages.error(request, "Anda tidak memiliki akses ke laporan keuangan.")
        return redirect("dashboard")

    if user_loc is not None:
        invoices = invoices.filter(contract__room__kost_location=user_loc)
        costs = costs.filter(kost_location=user_loc)
        location_label = user_loc.name
    elif selected_location:
        # Jika Superuser memilih lokasi tertentu
        invoices = invoices.filter(contract__room__kost_location=selected_location)
        costs = costs.filter(kost_location=selected_location)
        location_label = selected_location.name

    # 3. Aggregasi Bulanan (Untuk Grafik Trend)
    monthly_data = []
    total_income = 0
    total_expense = 0

    for month in range(1, 13):
        income = (
            invoices.filter(billing_period_start__month=month).aggregate(Sum("total_amount"))[
                "total_amount__sum"
            ]
            or 0
        )
        expense = (
            costs.filter(incurred_date__month=month).aggregate(Sum("amount"))["amount__sum"] or 0
        )
        profit = income - expense

        monthly_data.append(
            {
                "month_name": month_name(month),
                "income": float(income),
                "expense": float(expense),
                "profit": float(profit),
            }
        )
        total_income += income
        total_expense += expense

    # 4. Aggregasi Kategori Pengeluaran (Untuk Pie Chart)
    # Contoh: Listrik: 5jt, Air: 1jt
    expense_breakdown = costs.values("category").annotate(total=Sum("amount")).order_by("-total")

    # Siapkan data JSON untuk Chart.js
    chart_labels = [d["month_name"] for d in monthly_data]
    chart_income = [d["income"] for d in monthly_data]
    chart_expense = [d["expense"] for d in monthly_data]

    pie_labels = [item["category"] for item in expense_breakdown]
    pie_data = [float(item["total"]) for item in expense_breakdown]

    context = {
        "form": form,
        "year": selected_year,
        "location_label": location_label,
        "total_income": total_income,
        "total_expense": total_expense,
        "net_profit": total_income - total_expense,
        "monthly_data": monthly_data,
        # Data Charts
        "chart_labels": chart_labels,
        "chart_income": chart_income,
        "chart_expense": chart_expense,
        "pie_labels": pie_labels,
        "pie_data": pie_data,
    }
    return render(request, "finance/report_dashboard.html", context)


@login_required(login_url="/accounts/login/")
def export_finance_excel(request):
    """
    Export Excel Professional (.xlsx) dengan Multiple Sheets
    """
    # ... (Ambil logika filter yang SAMA PERSIS dengan finance_report di atas) ...
    # Agar kode singkat, saya asumsikan variabel 'invoices' dan 'costs' sudah terfilter
    # (Dalam praktek nyata, sebaiknya buat service function agar tidak copy-paste logic)

    # --- REPEAT LOGIC FILTER (Singkat) ---
    year = int(request.GET.get("year", datetime.datetime.now().year))
    loc_id = request.GET.get("kost_location")

    # C-PERF-02 fix: select_related untuk Excel export
    invoices = (
        Invoice.objects.filter(billing_period_start__year=year, status="LUNAS")
        .select_related("contract__tenant", "contract__room")
        .prefetch_related("payments__verified_by")
    )
    costs = OperationCost.objects.filter(incurred_date__year=year).select_related(
        "kost_location", "admin"
    )

    try:
        loc = location_for(request.user)
    except NoLocation:
        messages.error(request, "Anda tidak memiliki akses ke laporan keuangan.")
        return redirect("dashboard")

    if loc is not None:
        invoices = invoices.filter(contract__room__kost_location=loc)
        costs = costs.filter(kost_location=loc)
    elif loc_id:
        invoices = invoices.filter(contract__room__kost_location_id=loc_id)
        costs = costs.filter(kost_location_id=loc_id)
    # -------------------------------------

    # SETUP WORKBOOK
    wb = openpyxl.Workbook()

    # --- SHEET 1: RINGKASAN ---
    ws1 = wb.active
    assert ws1 is not None  # a new Workbook always has one sheet
    ws1.title = "Ringkasan Bulanan"

    # Header Style
    font_bold = Font(bold=True)
    headers = ["Bulan", "Pemasukan (Periode Tagihan)", "Pengeluaran", "Profit Bersih"]
    ws1.append(headers)
    for cell in ws1[1]:
        cell.font = font_bold

    # Isi Data
    for month in range(1, 13):
        income = (
            invoices.filter(billing_period_start__month=month).aggregate(Sum("total_amount"))[
                "total_amount__sum"
            ]
            or 0
        )
        expense = (
            costs.filter(incurred_date__month=month).aggregate(Sum("amount"))["amount__sum"] or 0
        )
        profit = income - expense
        ws1.append([month_name(month), income, expense, profit])

    # --- SHEET 2: DETAIL PEMASUKAN ---
    ws2 = wb.create_sheet(title="Rincian Pemasukan")
    ws2.append(["Tanggal", "Penghuni", "Kamar", "Jumlah", "Admin Verifikasi"])
    for cell in ws2[1]:
        cell.font = font_bold

    for inv in invoices.order_by("billing_period_start"):
        # Ambil admin yang verifikasi pembayaran terakhir
        approved_payments = [p for p in inv.payments.all() if p.status == "APPROVED"]
        latest_approved = max(
            approved_payments,
            key=lambda p: (p.verified_at or p.uploaded_at, p.id),
            default=None,
        )
        verifier = (
            latest_approved.verified_by.username
            if latest_approved and latest_approved.verified_by
            else "-"
        )
        ws2.append(
            [
                inv.billing_period_start,
                inv.contract.tenant.full_name,
                inv.contract.room.room_number,
                inv.total_amount,
                verifier,
            ]
        )

    # --- SHEET 3: DETAIL PENGELUARAN ---
    ws3 = wb.create_sheet(title="Rincian Operasional")
    ws3.append(["Tanggal", "Kategori", "Keterangan", "Jumlah", "Admin"])
    for cell in ws3[1]:
        cell.font = font_bold

    for cost in costs.order_by("incurred_date"):
        ws3.append(
            [
                cost.incurred_date,
                cost.get_category_display(),
                cost.description,
                cost.amount,
                cost.admin.username if cost.admin else "-",
            ]
        )

    # RESPONSE
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="Laporan_Keuangan_EKM_{year}.xlsx"'
    wb.save(response)
    return response


_INVOICE_PLATE_STATE: dict[str, str] = {
    "LUNAS": "paid",
    "MENUNGGU_VERIFIKASI": "wait",
    "TELAT_BAYAR": "late",
}


def _resolve_simultaneous_location(
    request,
) -> tuple[KostLocation, list[KostLocation]]:
    """Resolve the target simultaneous location for Staff/Owner, or raise Http404."""
    try:
        user_location = location_for(request.user)
    except NoLocation as exc:
        raise Http404 from exc

    if user_location is not None:
        if user_location.billing_mode != KostLocation.BillingMode.SIMULTANEOUS:
            raise Http404
        return user_location, []

    simultaneous_locations = list(
        KostLocation.objects.filter(billing_mode=KostLocation.BillingMode.SIMULTANEOUS).order_by(
            "name"
        )
    )
    if not simultaneous_locations:
        raise Http404

    loc_param = (
        request.POST.get("location") if request.method == "POST" else request.GET.get("location")
    ) or ""
    if loc_param:
        matched = next((loc for loc in simultaneous_locations if str(loc.pk) == loc_param), None)
        if matched is None:
            raise Http404
        return matched, simultaneous_locations

    return simultaneous_locations[0], simultaneous_locations


@login_required(login_url="/accounts/login/")
def issue_invoices(request):
    """Preview and issue monthly invoices for a simultaneous-billing location (R-014)."""
    location, simultaneous_locations = _resolve_simultaneous_location(request)

    today = timezone.localdate()
    this_ym = (today.year, today.month)
    next_ym = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    period_options = [
        {
            "key": f"{y:04d}-{m:02d}",
            "year": y,
            "month": m,
            "label": f"{month_name(m)} {y}",
            "caption": "Bulan ini" if idx == 0 else "Bulan depan",
        }
        for idx, (y, m) in enumerate((this_ym, next_ym))
    ]
    allowed_periods = {opt["key"]: opt for opt in period_options}

    if request.method == "POST":
        selected_key = request.POST.get("period", "")
        selected = allowed_periods.get(selected_key)
        if selected is None:
            return HttpResponseBadRequest("Periode tidak valid.")
        year = cast(int, selected["year"])
        month = cast(int, selected["month"])
        created = billing.issue(location, year, month, by=request.user)
        message = f"{len(created)} tagihan diterbitkan untuk periode {selected['label']}."
        if created:
            messages.success(request, message)
        else:
            messages.info(request, message)
        return redirect("invoice_list")

    selected_key = request.GET.get("period", "")
    if selected_key not in allowed_periods:
        selected_key = period_options[0]["key"]
    selected = allowed_periods[selected_key]
    year = cast(int, selected["year"])
    month = cast(int, selected["month"])

    plan = billing.preview(location, year, month)
    total_rent = sum((c.monthly_rent_amount for c in plan.to_create), Decimal("0"))
    existing_rows = [
        {
            "invoice": inv,
            "plate_state": _INVOICE_PLATE_STATE.get(inv.status, "unpaid"),
        }
        for inv in plan.existing
    ]

    return render(
        request,
        "finance/issue_invoices.html",
        {
            "location": location,
            "simultaneous_locations": simultaneous_locations,
            "period_options": period_options,
            "selected_period": selected,
            "to_create": plan.to_create,
            "to_create_count": len(plan.to_create),
            "existing_rows": existing_rows,
            "existing_count": len(existing_rows),
            "total_rent": total_rent,
        },
    )
