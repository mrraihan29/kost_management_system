"""Tests for mandatory TOTP 2FA on Owner and Staff sign-in (EKM-34)."""

import time
from base64 import b32encode
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django_otp.oath import TOTP  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no type stubs
from django_otp.plugins.otp_static.models import (  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no type stubs
    StaticDevice,
    StaticToken,
)
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no type stubs

from core.models import KostLocation
from tenants.models import Tenant
from users.models import AdminProfile, User

pytestmark = [pytest.mark.django_db, pytest.mark.no_auto_otp]

FIXED_KEY_HEX = b"test-otp-key-20bytes".hex()
FIXED_TIME = 1_700_000_000


def _code_for(key_hex: str = FIXED_KEY_HEX, timestamp: int = FIXED_TIME) -> str:
    totp = TOTP(bytes.fromhex(key_hex), step=30, digits=6)
    totp.time = timestamp
    return f"{totp.token():06d}"


def _setup_users() -> tuple[KostLocation, User, User]:
    location = KostLocation.objects.create(
        name="Kost Ancol",
        address="Jl. Ancol",
        electricity_rate_per_kwh=Decimal("1500.00"),
    )
    owner = User.objects.create_superuser(
        username="owner_otp",
        email="owner@example.com",
        password="Password123!",
    )
    staff = User.objects.create_user(
        username="staff_otp",
        email="staff@example.com",
        password="Password123!",
        is_staff=True,
    )
    AdminProfile.objects.create(user=staff, assigned_location=location)
    return location, owner, staff


def test_unenrolled_staff_is_redirected_to_enrol_and_blocked_from_all_staff_pages() -> None:
    _setup_users()
    tenant = Tenant.objects.create(
        full_name="Siti",
        phone_number="081234567890",
        emergency_contact_phone="081298765432",
        ktp_photo=SimpleUploadedFile("ktp.png", b"png", content_type="image/png"),
    )

    client = Client()
    assert client.login(username="staff_otp", password="Password123!")

    for name in ("dashboard", "invoice_list", "room_list", "tenant_list", "password_change"):
        resp = client.get(reverse(name))
        assert resp.status_code == 302, name
        assert reverse("otp_enrol") in resp["Location"]

    media_resp = client.get(tenant.ktp_photo.url)
    assert media_resp.status_code == 403


def test_enrolment_shows_secret_and_qr_and_issues_8_backup_codes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, staff = _setup_users()
    client = Client()
    assert client.login(username="staff_otp", password="Password123!")

    enrol_url = reverse("otp_enrol")
    get_resp = client.get(enrol_url)
    assert get_resp.status_code == 200
    assert "no-store" in get_resp["Cache-Control"]

    device = TOTPDevice.objects.get(user=staff, confirmed=False)
    secret_b32 = b32encode(device.bin_key).decode("ascii").rstrip("=")
    body = get_resp.content.decode("utf-8")
    assert secret_b32 in body
    assert "data:image/svg+xml;base64," in body

    bad_post = client.post(enrol_url, {"token": "000000"})
    assert bad_post.status_code == 200
    device.refresh_from_db()
    assert device.confirmed is False

    monkeypatch.setattr(time, "time", lambda: float(FIXED_TIME))
    valid_code = _code_for(device.key)
    ok_post = client.post(enrol_url, {"token": valid_code})
    assert ok_post.status_code == 200
    assert "no-store" in ok_post["Cache-Control"]
    device.refresh_from_db()
    assert device.confirmed is True

    static_device = StaticDevice.objects.get(user=staff, confirmed=True)
    tokens = list(StaticToken.objects.filter(device=static_device).values_list("token", flat=True))
    assert len(tokens) == 8
    codes_body = ok_post.content.decode("utf-8")
    for code in tokens:
        assert code in codes_body

    assert client.get(reverse("dashboard")).status_code == 200
    # Visiting otp_enrol after confirmation redirects away (backup codes shown only once)
    assert client.get(enrol_url).status_code == 302


def test_enrolled_user_requires_valid_totp_and_rejects_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, staff = _setup_users()
    TOTPDevice.objects.create(user=staff, name="default", key=FIXED_KEY_HEX, confirmed=True)
    monkeypatch.setattr(time, "time", lambda: float(FIXED_TIME))

    client = Client()
    assert client.login(username="staff_otp", password="Password123!")

    dash_resp = client.get(reverse("dashboard"))
    assert dash_resp.status_code == 302
    assert reverse("otp_verify") in dash_resp["Location"]

    wrong_resp = client.post(reverse("otp_verify"), {"token": "999999"})
    assert wrong_resp.status_code == 200
    assert client.get(reverse("dashboard")).status_code == 302

    code = _code_for()
    ok_resp = client.post(reverse("otp_verify"), {"token": code})
    assert ok_resp.status_code == 302
    assert client.get(reverse("dashboard")).status_code == 200

    # Replay: same user logs in again within the same 30s window with the same code -> rejected
    client2 = Client()
    assert client2.login(username="staff_otp", password="Password123!")
    replay_resp = client2.post(reverse("otp_verify"), {"token": code})
    assert replay_resp.status_code == 200
    assert client2.get(reverse("dashboard")).status_code == 302


def test_backup_code_works_once_and_cannot_be_reused() -> None:
    _, _, staff = _setup_users()
    TOTPDevice.objects.create(user=staff, name="default", key=FIXED_KEY_HEX, confirmed=True)
    static_device = StaticDevice.objects.create(user=staff, name="backup", confirmed=True)
    StaticToken.objects.create(device=static_device, token="abcd1234")

    client = Client()
    assert client.login(username="staff_otp", password="Password123!")
    ok_resp = client.post(reverse("otp_verify"), {"backup_code": "abcd1234"})
    assert ok_resp.status_code == 302
    assert client.get(reverse("dashboard")).status_code == 200

    client2 = Client()
    assert client2.login(username="staff_otp", password="Password123!")
    reuse_resp = client2.post(reverse("otp_verify"), {"backup_code": "abcd1234"})
    assert reuse_resp.status_code == 200
    assert client2.get(reverse("dashboard")).status_code == 302


def test_password_change_never_removes_or_bypasses_totp_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, staff = _setup_users()
    TOTPDevice.objects.create(user=staff, name="default", key=FIXED_KEY_HEX, confirmed=True)
    monkeypatch.setattr(time, "time", lambda: float(FIXED_TIME))

    client = Client()
    assert client.login(username="staff_otp", password="Password123!")
    client.post(reverse("otp_verify"), {"token": _code_for()})

    pw_resp = client.post(
        reverse("password_change"),
        {
            "old_password": "Password123!",
            "new_password1": "NewPassword456!",
            "new_password2": "NewPassword456!",
        },
    )
    assert pw_resp.status_code == 302
    assert TOTPDevice.objects.filter(user=staff, confirmed=True).exists()

    fresh = Client()
    assert fresh.login(username="staff_otp", password="NewPassword456!")
    dash_resp = fresh.get(reverse("dashboard"))
    assert dash_resp.status_code == 302
    assert reverse("otp_verify") in dash_resp["Location"]


def test_owner_can_reset_staff_device_logged_and_cannot_reset_owner(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, owner, staff = _setup_users()
    other_owner = User.objects.create_superuser(
        username="owner2", email="o2@example.com", password="Password123!"
    )
    TOTPDevice.objects.create(user=owner, name="default", key=FIXED_KEY_HEX, confirmed=True)
    TOTPDevice.objects.create(user=staff, name="default", key=FIXED_KEY_HEX, confirmed=True)
    static_dev = StaticDevice.objects.create(user=staff, name="backup", confirmed=True)
    StaticToken.objects.create(device=static_dev, token="11112222")
    monkeypatch.setattr(time, "time", lambda: float(FIXED_TIME))

    staff_client = Client()
    assert staff_client.login(username="staff_otp", password="Password123!")
    staff_client.post(reverse("otp_verify"), {"token": _code_for()})
    forbidden_resp = staff_client.post(reverse("staff_reset_otp", args=[staff.pk]))
    assert forbidden_resp.status_code == 302
    assert TOTPDevice.objects.filter(user=staff, confirmed=True).exists()

    owner_client = Client()
    assert owner_client.login(username="owner_otp", password="Password123!")
    owner_client.post(reverse("otp_verify"), {"token": _code_for()})

    with caplog.at_level("INFO", logger="security"):
        reset_resp = owner_client.post(reverse("staff_reset_otp", args=[staff.pk]))
    assert reset_resp.status_code == 302
    assert not TOTPDevice.objects.filter(user=staff).exists()
    assert not StaticDevice.objects.filter(user=staff).exists()
    assert "OTP_DEVICE_RESET" in caplog.text

    # Staff must re-enrol on next sign-in
    next_staff = Client()
    assert next_staff.login(username="staff_otp", password="Password123!")
    assert reverse("otp_enrol") in next_staff.get(reverse("dashboard"))["Location"]

    # Owner cannot reset another superuser via staff_reset_otp
    owner_reset = owner_client.post(reverse("staff_reset_otp", args=[other_owner.pk]))
    assert owner_reset.status_code == 404


def test_admin_site_requires_verified_otp_device(monkeypatch: pytest.MonkeyPatch) -> None:
    _, owner, _ = _setup_users()
    TOTPDevice.objects.create(user=owner, name="default", key=FIXED_KEY_HEX, confirmed=True)
    monkeypatch.setattr(time, "time", lambda: float(FIXED_TIME))

    client = Client()
    assert client.login(username="owner_otp", password="Password123!")
    unverified_admin = client.get("/sekretariat-evykost/")
    assert unverified_admin.status_code == 302
    assert "/sekretariat-evykost/login/" in unverified_admin["Location"]

    client.post(reverse("otp_verify"), {"token": _code_for()})
    assert client.get("/sekretariat-evykost/").status_code == 200


def test_axes_lockout_counts_failed_passwords_and_failed_otp_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, staff = _setup_users()
    TOTPDevice.objects.create(user=staff, name="default", key=FIXED_KEY_HEX, confirmed=True)
    monkeypatch.setattr(time, "time", lambda: float(FIXED_TIME))

    # 1. Five failed password attempts lock out login
    pw_client = Client()
    for _ in range(5):
        pw_client.post(reverse("login"), {"username": "staff_otp", "password": "wrong"})
    locked_pw = pw_client.post(
        reverse("login"), {"username": "staff_otp", "password": "Password123!"}
    )
    assert locked_pw.status_code == 429

    # 2. Five failed OTP attempts on a fresh user lock out otp_verify
    staff2 = User.objects.create_user(
        username="staff_otp2",
        email="s2@example.com",
        password="Password123!",
        is_staff=True,
    )
    TOTPDevice.objects.create(user=staff2, name="default", key=FIXED_KEY_HEX, confirmed=True)
    otp_client = Client()
    assert otp_client.login(username="staff_otp2", password="Password123!")
    for _ in range(4):
        r = otp_client.post(reverse("otp_verify"), {"token": "000000"})
        assert r.status_code == 200
    fifth = otp_client.post(reverse("otp_verify"), {"token": "000000"})
    assert fifth.status_code == 429
    even_valid = otp_client.post(reverse("otp_verify"), {"token": _code_for()})
    assert even_valid.status_code == 429


def test_otp_templates_use_plat_nomor_without_external_hosts() -> None:
    _, _, staff = _setup_users()
    client = Client()
    assert client.login(username="staff_otp", password="Password123!")

    enrol_html = client.get(reverse("otp_enrol")).content.decode("utf-8")
    assert 'autocomplete="one-time-code"' in enrol_html
    assert 'inputmode="numeric"' in enrol_html
    assert "cdn.jsdelivr.net" not in enrol_html
    assert "bootstrap" not in enrol_html

    TOTPDevice.objects.filter(user=staff).update(confirmed=True)
    verify_html = client.get(reverse("otp_verify")).content.decode("utf-8")
    assert 'autocomplete="one-time-code"' in verify_html
    assert 'inputmode="numeric"' in verify_html
    assert "cdn.jsdelivr.net" not in verify_html
    assert "bootstrap" not in verify_html
