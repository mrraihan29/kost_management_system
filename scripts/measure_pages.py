"""Measure p50/p95 latency and SQL query counts for main pages (R-005 / EKM-37)."""

import argparse
import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import Client  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from django_otp import DEVICE_ID_SESSION_KEY  # noqa: E402  # pyright: ignore[reportMissingTypeStubs]
from django_otp.plugins.otp_totp.models import TOTPDevice  # noqa: E402  # pyright: ignore[reportMissingTypeStubs]

from core.models import KostLocation  # noqa: E402
from users.models import AdminProfile, User  # noqa: E402


def _percentile(sorted_ms: list[float], pct: float) -> float:
    idx = min(len(sorted_ms) - 1, max(0, int(round((pct / 100.0) * (len(sorted_ms) - 1)))))
    return sorted_ms[idx]


def _otp_client(user: User) -> Client:
    device, _ = TOTPDevice.objects.get_or_create(
        user=user, name="bench-totp", defaults={"confirmed": True}
    )
    if not device.confirmed:
        device.confirmed = True
        device.save(update_fields=["confirmed"])

    client = Client()
    client.force_login(user)
    session = client.session
    session[DEVICE_ID_SESSION_KEY] = device.persistent_id
    session.save()
    return client


def _ensure_bench_users(first_location: KostLocation) -> tuple[User, User]:
    owner, _ = User.objects.get_or_create(
        username="bench_owner",
        defaults={"is_superuser": True, "is_staff": True, "email": "bench_owner@example.com"},
    )
    if not owner.is_superuser or not owner.is_staff:
        owner.is_superuser = True
        owner.is_staff = True
        owner.save(update_fields=["is_superuser", "is_staff"])

    staff, _ = User.objects.get_or_create(
        username="bench_staff",
        defaults={"is_superuser": False, "is_staff": True, "email": "bench_staff@example.com"},
    )
    if not staff.is_staff or staff.is_superuser:
        staff.is_staff = True
        staff.is_superuser = False
        staff.save(update_fields=["is_staff", "is_superuser"])
    AdminProfile.objects.update_or_create(
        user=staff, defaults={"assigned_location": first_location}
    )
    return staff, owner


def _measure(client: Client, url: str, runs: int) -> tuple[int, float, float]:
    headers = {"HTTP_HOST": "localhost", "HTTP_X_FORWARDED_PROTO": "https"}
    warm = client.get(url, secure=True, **headers)  # type: ignore[arg-type]  # Django Client.get **extra typing
    if warm.status_code != 200:
        raise RuntimeError(f"GET {url} returned {warm.status_code} during warm-up")

    with CaptureQueriesContext(connection) as qctx:
        resp = client.get(url, secure=True, **headers)  # type: ignore[arg-type]  # Django Client.get **extra typing
        if resp.status_code != 200:
            raise RuntimeError(f"GET {url} returned {resp.status_code}")
    query_count = len(qctx)

    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        resp = client.get(url, secure=True, **headers)  # type: ignore[arg-type]  # Django Client.get **extra typing
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code != 200:
            raise RuntimeError(f"GET {url} returned {resp.status_code}")
        samples.append(elapsed_ms)

    samples.sort()
    return query_count, _percentile(samples, 50.0), _percentile(samples, 95.0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark EKM page latency (p50/p95).")
    parser.add_argument("--runs", type=int, default=50, help="Measured requests per page.")
    parser.add_argument("--budget-ms", type=float, default=1000.0, help="p95 budget in ms.")
    args = parser.parse_args()

    first_location = KostLocation.objects.order_by("pk").first()
    if first_location is None:
        raise RuntimeError("Database has no KostLocation rows; run seed_data first.")

    staff, owner = _ensure_bench_users(first_location)
    staff_client = _otp_client(staff)
    owner_client = _otp_client(owner)

    targets: list[tuple[str, Client, str]] = [
        ("Staff", staff_client, "/staff/dashboard/"),
        ("Staff", staff_client, "/invoice/"),
        ("Staff", staff_client, "/staff/rooms/"),
        ("Owner", owner_client, "/staff/dashboard/"),
        ("Owner", owner_client, f"/staff/dashboard/?location={first_location.pk}"),
        ("Owner", owner_client, "/invoice/"),
        ("Owner", owner_client, "/staff/rooms/"),
    ]

    db_engine = settings.DATABASES["default"]["ENGINE"]
    print(
        f"DEBUG={settings.DEBUG} ENGINE={db_engine} RUNS={args.runs} BUDGET_P95={args.budget_ms}ms"
    )
    print("| Role | Page | Queries | p50 (ms) | p95 (ms) | Status |")
    print("|---|---|---:|---:|---:|---|")

    failed = False
    for role, client, url in targets:
        qcount, p50, p95 = _measure(client, url, args.runs)
        ok = p95 < args.budget_ms
        if not ok:
            failed = True
        status = "PASS" if ok else "FAIL"
        print(f"| {role} | `{url}` | {qcount} | {p50:.2f} | {p95:.2f} | {status} |")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
