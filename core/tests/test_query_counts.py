"""Query-count regression tests and seed_data safety checks (R-005 / EKM-37)."""

from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from core.models import KostLocation, Room
from finance.models import Invoice
from tenants.models import TenantContract
from users.models import AdminProfile, User


def _login_staff_and_owner(location: KostLocation) -> tuple[Client, Client]:
    staff = User.objects.create_user(username="qtest_staff", password="Password123!", is_staff=True)
    AdminProfile.objects.create(user=staff, assigned_location=location)
    owner = User.objects.create_superuser(
        username="qtest_owner", email="qowner@example.com", password="Password123!"
    )

    staff_client = Client()
    staff_client.force_login(staff)
    owner_client = Client()
    owner_client.force_login(owner)
    return staff_client, owner_client


def _measure_queries(staff_client: Client, owner_client: Client, loc_pk: int) -> dict[str, int]:
    targets: list[tuple[str, Client, str]] = [
        ("staff_dashboard", staff_client, "/staff/dashboard/"),
        ("staff_invoices", staff_client, "/invoice/"),
        ("staff_rooms", staff_client, "/staff/rooms/"),
        ("owner_home", owner_client, "/staff/dashboard/"),
        ("owner_location_dashboard", owner_client, f"/staff/dashboard/?location={loc_pk}"),
        ("owner_invoices", owner_client, "/invoice/"),
        ("owner_rooms", owner_client, "/staff/rooms/"),
    ]
    counts: dict[str, int] = {}
    for key, client, url in targets:
        # Warm session/OTP lookup once before measuring
        warm = client.get(url)
        assert warm.status_code == 200
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url)
            assert resp.status_code == 200
        counts[key] = len(ctx)
    return counts


@pytest.mark.django_db
def test_R005_page_query_counts_constant_and_within_budget() -> None:
    """R-005: Staff home, invoice list, and room list execute O(1) queries with zero N+1."""
    call_command("seed_data", locations=3, rooms=3, months=2, seed=11, force_staging=True)
    first_loc = KostLocation.objects.order_by("pk").first()
    assert first_loc is not None
    staff_client, owner_client = _login_staff_and_owner(first_loc)
    small_counts = _measure_queries(staff_client, owner_client, first_loc.pk)

    # Expand to 15 rooms/location x 6 months (45 rooms, 180+ invoices); query counts must not grow
    call_command("seed_data", locations=3, rooms=15, months=6, seed=22, force_staging=True)
    large_counts = _measure_queries(staff_client, owner_client, first_loc.pk)

    assert large_counts == small_counts
    pinned_max = {
        "staff_dashboard": 14,
        "staff_invoices": 11,
        "staff_rooms": 12,
        "owner_home": 11,
        "owner_location_dashboard": 13,
        "owner_invoices": 10,
        "owner_rooms": 10,
    }
    for key, limit in pinned_max.items():
        assert large_counts[key] <= limit, f"{key} ran {large_counts[key]} queries (> {limit})"


@pytest.mark.django_db
def test_R005_seed_data_cli_and_production_guard(settings: Any) -> None:
    """R-005: seed_data creates requested scale and refuses DEBUG=False without --force-staging."""
    settings.DEBUG = False
    with pytest.raises(CommandError, match="force-staging"):
        call_command("seed_data", locations=3, rooms=4, months=3)

    call_command("seed_data", locations=3, rooms=4, months=3, seed=7, force_staging=True)
    assert KostLocation.objects.count() == 3
    assert Room.objects.count() == 12
    assert TenantContract.objects.count() == 9
    assert Invoice.objects.count() == 27
