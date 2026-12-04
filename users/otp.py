"""TOTP 2FA enrolment, verification, decorator, and Owner device reset (EKM-34)."""

from base64 import b32encode, b64encode
from collections.abc import Callable
from functools import wraps
from io import BytesIO
from typing import Any, Protocol, cast

import qrcode
import qrcode.image.svg
from axes.handlers.proxy import AxesProxyHandler
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.signals import user_login_failed
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django_otp import login as otp_login  # pyright: ignore[reportMissingTypeStubs,reportUnknownVariableType]  (django-otp ships no type stubs)
from django_otp.plugins.otp_static.models import (  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no type stubs
    StaticDevice,
    StaticToken,
)
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no type stubs

from config.security import log_action  # pyright: ignore[reportUnknownVariableType]  (legacy module is basic-checked)
from users.models import User

BACKUP_CODE_COUNT = 8


class _TokenDevice(Protocol):
    def verify_token(self, token: str) -> bool: ...


def _audit(request: HttpRequest, action: str, target: str, detail: str) -> None:
    cast(Callable[[HttpRequest, str, str, str], None], log_action)(request, action, target, detail)


def _otp_login(request: HttpRequest, device: Any) -> None:
    cast(Callable[[HttpRequest, Any], None], otp_login)(request, device)


def _verify_device_token(device: Any, token: str) -> bool:
    return bool(cast(_TokenDevice, device).verify_token(token))


def has_confirmed_totp(user: User) -> bool:
    """Return True when the user has at least one confirmed TOTP device."""
    return TOTPDevice.objects.filter(user=user, confirmed=True).exists()


def is_otp_verified(request: HttpRequest) -> bool:
    """Return True when the authenticated request user has passed OTP in this session."""
    is_verified = getattr(request.user, "is_verified", None)
    return bool(request.user.is_authenticated and callable(is_verified) and is_verified())


def format_secret_b32(device: TOTPDevice) -> str:
    """Return the device's Base32 secret without padding for manual authenticator entry."""
    return b32encode(device.bin_key).decode("ascii").rstrip("=")


def qr_data_uri(otpauth_url: str) -> str:
    """Render an otpauth URI as a self-contained SVG data URI (no external hosts)."""
    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(otpauth_url)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = BytesIO()
    img.save(buf)
    encoded = b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def get_or_create_unconfirmed_device(user: User) -> TOTPDevice:
    """Return the user's pending TOTP device or create a new unconfirmed one."""
    device = TOTPDevice.objects.filter(user=user, confirmed=False).order_by("id").first()
    if device is None:
        device = TOTPDevice.objects.create(user=user, name="default", confirmed=False)
    return device


@transaction.atomic
def issue_backup_codes(user: User) -> list[str]:
    """Replace any existing static backup device with 8 fresh one-time codes."""
    StaticDevice.objects.filter(user=user).delete()
    static_device = StaticDevice.objects.create(user=user, name="backup", confirmed=True)
    codes: list[str] = []
    for _ in range(BACKUP_CODE_COUNT):
        code = StaticToken.random_token()
        StaticToken.objects.create(device=static_device, token=code)
        codes.append(code)
    return codes


@transaction.atomic
def reset_user_otp(user: User) -> int:
    """Delete all TOTP and static backup devices for a user."""
    totp_deleted, _ = TOTPDevice.objects.filter(user=user).delete()
    static_deleted, _ = StaticDevice.objects.filter(user=user).delete()
    return int(totp_deleted + static_deleted)


def _safe_next_url(request: HttpRequest) -> str:
    candidate = request.POST.get("next") or request.GET.get("next") or ""
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return str(settings.LOGIN_REDIRECT_URL)


def _axes_is_locked(request: HttpRequest, username: str) -> bool:
    checker = cast(Callable[..., bool], AxesProxyHandler.is_locked)  # pyright: ignore[reportUnknownMemberType]  (django-axes omits parameter annotations)
    return bool(checker(request, credentials={"username": username}))


def _axes_lockout_response(request: HttpRequest, username: str) -> HttpResponseForbidden:
    request.axes_locked_out = True  # type: ignore[attr-defined]  # AxesMiddleware reads this attribute on request
    request.axes_credentials = {"username": username}  # type: ignore[attr-defined]  # AxesMiddleware reads this attribute on request
    return HttpResponseForbidden(
        "Terlalu banyak percobaan gagal. Silakan coba lagi setelah 15 menit."
    )


def _axes_record_failure(request: HttpRequest, username: str) -> None:
    user_login_failed.send(
        sender=__name__,
        credentials={"username": username},
        request=request,
    )


_base_login_view = auth_views.LoginView.as_view(
    template_name="auth/login.html", extra_context={"hide_sidebar": True}
)


def rate_limited_login(request: HttpRequest) -> HttpResponse:
    """Enforce django-axes lockout on /accounts/login/ even when ModelBackend is used."""
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        if username and _axes_is_locked(request, username):
            return _axes_lockout_response(request, username)
    return _base_login_view(request)


def staff_otp_required[**P, R: HttpResponse](
    view_func: Callable[P, R],
) -> Callable[P, R]:
    """Require an authenticated user with a verified OTP device in this session."""

    @wraps(view_func)
    def _wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        request = cast(HttpRequest, args[0])
        if not request.user.is_authenticated:
            login_url = reverse("login")
            return cast(R, redirect(f"{login_url}?next={request.get_full_path()}"))
        if is_otp_verified(request):
            return view_func(*args, **kwargs)
        assert isinstance(request.user, User)
        target_name = "otp_verify" if has_confirmed_totp(request.user) else "otp_enrol"
        target_url = reverse(target_name)
        return cast(R, redirect(f"{target_url}?next={request.get_full_path()}"))

    return cast(Callable[P, R], _wrapped)


class StaffOTPRequiredMixin:
    """CBV mixin enforcing authenticated + verified OTP session."""

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not request.user.is_authenticated:
            login_url = reverse("login")
            return redirect(f"{login_url}?next={request.get_full_path()}")
        if is_otp_verified(request):
            return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]  # Django CBV mixin MRO delegates to View.dispatch
        assert isinstance(request.user, User)
        target_name = "otp_verify" if has_confirmed_totp(request.user) else "otp_enrol"
        target_url = reverse(target_name)
        return redirect(f"{target_url}?next={request.get_full_path()}")


@never_cache
@login_required(login_url="/accounts/login/")
def otp_enrol(request: HttpRequest) -> HttpResponse:
    """First-sign-in TOTP enrolment: show secret + QR, confirm with code, issue 8 backup codes."""
    assert isinstance(request.user, User)
    next_url = _safe_next_url(request)

    if has_confirmed_totp(request.user):
        return redirect("dashboard" if is_otp_verified(request) else "otp_verify")

    if _axes_is_locked(request, request.user.username):
        return _axes_lockout_response(request, request.user.username)

    device = get_or_create_unconfirmed_device(request.user)
    error = ""

    if request.method == "POST":
        token = (request.POST.get("token") or "").strip()
        if token.isdigit() and len(token) == 6 and _verify_device_token(device, token):
            device.confirmed = True
            device.save(update_fields=["confirmed"])
            _otp_login(request, device)
            AxesProxyHandler.reset_attempts(username=request.user.username)
            backup_codes = issue_backup_codes(request.user)
            _audit(request, "OTP_ENROLLED", request.user.username, "TOTP device confirmed")
            resp = render(
                request,
                "users/otp_backup_codes.html",
                {
                    "backup_codes": backup_codes,
                    "next_url": next_url,
                    "hide_sidebar": True,
                },
            )
            resp["Cache-Control"] = "no-store"
            return resp

        _axes_record_failure(request, request.user.username)
        if _axes_is_locked(request, request.user.username):
            return _axes_lockout_response(request, request.user.username)
        error = "Kode 6 digit tidak valid. Pastikan waktu perangkat sesuai dan coba lagi."

    resp = render(
        request,
        "users/otp_enrol.html",
        {
            "secret_b32": format_secret_b32(device),
            "qr_uri": qr_data_uri(device.config_url),
            "error": error,
            "next_url": next_url,
            "hide_sidebar": True,
        },
    )
    resp["Cache-Control"] = "no-store"
    return resp


def _verify_totp_or_backup(
    user: User, token: str, backup_code: str
) -> TOTPDevice | StaticDevice | None:
    if token:
        if not (token.isdigit() and len(token) == 6):
            return None
        for totp_dev in TOTPDevice.objects.filter(user=user, confirmed=True):
            if _verify_device_token(totp_dev, token):
                return totp_dev
        return None

    if backup_code:
        for static_dev in StaticDevice.objects.filter(user=user, confirmed=True):
            if _verify_device_token(static_dev, backup_code):
                return static_dev
        return None

    return None


@never_cache
@login_required(login_url="/accounts/login/")
def otp_verify(request: HttpRequest) -> HttpResponse:
    """Verify a 6-digit TOTP code or one-time backup code for an enrolled user."""
    assert isinstance(request.user, User)
    next_url = _safe_next_url(request)

    if not has_confirmed_totp(request.user):
        return redirect("otp_enrol")

    if is_otp_verified(request):
        return redirect(next_url)

    if _axes_is_locked(request, request.user.username):
        return _axes_lockout_response(request, request.user.username)

    totp_error = ""
    backup_error = ""

    if request.method == "POST":
        token = (request.POST.get("token") or "").strip()
        backup_code = (request.POST.get("backup_code") or "").strip()
        matched = _verify_totp_or_backup(request.user, token, backup_code)
        if matched is not None:
            _otp_login(request, matched)
            AxesProxyHandler.reset_attempts(username=request.user.username)
            _audit(request, "OTP_VERIFIED", request.user.username, type(matched).__name__)
            return redirect(next_url)

        _axes_record_failure(request, request.user.username)
        if _axes_is_locked(request, request.user.username):
            return _axes_lockout_response(request, request.user.username)

        if backup_code:
            backup_error = "Kode cadangan tidak valid atau sudah pernah dipakai."
        else:
            totp_error = "Kode 6 digit salah atau sudah kedaluwarsa. Coba kode terbaru."

    resp = render(
        request,
        "users/otp_verify.html",
        {
            "totp_error": totp_error,
            "backup_error": backup_error,
            "next_url": next_url,
            "hide_sidebar": True,
        },
    )
    resp["Cache-Control"] = "no-store"
    return resp


@staff_otp_required
@user_passes_test(lambda u: u.is_authenticated and u.is_superuser, login_url="/staff/dashboard/")
@require_POST
def staff_reset_otp(request: HttpRequest, pk: int) -> HttpResponse:
    """Owner-only action to reset a Staff member's 2FA devices (Owner uses backup codes)."""
    target = get_object_or_404(User, pk=pk, is_staff=True, is_superuser=False)
    removed = reset_user_otp(target)
    _audit(request, "OTP_DEVICE_RESET", target.username, f"Removed {removed} OTP device rows")
    messages.success(
        request,
        f"Perangkat 2FA untuk {target.username} telah direset. Staff harus mendaftar ulang saat login berikutnya.",
    )
    return redirect("staff_list")
