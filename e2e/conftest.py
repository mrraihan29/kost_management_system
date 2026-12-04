"""Playwright + axe fixtures and helpers for EKM browser E2E suite (EKM-36)."""

import os

os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"

import time  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any, cast  # noqa: E402

import pytest  # noqa: E402
from axe_playwright_python.sync_playwright import Axe  # type: ignore[import-untyped]  # axe-playwright-python ships no stubs  # noqa: E402
from django_otp.oath import TOTP  # pyright: ignore[reportMissingTypeStubs]  # django-otp ships no stubs  # noqa: E402
from PIL import Image  # noqa: E402
from playwright.sync_api import Page  # noqa: E402

AXE_OPTIONS: dict[str, Any] = {
    "runOnly": {
        "type": "tag",
        "values": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"],
    }
}


@pytest.fixture(
    params=[
        pytest.param({"width": 375, "height": 812}, id="mobile-375"),
        pytest.param({"width": 1440, "height": 900}, id="desktop-1440"),
    ]
)
def viewport_size(request: pytest.FixtureRequest) -> dict[str, int]:
    return cast(dict[str, int], request.param)


@pytest.fixture
def browser_context_args(
    browser_context_args: dict[str, Any],
    viewport_size: dict[str, int],
) -> dict[str, Any]:
    return {**browser_context_args, "viewport": viewport_size}


def assert_axe_clean(page: Page) -> None:
    """Assert zero critical/serious WCAG 2.2 AA axe violations and zero horizontal overflow."""
    results = Axe().run(page, options=AXE_OPTIONS)
    violations = cast(list[dict[str, Any]], results.response.get("violations", []))
    bad = [v for v in violations if v.get("impact") in ("critical", "serious")]
    assert bad == [], f"axe violations on {page.url}: {bad}"

    overflow = cast(
        dict[str, int],
        page.evaluate(
            "() => ({ vw: window.innerWidth, sw: document.documentElement.scrollWidth })"
        ),
    )
    assert overflow["sw"] <= overflow["vw"], (
        f"horizontal overflow on {page.url}: sw={overflow['sw']} > vw={overflow['vw']}"
    )


def totp_code_now(key_hex: str) -> str:
    """Compute the current 6-digit TOTP code for a hex key."""
    totp = TOTP(bytes.fromhex(key_hex), step=30, digits=6)
    totp.time = int(time.time())
    return f"{totp.token():06d}"


def sign_in_with_totp(
    page: Page,
    base_url: str,
    username: str,
    password: str,
    key_hex: str,
) -> None:
    """Sign in via /accounts/login/ + /accounts/otp/verify/ in the browser."""
    page.goto(f"{base_url}/accounts/login/")
    assert_axe_clean(page)
    page.fill("#id_username", username)
    page.fill("#id_password", password)
    page.get_by_role("button", name="Masuk", exact=True).click()
    page.wait_for_url("**/accounts/otp/verify/**")
    assert_axe_clean(page)
    page.fill("#id_token", totp_code_now(key_hex))
    page.get_by_role("button", name="Verifikasi", exact=True).click()
    page.wait_for_url("**/staff/**")


def make_png(tmp_path: Path, name: str = "proof.png") -> Path:
    """Create a valid minimal PNG file for upload fields."""
    target = tmp_path / name
    img = Image.new("RGB", (20, 20), color=(23, 64, 156))
    img.save(target, format="PNG")
    return target
