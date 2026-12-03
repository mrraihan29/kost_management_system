from decimal import Decimal
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from django.views.generic.edit import UpdateView

from config.security import log_action
from core import queue
from core.models import KostLocation
from core.scoping import NoLocation, get_scoped_or_404, location_for, scoped
from finance import billing
from finance.models import Invoice
from finance.payments import blocking_invoice_months, checkout
from users.models import User

from .forms import OnboardingForm, TenantForm
from .models import Tenant, TenantContract
from .onboarding import TenantData, can_staff_onboard_tenant, onboard

ONBOARDING_SESSION_KEY = "onboarded_confirmation"


@login_required(login_url="/accounts/login/")
def tenant_list(request):
    """
    Halaman Daftar Penghuni (Dengan Filter Keamanan Lokasi)
    """
    query = request.GET.get("q")

    # 1. Mulai dengan mengambil semua data (C-PERF-04 fix: prefetch contracts)
    tenants = Tenant.objects.prefetch_related(
        Prefetch(
            "contracts",
            queryset=TenantContract.objects.select_related("room__kost_location").order_by(
                "-start_date"
            ),
        )
    ).order_by("-created_at")

    # 2. CEK HAK AKSES
    tenants = scoped(tenants, request.user, "contracts__room__kost_location").distinct()

    # Hitung KPI sebelum filter pencarian agar angka tetap konstan
    total_tenants = tenants.count()
    active_tenants = tenants.filter(contracts__is_active=True).distinct().count()

    # 3. Filter Pencarian (setelah KPI dihitung)
    if query:
        tenants = tenants.filter(Q(full_name__icontains=query) | Q(phone_number__icontains=query))

    # C-PAGE-01: Pagination
    paginator = Paginator(tenants, 25)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    plate_states = {p.room_id: p.state for p in queue.room_plates(request.user)}
    for tenant in page_obj:
        contracts = list(tenant.contracts.all())
        latest = contracts[0] if contracts else None
        tenant.latest_contract = latest
        tenant.plate_state = (
            plate_states.get(latest.room_id, "paid") if latest and latest.is_active else "empty"
        )

    context = {
        "tenants": page_obj,
        "page_obj": page_obj,
        "total_tenants": total_tenants,
        "active_tenants": active_tenants,
        "search_query": query,
    }
    return render(request, "tenants/tenant_list.html", context)


def _attach_validation_errors(form: OnboardingForm, exc: ValidationError) -> None:
    if hasattr(exc, "message_dict"):
        for field_name, msgs in exc.message_dict.items():
            target = field_name if field_name in form.fields else None
            for msg in msgs:
                form.add_error(target, msg)
    else:
        for msg in exc.messages:
            form.add_error(None, msg)


def _resolve_returning_tenant(
    request: HttpRequest, pk: int | None, user_location: KostLocation | None
) -> Tenant | None:
    raw_pk = pk if pk is not None else request.GET.get("tenant")
    if not raw_pk:
        return None
    try:
        tenant_pk = int(raw_pk)
    except (TypeError, ValueError) as exc:
        raise Http404("Penghuni tidak ditemukan.") from exc
    tenant = get_object_or_404(Tenant, pk=tenant_pk)
    if not can_staff_onboard_tenant(tenant, user_location):
        raise Http404("Penghuni tidak ditemukan.")
    return tenant


@login_required(login_url="/accounts/login/")
def tenant_onboard(request: HttpRequest, pk: int | None = None) -> HttpResponse:
    """Single-step onboarding for a new or returning Tenant (R-016)."""
    user = cast(User, request.user)
    try:
        user_location = location_for(user)
    except NoLocation:
        messages.error(request, "Akses ditolak. Hanya admin/staff yang ditugaskan lokasi.")
        return redirect("dashboard")

    selected_tenant = _resolve_returning_tenant(request, pk, user_location)
    if selected_tenant is not None and selected_tenant.contracts.filter(is_active=True).exists():
        messages.error(
            request,
            f"{selected_tenant.full_name} sudah memiliki kontrak aktif. Checkout dulu sebelum assign kamar baru.",
        )
        return redirect("tenant_list")

    if request.method == "POST":
        form = OnboardingForm(request.POST, request.FILES, user=user, tenant=selected_tenant)
        if form.is_valid():
            tenant_arg: TenantData | Tenant = (
                selected_tenant
                if selected_tenant is not None
                else TenantData(
                    full_name=form.cleaned_data["full_name"],
                    phone_number=form.cleaned_data["phone_number"],
                    emergency_contact_phone=form.cleaned_data["emergency_contact_phone"],
                    ktp_photo=form.cleaned_data.get("ktp_photo"),
                )
            )
            try:
                contract = onboard(
                    tenant_arg,
                    room=form.cleaned_data["room"],
                    move_in=form.cleaned_data["start_date"],
                    rent=cast(Decimal, form.cleaned_data["monthly_rent_amount"]),
                    by=user,
                )
            except PermissionDenied as exc:
                raise Http404("Kamar atau penghuni tidak ditemukan.") from exc
            except ValidationError as exc:
                _attach_validation_errors(form, exc)
            else:
                request.session[ONBOARDING_SESSION_KEY] = {
                    "contract_id": contract.pk,
                    "pin": contract.payment_pin,
                }
                return redirect("tenant_onboard_done")
    else:
        form = OnboardingForm(user=user, tenant=selected_tenant)

    room_choices = list(cast(Any, form.fields["room"]).queryset)
    return render(
        request,
        "tenants/onboard.html",
        {
            "confirmed": False,
            "form": form,
            "selected_tenant": selected_tenant,
            "room_choices": room_choices,
            "is_owner": user_location is None,
        },
    )


@login_required(login_url="/accounts/login/")
def tenant_onboard_done(request: HttpRequest) -> HttpResponse:
    """One-time PIN and first-invoice confirmation after successful onboarding."""
    user = cast(User, request.user)
    try:
        location_for(user)
    except NoLocation:
        messages.error(request, "Akses ditolak. Hanya admin/staff yang ditugaskan lokasi.")
        return redirect("dashboard")

    payload = request.session.pop(ONBOARDING_SESSION_KEY, None)
    if not isinstance(payload, dict) or "contract_id" not in payload:
        return redirect("tenant_list")

    contract = get_scoped_or_404(
        TenantContract.objects.select_related("tenant", "room__kost_location"),
        user,
        "room__kost_location",
        pk=payload["contract_id"],
    )
    first_inv = contract.invoices.order_by("billing_period_start").first()
    plate_state = "meter" if billing.room_requires_meter(contract.room) else "unpaid"

    return render(
        request,
        "tenants/onboard.html",
        {
            "confirmed": True,
            "contract": contract,
            "pin": payload["pin"],
            "first_invoice": first_inv,
            "plate_state": plate_state,
            "requires_meter": billing.room_requires_meter(contract.room),
        },
    )


class TenantUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = Tenant
    form_class = TenantForm
    template_name = "tenants/tenant_form.html"
    success_url = reverse_lazy("tenant_list")
    success_message = "Data penghuni berhasil diperbarui"
    login_url = "/accounts/login/"

    def get_queryset(self):
        """W9/BQ-7: admin biasa hanya bisa edit tenant dengan kontrak AKTIF di lokasinya.
        Tenant historis (tanpa kontrak aktif) tetap terlihat di list, tapi read-only."""
        qs = super().get_queryset()
        try:
            location = location_for(cast(User, self.request.user))
        except NoLocation:
            return qs.none()
        if location is not None:
            return qs.filter(
                contracts__room__kost_location=location,
                contracts__is_active=True,
            ).distinct()
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = "Edit Penghuni"
        context["btn_text"] = "Update Data"
        return context


@login_required(login_url="/accounts/login/")
def tenant_checkout_confirm(request: HttpRequest, pk: int) -> HttpResponse:
    """No-JS confirmation page before checking out an active TenantContract (R-025)."""
    user = cast(User, request.user)
    tenant = get_scoped_or_404(Tenant.objects.all(), user, "contracts__room__kost_location", pk=pk)
    active_contract = (
        tenant.contracts.select_related("room__kost_location").filter(is_active=True).first()
    )
    if active_contract is None:
        messages.warning(request, "Penghuni ini tidak memiliki kontrak aktif.")
        return redirect("tenant_list")

    blocking_months = blocking_invoice_months(active_contract)
    plate_state = "meter" if billing.room_requires_meter(active_contract.room) else "unpaid"
    return render(
        request,
        "tenants/checkout_confirm.html",
        {
            "tenant": tenant,
            "contract": active_contract,
            "blocking_months": blocking_months,
            "plate_state": plate_state,
        },
    )


@require_POST
@login_required(login_url="/accounts/login/")
def tenant_checkout(request, pk):
    """
    Aksi Check-Out: Menonaktifkan kontrak sewa penghuni
    """
    tenant = get_scoped_or_404(
        Tenant.objects.all(), request.user, "contracts__room__kost_location", pk=pk
    )

    active_contract = (
        tenant.contracts.select_related("room__kost_location").filter(is_active=True).first()
    )
    if active_contract is None:
        messages.warning(request, "Penghuni ini tidak memiliki kontrak aktif.")
        return redirect("tenant_list")

    try:
        checkout(active_contract, by=cast(User, request.user))
    except PermissionDenied as exc:
        raise Http404("Penghuni tidak ditemukan.") from exc
    except ValidationError as exc:
        messages.warning(request, " ".join(exc.messages))
    else:
        messages.success(
            request, f"Penghuni {tenant.full_name} berhasil di-Check Out. Kamar sekarang kosong."
        )

    return redirect("tenant_list")


@require_POST
@login_required(login_url="/accounts/login/")
def tenant_delete(request, pk):
    """
    Hapus Data Penghuni (B-CRUD-01)
    Hanya bisa jika tidak punya kontrak aktif dan tidak ada invoice unpaid
    """
    tenant = get_scoped_or_404(
        Tenant.objects.all(), request.user, "contracts__room__kost_location", pk=pk
    )

    # Cek apakah punya kontrak aktif
    if tenant.contracts.filter(is_active=True).exists():
        messages.error(
            request,
            f"Tidak bisa menghapus {tenant.full_name}. Masih ada kontrak aktif. Checkout dulu.",
        )
        return redirect("tenant_list")

    # Cek apakah ada invoice yang belum lunas
    unpaid = Invoice.objects.filter(
        contract__tenant=tenant, status__in=["BELUM_LUNAS", "TELAT_BAYAR", "MENUNGGU_VERIFIKASI"]
    ).exists()
    if unpaid:
        messages.error(
            request, f"Tidak bisa menghapus {tenant.full_name}. Masih ada tagihan belum lunas."
        )
        return redirect("tenant_list")

    tenant_name = tenant.full_name
    tenant.delete()
    # SEC-12: Audit log deletion
    log_action(request, "TENANT_DELETED", f"Tenant #{pk}", f"Name: {tenant_name}")
    messages.success(request, f"Data penghuni '{tenant_name}' berhasil dihapus.")
    return redirect("tenant_list")
