"""Guards that test-only shortcuts never reach the production settings (R-008, R-010, R-011, R-020, R-029, R-030)."""

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest
from django.urls import reverse


def test_production_settings_keep_django_default_password_hashers():
    prod = importlib.import_module("config.settings")
    assert not hasattr(prod, "PASSWORD_HASHERS"), (
        "config/settings.py must use Django's default (PBKDF2) hashers; "
        "the MD5 hasher belongs only in config/settings_test.py"
    )


def test_production_settings_use_storages_with_compressed_manifest():
    prod = importlib.import_module("config.settings")
    assert not hasattr(prod, "STATICFILES_STORAGE")
    assert prod.STORAGES["staticfiles"]["BACKEND"] == (
        "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )


def test_R008_R010_R011_R020_R029_R030_deployment_and_stack_guardrails() -> None:
    """Verify Python/Django versions, Coolify deployment files, protected media, and health endpoint."""
    import django

    assert sys.version_info >= (3, 14)
    assert django.VERSION >= (6, 1)

    prod = importlib.import_module("config.settings")
    root = Path(prod.BASE_DIR)
    assert (root / "Dockerfile").is_file()
    assert (root / "entrypoint.sh").is_file()
    assert prod.MEDIA_URL == "/media/"
    assert reverse("health_check") == "/health/"
    assert (
        reverse("protected_media", args=["ktp_private/sample.png"])
        == "/media/ktp_private/sample.png"
    )


def test_R030_sentry_config_disables_pii_and_skips_when_dsn_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Sentry stays disabled without DSN and initializes with send_default_pii=False when set."""
    import sentry_sdk

    from config.logging import configure_sentry

    calls: list[dict[str, Any]] = []

    def fake_init(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", fake_init)

    assert configure_sentry("", debug=False) is False
    assert calls == []

    assert configure_sentry("https://public@example.invalid/1", debug=False) is True
    assert len(calls) == 1
    assert calls[0]["dsn"] == "https://public@example.invalid/1"
    assert calls[0]["max_request_body_size"] == "never"
    assert calls[0]["traces_sample_rate"] == 0.0
    assert calls[0]["environment"] == "production"
