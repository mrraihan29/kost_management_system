"""Pytest fixtures for EKM test suite."""

import threading
from typing import Any

import pytest
from django.contrib.auth.base_user import AbstractBaseUser
from django.test import Client
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no type stubs

from users.models import User

_TOTP_LOCK = threading.Lock()


def _attach_verified_totp(client: Client, user: User) -> None:
    if not (user.is_staff or user.is_superuser):
        return
    with _TOTP_LOCK:
        device = TOTPDevice.objects.filter(user=user, name="test-default").first()
        if device is None:
            device = TOTPDevice.objects.create(user=user, name="test-default", confirmed=True)
        elif not device.confirmed:
            device.confirmed = True
            device.save(update_fields=["confirmed"])
    session = client.session
    session[DEVICE_ID_SESSION_KEY] = device.persistent_id
    session.save()


@pytest.fixture(autouse=True)
def _auto_verify_otp_for_legacy_tests(  # pyright: ignore[reportUnusedFunction]  # pytest autouse fixture invoked by runner
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep existing Staff/Owner tests green without disabling OTPMiddleware."""
    if request.node.get_closest_marker("no_auto_otp") is not None:
        return

    orig_login = Client.login
    orig_force_login = Client.force_login

    def wrapped_login(self: Client, **credentials: Any) -> bool:
        ok = orig_login(self, **credentials)
        if ok:
            uid = self.session.get("_auth_user_id")
            if uid is not None:
                user = User.objects.filter(pk=uid).first()
                if user is not None:
                    _attach_verified_totp(self, user)
        return ok

    def wrapped_force_login(
        self: Client, user: AbstractBaseUser, backend: str | None = None
    ) -> None:
        orig_force_login(self, user, backend=backend)
        if isinstance(user, User):
            _attach_verified_totp(self, user)

    monkeypatch.setattr(Client, "login", wrapped_login)
    monkeypatch.setattr(Client, "force_login", wrapped_force_login)
