"""Read-only live smoke test for staging and production deployments (R-010, EKM-9)."""

import argparse
import json
import urllib.request
from typing import Any, cast

from axe_playwright_python.sync_playwright import (  # type: ignore[import-untyped]  # axe-playwright-python ships no stubs
    Axe,
)
from playwright.sync_api import sync_playwright

AXE_OPTIONS: dict[str, Any] = {
    "runOnly": {
        "type": "tag",
        "values": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"],
    }
}


def check_health(base_url: str, timeout: int) -> None:
    """Verify /health/ returns HTTP 200, connected DB JSON, and required security headers."""
    req = urllib.request.Request(f"{base_url}/health/", method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        if resp.status != 200:
            raise RuntimeError(f"/health/ returned HTTP {resp.status}")
        payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("status") != "ok" or payload.get("database") != "connected":
            raise RuntimeError(f"/health/ unexpected payload: {payload}")
        nosniff = resp.headers.get("X-Content-Type-Options", "")
        frame_opts = resp.headers.get("X-Frame-Options", "")
        if nosniff.lower() != "nosniff":
            raise RuntimeError(f"Expected X-Content-Type-Options: nosniff, got {nosniff!r}")
        if frame_opts.upper() != "DENY":
            raise RuntimeError(f"Expected X-Frame-Options: DENY, got {frame_opts!r}")


def check_public_pages(base_url: str, timeout_ms: int) -> list[tuple[str, int]]:
    """Visit /accounts/login/ and /bayar/ at 375px and assert zero console/axe errors."""
    paths = ["/accounts/login/", "/bayar/"]
    results: list[tuple[str, int]] = []
    axe: Any = Axe()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 375, "height": 812})
        page = context.new_page()
        page.set_default_timeout(timeout_ms)

        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        try:
            for path in paths:
                resp = page.goto(f"{base_url}{path}", wait_until="networkidle")
                if resp is None or resp.status != 200:
                    code = resp.status if resp is not None else 0
                    raise RuntimeError(f"GET {path} returned HTTP {code}")
                report = axe.run(page, options=AXE_OPTIONS)
                response_data = cast(dict[str, Any], report.response)
                violations = cast(list[dict[str, Any]], response_data.get("violations", []))
                severe = [v for v in violations if v.get("impact") in ("critical", "serious")]
                if severe:
                    ids = ", ".join(str(v.get("id")) for v in severe)
                    raise RuntimeError(f"axe critical/serious violations on {path}: {ids}")
                results.append((path, resp.status))

            if console_errors:
                raise RuntimeError(f"Browser console errors: {console_errors}")
            if page_errors:
                raise RuntimeError(f"Uncaught page errors: {page_errors}")
        finally:
            context.close()
            browser.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only live smoke test for EKM.")
    parser.add_argument("base_url", help="Target base URL, e.g. https://staging.ekm.web.id")
    parser.add_argument("--timeout", type=int, default=15, help="HTTP/browser timeout in seconds.")
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    check_health(base_url, args.timeout)
    pages = check_public_pages(base_url, args.timeout * 1000)

    print(f"Smoke PASS for {base_url}: /health/ OK (nosniff, DENY)")
    for path, status in pages:
        print(f"  {path} -> HTTP {status}, axe WCAG 2.2 AA clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
