"""Tests for Tailwind CSS pipeline, Plat Nomor shell, and role navigation (R-004, R-009, EKM-17)."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from core.models import KostLocation, Room
from core.navigation import nav_items_for
from finance.models import Invoice, OperationCost
from tenants.models import MaintenanceTicket, Tenant, TenantContract
from users.models import AdminProfile, User


@pytest.mark.django_db
class TestNavigation:
    """Role-based navigation items and active matching."""

    def setup_method(self) -> None:
        self.location = KostLocation.objects.create(
            name="Kost Ancol", address="Jl A", electricity_rate_per_kwh=Decimal("1500")
        )
        self.owner = User.objects.create_superuser(username="owner_nav", email="", password="x")
        self.staff = User.objects.create_user(username="staff_nav", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.location)

    def test_staff_gets_five_items_and_owner_gets_eight_excluding_styleguide(self) -> None:
        staff_items = nav_items_for(self.staff, "dashboard")
        assert [item.label for item in staff_items] == [
            "Beranda",
            "Tagihan",
            "Penghuni & Kamar",
            "Pengeluaran",
            "Kerusakan",
        ]
        assert staff_items[0].current is True
        assert all(item.url_name != "styleguide" for item in staff_items)

        owner_items = nav_items_for(self.owner, "staff_list")
        assert [item.label for item in owner_items] == [
            "Beranda",
            "Tagihan",
            "Penghuni & Kamar",
            "Pengeluaran",
            "Kerusakan",
            "Laporan Keuangan",
            "Lokasi",
            "Staff",
        ]
        assert owner_items[-1].current is True
        assert all(item.url_name != "styleguide" for item in owner_items)

    def test_active_item_matches_sub_routes(self) -> None:
        items_inv = nav_items_for(self.staff, "invoice_detail")
        assert next(i for i in items_inv if i.label == "Tagihan").current is True

        items_room = nav_items_for(self.staff, "room_list")
        assert next(i for i in items_room if i.label == "Penghuni & Kamar").current is True


@pytest.mark.django_db
class TestStyleguideAndShell:
    """Styleguide authorization, zero external CDN requests on Plat Nomor pages, and CSS output."""

    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def setup_method(self) -> None:
        self.location = KostLocation.objects.create(
            name="Kost Ancol", address="Jl A", electricity_rate_per_kwh=Decimal("1500")
        )
        self.owner = User.objects.create_superuser(username="owner_sg", email="", password="x")
        self.staff = User.objects.create_user(username="staff_sg", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff, assigned_location=self.location)

    def test_styleguide_owner_only_shows_all_glazes_and_loads_no_external_hosts(self) -> None:
        url = reverse("styleguide")
        assert Client().get(url).status_code == 302

        staff_client = Client()
        staff_client.force_login(self.staff)
        assert staff_client.get(url).status_code == 404

        owner_client = Client()
        owner_client.force_login(self.owner)
        resp = owner_client.get(url)
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        for glaze in ("g-paid", "g-wait", "g-late", "g-meter", "g-unpaid", "g-empty"):
            assert glaze in body
        assert 'aria-current="page"' not in body  # styleguide is not in nav
        for forbidden_host in (
            "cdn.jsdelivr.net",
            "cdnjs.cloudflare.com",
            "fonts.googleapis.com",
            "fonts.gstatic.com",
        ):
            assert forbidden_host not in body

    def test_shell_navigation_renders_role_count_and_aria_current(self) -> None:
        staff_client = Client()
        staff_client.force_login(self.staff)
        staff_body = staff_client.get(reverse("dashboard")).content.decode("utf-8")
        assert '<nav aria-label="Utama"' in staff_body
        assert 'aria-current="page"' in staff_body
        assert "Laporan Keuangan" not in staff_body
        assert "Kelola Staff" not in staff_body

        owner_client = Client()
        owner_client.force_login(self.owner)
        owner_body = owner_client.get(reverse("dashboard")).content.decode("utf-8")
        assert "Laporan Keuangan" in owner_body
        assert "Lokasi" in owner_body
        assert "Staff" in owner_body

    def test_csp_drops_google_fonts_and_app_css_is_built(self) -> None:
        directives: dict[str, list[str]] = django_settings.CONTENT_SECURITY_POLICY["DIRECTIVES"]
        all_sources = " ".join(src for values in directives.values() for src in values)
        assert "fonts.googleapis.com" not in all_sources
        assert "fonts.gstatic.com" not in all_sources

        app_css = Path(django_settings.BASE_DIR) / "static" / "css" / "app.css"
        assert app_css.is_file()
        css_text = app_css.read_text(encoding="utf-8")
        assert "--color-enamel" in css_text
        assert ".plate" in css_text

    def test_tagihan_and_penghuni_kamar_pages_use_plat_nomor_without_bootstrap(self) -> None:
        room = Room.objects.create(
            kost_location=self.location, room_number="A-01", price_monthly=Decimal("1500000")
        )
        tenant = Tenant.objects.create(
            full_name="Siti Aminah",
            phone_number="081234567890",
            emergency_contact_phone="081298765432",
        )
        contract = TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal("1500000"),
            is_active=True,
        )
        invoice = Invoice.objects.create(
            contract=contract,
            billing_period_start=date(2026, 11, 1),
            due_date=date(2026, 11, 11),
            base_rent_amount=Decimal("1500000"),
            status="BELUM_LUNAS",
        )

        staff_client = Client()
        staff_client.force_login(self.staff)

        for name, args in (
            ("invoice_list", []),
            ("invoice_detail", [invoice.pk]),
            ("room_list", []),
            ("room_add", []),
            ("tenant_list", []),
            ("tenant_edit", [tenant.pk]),
        ):
            resp = staff_client.get(reverse(name, args=args))
            assert resp.status_code == 200, name
            body = resp.content.decode("utf-8")
            for forbidden in (
                "cdn.jsdelivr.net",
                "cdnjs.cloudflare.com",
                "card-paper",
                "btn-ink",
                "form-control-clean",
            ):
                assert forbidden not in body, f"{forbidden} found on {name}"
            if name in ("invoice_list", "room_list", "tenant_list"):
                assert 'class="plate ' in body, f"missing plate on {name}"

        bad_room = staff_client.post(
            reverse("room_add"),
            {"kost_location": self.location.pk, "room_number": "", "price_monthly": ""},
        )
        assert bad_room.status_code == 200
        assert 'aria-invalid="true"' in bad_room.content.decode("utf-8")

        bad_tenant = staff_client.post(
            reverse("tenant_edit", args=[tenant.pk]),
            {"full_name": "", "phone_number": "", "emergency_contact_phone": ""},
        )
        assert bad_tenant.status_code == 200
        assert 'aria-invalid="true"' in bad_tenant.content.decode("utf-8")

    def test_remaining_pages_use_plat_nomor_without_bootstrap_and_csp_is_self_only(self) -> None:
        room = Room.objects.create(
            kost_location=self.location, room_number="B-02", price_monthly=Decimal("1500000")
        )
        tenant = Tenant.objects.create(
            full_name="Budi Santoso",
            phone_number="081234567891",
            emergency_contact_phone="081298765433",
        )
        contract = TenantContract.objects.create(
            tenant=tenant,
            room=room,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal("1500000"),
            is_active=True,
        )
        invoice = Invoice.objects.create(
            contract=contract,
            billing_period_start=date(2026, 11, 1),
            due_date=date(2026, 11, 11),
            base_rent_amount=Decimal("1500000"),
            status="LUNAS",
        )
        proof = SimpleUploadedFile("nota.png", b"png", content_type="image/png")
        OperationCost.objects.create(
            kost_location=self.location,
            admin=self.staff,
            category="LISTRIK",
            amount=Decimal("250000"),
            incurred_date=date(2026, 11, 2),
            description="Token listrik utama",
            proof_file=proof,
        )
        ticket = MaintenanceTicket.objects.create(
            contract=contract,
            title="Keran bocor",
            description="Keran kamar mandi menetes.",
            priority="HIGH",
        )

        anon_client = Client()
        staff_client = Client()
        staff_client.force_login(self.staff)
        owner_client = Client()
        owner_client.force_login(self.owner)

        checks: list[tuple[Client, str, list[Any]]] = [
            (anon_client, "home", []),
            (anon_client, "login", []),
            (staff_client, "password_change", []),
            (staff_client, "password_change_done", []),
            (staff_client, "operation_list", []),
            (staff_client, "operation_add", []),
            (staff_client, "ticket_list", []),
            (staff_client, "ticket_update", [ticket.pk]),
            (staff_client, "print_receipt", [invoice.pk]),
            (owner_client, "finance_report", []),
            (owner_client, "location_list", []),
            (owner_client, "staff_list", []),
            (owner_client, "staff_add", []),
            (owner_client, "staff_edit", [self.staff.pk]),
        ]

        forbidden_tokens = (
            "cdn.jsdelivr.net",
            "cdnjs.cloudflare.com",
            "fonts.googleapis.com",
            "fonts.gstatic.com",
            "bootstrap",
            "font-awesome",
            "style.css",
            "card-paper",
            "btn-ink",
            "form-control-clean",
        )
        for client, name, args in checks:
            resp = client.get(reverse(name, args=args))
            assert resp.status_code == 200, name
            body = resp.content.decode("utf-8")
            for forbidden in forbidden_tokens:
                assert forbidden not in body, f"{forbidden} found on {name}"
            if name == "finance_report":
                assert "vendor/chart.umd.min.js" in body

        static_dir = Path(django_settings.BASE_DIR) / "static"
        assert (static_dir / "vendor" / "chart.umd.min.js").is_file()
        assert not (static_dir / "css" / "style.css").exists()

        directives: dict[str, list[str]] = django_settings.CONTENT_SECURITY_POLICY["DIRECTIVES"]
        assert directives.get("object-src") == ["'none'"]
        all_sources = " ".join(src for values in directives.values() for src in values)
        for forbidden_src in (
            "cdn.jsdelivr.net",
            "cdnjs.cloudflare.com",
            "fonts.googleapis.com",
            "fonts.gstatic.com",
            "https://",
            "http://",
        ):
            assert forbidden_src not in all_sources, f"{forbidden_src} found in CSP"
