"""Tests for UU 27/2022 data retention, Owner early delete, breach runbook, and stdout JSON logging (R-006, R-032, EKM-35)."""

import json
import logging
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from config.logging import JsonLogFormatter
from core.models import KostLocation, Room
from finance.models import Invoice, Payment
from tenants.models import MaintenanceTicket, Tenant, TenantContract
from tenants.retention import apply_retention
from users.models import AdminProfile, User

pytestmark = pytest.mark.django_db


def _setup_fixture() -> tuple[KostLocation, Room, User, User]:
    loc = KostLocation.objects.create(
        name="Kost Ancol",
        address="Jl. Ancol",
        electricity_rate_per_kwh=Decimal("1500.00"),
    )
    room = Room.objects.create(
        kost_location=loc,
        room_number="A-01",
        price_monthly=Decimal("1500000"),
    )
    owner = User.objects.create_superuser(username="owner_ret", email="o@example.com", password="x")
    staff = User.objects.create_user(username="staff_ret", password="x", is_staff=True)
    AdminProfile.objects.create(user=staff, assigned_location=loc)
    return loc, room, owner, staff


def _png(name: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, b"pngbytes", content_type="image/png")


def test_ktp_photo_removed_at_30_and_31_days_untouched_at_29_days_or_when_active(
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    loc, room1, _, _ = _setup_fixture()
    room2 = Room.objects.create(
        kost_location=loc, room_number="A-02", price_monthly=Decimal("1500000")
    )
    room3 = Room.objects.create(
        kost_location=loc, room_number="A-03", price_monthly=Decimal("1500000")
    )
    today = date(2026, 6, 15)

    t_29 = Tenant.objects.create(
        full_name="Day 29",
        phone_number="081111111111",
        emergency_contact_phone="081111111112",
        ktp_photo=_png("ktp29.png"),
    )
    TenantContract.objects.create(
        tenant=t_29,
        room=room1,
        start_date=today - timedelta(days=90),
        end_date=today - timedelta(days=29),
        monthly_rent_amount=Decimal("1500000"),
        is_active=False,
    )

    t_31 = Tenant.objects.create(
        full_name="Day 31",
        phone_number="082222222221",
        emergency_contact_phone="082222222222",
        ktp_photo=_png("ktp31.png"),
    )
    TenantContract.objects.create(
        tenant=t_31,
        room=room2,
        start_date=today - timedelta(days=90),
        end_date=today - timedelta(days=31),
        monthly_rent_amount=Decimal("1500000"),
        is_active=False,
    )

    t_active = Tenant.objects.create(
        full_name="Still Active",
        phone_number="083333333331",
        emergency_contact_phone="083333333332",
        ktp_photo=_png("ktp_act.png"),
    )
    TenantContract.objects.create(
        tenant=t_active,
        room=room3,
        start_date=today - timedelta(days=90),
        end_date=today - timedelta(days=40),
        monthly_rent_amount=Decimal("1500000"),
        is_active=False,
    )
    TenantContract.objects.create(
        tenant=t_active,
        room=room3,
        start_date=today - timedelta(days=10),
        monthly_rent_amount=Decimal("1500000"),
        is_active=True,
    )

    path_29 = t_29.ktp_photo.name
    path_31 = t_31.ktp_photo.name
    path_active = t_active.ktp_photo.name
    storage = t_29.ktp_photo.storage

    with django_capture_on_commit_callbacks(execute=True):
        result = apply_retention(today=today)

    assert result.ktp_photos_removed == 1
    assert result.tenants_deleted == 0

    t_29.refresh_from_db()
    t_31.refresh_from_db()
    t_active.refresh_from_db()

    assert bool(t_29.ktp_photo) and storage.exists(path_29)
    assert not bool(t_31.ktp_photo) and not storage.exists(path_31)
    assert bool(t_active.ktp_photo) and storage.exists(path_active)


def test_full_tenant_purge_after_five_years_plus_one_day(
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    loc, room1, _, _ = _setup_fixture()
    room2 = Room.objects.create(
        kost_location=loc, room_number="A-02", price_monthly=Decimal("1500000")
    )
    today = date(2026, 6, 15)

    t_exact = Tenant.objects.create(
        full_name="Five Years Exact",
        phone_number="084444444441",
        emergency_contact_phone="084444444442",
    )
    TenantContract.objects.create(
        tenant=t_exact,
        room=room1,
        start_date=date(2020, 1, 1),
        end_date=date(2021, 6, 15),
        monthly_rent_amount=Decimal("1500000"),
        is_active=False,
    )

    t_old = Tenant.objects.create(
        full_name="Five Years Plus One",
        phone_number="085555555551",
        emergency_contact_phone="085555555552",
        ktp_photo=_png("old_ktp.png"),
    )
    c_old = TenantContract.objects.create(
        tenant=t_old,
        room=room2,
        start_date=date(2020, 1, 1),
        end_date=date(2021, 6, 14),
        monthly_rent_amount=Decimal("1500000"),
        is_active=False,
    )
    inv_old = Invoice.objects.create(
        contract=c_old,
        billing_period_start=date(2021, 6, 1),
        due_date=date(2021, 6, 11),
        base_rent_amount=Decimal("1500000"),
        status="LUNAS",
    )
    pay_old = Payment.objects.create(
        invoice=inv_old, payment_proof_file=_png("old_proof.png"), status="APPROVED"
    )
    ticket_old = MaintenanceTicket.objects.create(
        contract=c_old,
        title="Lampu mati",
        description="Lampu kamar mati",
        photo=_png("old_ticket.png"),
    )

    storage = t_old.ktp_photo.storage
    ktp_path = t_old.ktp_photo.name
    proof_path = pay_old.payment_proof_file.name
    ticket_path = ticket_old.photo.name

    with django_capture_on_commit_callbacks(execute=True):
        result = apply_retention(today=today)

    assert result.tenants_deleted == 1
    assert result.contracts_deleted == 1
    assert result.invoices_deleted == 1
    assert result.payments_deleted == 1
    assert result.tickets_deleted == 1
    assert result.files_deleted == 3

    assert Tenant.objects.filter(pk=t_exact.pk).exists()
    assert not Tenant.objects.filter(pk=t_old.pk).exists()
    assert not TenantContract.objects.filter(pk=c_old.pk).exists()
    assert not Invoice.objects.filter(pk=inv_old.pk).exists()
    assert not Payment.objects.filter(pk=pay_old.pk).exists()
    assert not MaintenanceTicket.objects.filter(pk=ticket_old.pk).exists()
    assert not storage.exists(ktp_path)
    assert not storage.exists(proof_path)
    assert not storage.exists(ticket_path)


def test_apply_retention_command_prints_counts_only_never_names(
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    _, room, _, _ = _setup_fixture()
    t = Tenant.objects.create(
        full_name="Rahasia Nama Penghuni",
        phone_number="089999888777",
        emergency_contact_phone="089999888778",
        ktp_photo=_png("secret_ktp.png"),
    )
    TenantContract.objects.create(
        tenant=t,
        room=room,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 5, 1),
        monthly_rent_amount=Decimal("1500000"),
        is_active=False,
    )

    buf = StringIO()
    with django_capture_on_commit_callbacks(execute=True):
        call_command("apply_retention", "--today", "2026-06-15", stdout=buf)

    out = buf.getvalue()
    assert "ktp_photos_removed=1" in out
    assert "tenants_deleted=0" in out
    assert "Rahasia Nama Penghuni" not in out
    assert "089999888777" not in out


def test_staff_correction_and_owner_early_delete_logged_and_purge_files(
    django_capture_on_commit_callbacks: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, room, owner, staff = _setup_fixture()
    t = Tenant.objects.create(
        full_name="Dewi Lestari",
        phone_number="081234000111",
        emergency_contact_phone="081234000222",
        ktp_photo=_png("dewi_ktp.png"),
    )
    c = TenantContract.objects.create(
        tenant=t,
        room=room,
        start_date=date(2026, 1, 1),
        monthly_rent_amount=Decimal("1500000"),
        is_active=True,
    )
    inv = Invoice.objects.create(
        contract=c,
        billing_period_start=date(2026, 2, 1),
        due_date=date(2026, 2, 11),
        base_rent_amount=Decimal("1500000"),
        status="LUNAS",
    )
    pay = Payment.objects.create(
        invoice=inv, payment_proof_file=_png("dewi_proof.png"), status="APPROVED"
    )
    ticket = MaintenanceTicket.objects.create(
        contract=c,
        title="AC dingin berkurang",
        description="Perlu cuci AC",
        photo=_png("dewi_ticket.png"),
    )

    staff_client = Client()
    staff_client.force_login(staff)

    with caplog.at_level("INFO", logger="security"):
        edit_resp = staff_client.post(
            reverse("tenant_edit", args=[t.pk]),
            {
                "full_name": "Dewi Lestari Baru",
                "phone_number": "081234000111",
                "emergency_contact_phone": "081234000222",
            },
        )
    assert edit_resp.status_code == 302
    assert "TENANT_UPDATED" in caplog.text

    # Check out first
    c.is_active = False
    c.end_date = date(2026, 5, 1)
    c.save()

    # Staff cannot delete even after checkout, and does not see delete form
    del_url = reverse("tenant_delete", args=[t.pk])
    staff_list_html = staff_client.get(reverse("tenant_list")).content.decode("utf-8")
    assert del_url not in staff_list_html
    staff_del = staff_client.post(del_url)
    assert staff_del.status_code == 302
    assert Tenant.objects.filter(pk=t.pk).exists()

    owner_client = Client()
    owner_client.force_login(owner)
    owner_list_html = owner_client.get(reverse("tenant_list")).content.decode("utf-8")
    assert del_url in owner_list_html
    assert "foto KTP" in owner_list_html
    assert "bukti pembayaran" in owner_list_html

    storage = t.ktp_photo.storage
    ktp_path = t.ktp_photo.name
    proof_path = pay.payment_proof_file.name
    ticket_path = ticket.photo.name

    caplog.clear()
    with django_capture_on_commit_callbacks(execute=True):
        with caplog.at_level("INFO", logger="security"):
            owner_del = owner_client.post(reverse("tenant_delete", args=[t.pk]))

    assert owner_del.status_code == 302
    assert not Tenant.objects.filter(pk=t.pk).exists()
    assert not storage.exists(ktp_path)
    assert not storage.exists(proof_path)
    assert not storage.exists(ticket_path)
    assert "TENANT_DELETED" in caplog.text


def test_logging_uses_single_line_json_to_stdout_without_file_handlers() -> None:
    assert not hasattr(django_settings, "LOG_DIR")
    logging_cfg: dict[str, Any] = django_settings.LOGGING
    handlers: dict[str, dict[str, Any]] = logging_cfg["handlers"]
    for cfg in handlers.values():
        assert "FileHandler" not in str(cfg.get("class", ""))
    assert handlers["stdout"]["stream"] == "ext://sys.stdout"

    record = logging.LogRecord(
        name="security",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="AUDIT | action=%s",
        args=("TENANT_DELETED",),
        exc_info=None,
    )
    formatted = JsonLogFormatter().format(record)
    assert "\n" not in formatted
    parsed = json.loads(formatted)
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "security"
    assert parsed["message"] == "AUDIT | action=TENANT_DELETED"
    assert "ts" in parsed


def test_breach_procedure_doc_exists_with_required_sections() -> None:
    doc = Path(django_settings.BASE_DIR) / "docs" / "operations" / "BREACH.md"
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    assert "Owner" in text
    assert "3 x 24" in text
    assert "Lembaga" in text or "Otoritas" in text
    assert "Penghuni" in text
