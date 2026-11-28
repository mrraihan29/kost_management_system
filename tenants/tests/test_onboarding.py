"""Tests for unified tenant onboarding (EKM-25, R-016)."""

from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from core.models import KostLocation, Room
from finance.models import Invoice
from tenants.models import Tenant, TenantContract
from tenants.onboarding import TenantData, onboard
from users.models import AdminProfile, User


@pytest.mark.django_db
class TestOnboardSeam:
    """Unit tests on tenants.onboarding.onboard (R-016)."""

    def setup_method(self) -> None:
        self.loc_cycle = KostLocation.objects.create(
            name="Kost Ancol",
            address="Jl. Ancol",
            billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE.value,
            bills_electricity=True,
        )
        self.loc_sim = KostLocation.objects.create(
            name="Kost Kana",
            address="Jl. Kana",
            billing_mode=KostLocation.BillingMode.SIMULTANEOUS.value,
            bills_electricity=False,
        )
        self.room_cycle = Room.objects.create(
            kost_location=self.loc_cycle,
            room_number="A-01",
            price_monthly=Decimal("1500000.00"),
        )
        self.room_sim = Room.objects.create(
            kost_location=self.loc_sim,
            room_number="K-01",
            price_monthly=Decimal("1500000.00"),
        )
        self.staff_cycle = User.objects.create_user(username="staff_a", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff_cycle, assigned_location=self.loc_cycle)
        self.owner = User.objects.create_superuser(username="owner_onb", email="", password="x")

    def test_onboard_new_tenant_creates_tenant_contract_pin_and_first_invoice(self) -> None:
        data = TenantData(
            full_name="Siti Aminah",
            phone_number="081234567890",
            emergency_contact_phone="081298765432",
        )
        contract = onboard(
            data,
            room=self.room_cycle,
            move_in=date(2026, 4, 10),
            rent=Decimal("1500000.00"),
            by=self.staff_cycle,
        )

        assert Tenant.objects.filter(full_name="Siti Aminah").count() == 1
        assert contract.is_active is True
        assert contract.room == self.room_cycle
        assert contract.start_date == date(2026, 4, 10)
        assert contract.monthly_rent_amount == Decimal("1500000.00")
        assert len(contract.payment_pin) == 6
        assert contract.payment_pin.isdigit()

        inv = Invoice.objects.get(contract=contract)
        assert inv.billing_period_start == date(2026, 4, 10)
        assert inv.due_date == date(2026, 4, 20)
        assert inv.base_rent_amount == Decimal("1500000.00")
        assert inv.status == "BELUM_LUNAS"

    def test_onboard_simultaneous_creates_prorated_first_invoice(self) -> None:
        data = TenantData(
            full_name="Budi Santoso",
            phone_number="081200001111",
            emergency_contact_phone="081200002222",
        )
        contract = onboard(
            data,
            room=self.room_sim,
            move_in=date(2026, 4, 21),
            rent=Decimal("1500000.00"),
            by=self.owner,
        )

        inv = Invoice.objects.get(contract=contract)
        assert inv.billing_period_start == date(2026, 4, 21)
        assert inv.due_date == date(2026, 5, 1)
        assert inv.base_rent_amount == Decimal("500000.00")

    def test_onboard_rejects_occupied_room_and_rolls_back_tenant(self) -> None:
        first_tenant = Tenant.objects.create(
            full_name="Penghuni Lama",
            phone_number="0811111111",
            emergency_contact_phone="0822222222",
        )
        TenantContract.objects.create(
            tenant=first_tenant,
            room=self.room_cycle,
            start_date=date(2026, 3, 1),
            monthly_rent_amount=Decimal("1500000.00"),
        )

        with pytest.raises(ValidationError):
            onboard(
                TenantData(
                    full_name="Penghuni Baru",
                    phone_number="0813333333",
                    emergency_contact_phone="0814444444",
                ),
                room=self.room_cycle,
                move_in=date(2026, 4, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )

        assert not Tenant.objects.filter(full_name="Penghuni Baru").exists()
        assert TenantContract.objects.filter(room=self.room_cycle).count() == 1
        assert Invoice.objects.count() == 0

    def test_onboard_rejects_non_positive_rent_and_blank_name_without_creating_records(
        self,
    ) -> None:
        with pytest.raises(ValidationError):
            onboard(
                TenantData(
                    full_name="Calon Penghuni",
                    phone_number="0813333333",
                    emergency_contact_phone="0814444444",
                ),
                room=self.room_cycle,
                move_in=date(2026, 4, 1),
                rent=Decimal("0"),
                by=self.staff_cycle,
            )

        with pytest.raises(ValidationError):
            onboard(
                TenantData(
                    full_name="   ",
                    phone_number="0813333333",
                    emergency_contact_phone="0814444444",
                ),
                room=self.room_cycle,
                move_in=date(2026, 4, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )

        assert Tenant.objects.count() == 0
        assert TenantContract.objects.count() == 0
        assert Invoice.objects.count() == 0

    def test_onboard_rolls_back_all_writes_if_first_invoice_fails(self) -> None:
        with (
            patch("tenants.onboarding.billing.first_invoice", side_effect=RuntimeError("db fail")),
            pytest.raises(RuntimeError),
        ):
            onboard(
                TenantData(
                    full_name="Rollback User",
                    phone_number="0813333333",
                    emergency_contact_phone="0814444444",
                ),
                room=self.room_cycle,
                move_in=date(2026, 4, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )

        assert Tenant.objects.count() == 0
        assert TenantContract.objects.count() == 0
        assert Invoice.objects.count() == 0

    def test_onboard_rejects_staff_for_other_location(self) -> None:
        with pytest.raises(PermissionDenied):
            onboard(
                TenantData(
                    full_name="Cross Location",
                    phone_number="0813333333",
                    emergency_contact_phone="0814444444",
                ),
                room=self.room_sim,
                move_in=date(2026, 4, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )

        assert Tenant.objects.count() == 0
        assert TenantContract.objects.count() == 0
        assert Invoice.objects.count() == 0

    def test_returning_tenant_at_same_location_creates_new_contract_and_first_invoice(self) -> None:
        returning = Tenant.objects.create(
            full_name="Penghuni Kembali",
            phone_number="0815555555",
            emergency_contact_phone="0816666666",
        )
        old_contract = TenantContract.objects.create(
            tenant=returning,
            room=self.room_cycle,
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            monthly_rent_amount=Decimal("1400000.00"),
            is_active=False,
        )
        new_room = Room.objects.create(
            kost_location=self.loc_cycle,
            room_number="A-02",
            price_monthly=Decimal("1600000.00"),
        )

        new_contract = onboard(
            returning,
            room=new_room,
            move_in=date(2026, 5, 1),
            rent=Decimal("1600000.00"),
            by=self.staff_cycle,
        )

        assert Tenant.objects.count() == 1
        assert new_contract.tenant == returning
        assert new_contract.pk != old_contract.pk
        assert new_contract.payment_pin != old_contract.payment_pin
        assert Invoice.objects.filter(contract=new_contract).count() == 1

    def test_returning_tenant_with_active_contract_is_rejected(self) -> None:
        active_tenant = Tenant.objects.create(
            full_name="Masih Aktif",
            phone_number="0815555555",
            emergency_contact_phone="0816666666",
        )
        TenantContract.objects.create(
            tenant=active_tenant,
            room=self.room_cycle,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal("1500000.00"),
            is_active=True,
        )
        other_room = Room.objects.create(
            kost_location=self.loc_cycle,
            room_number="A-03",
            price_monthly=Decimal("1500000.00"),
        )

        with pytest.raises(ValidationError):
            onboard(
                active_tenant,
                room=other_room,
                move_in=date(2026, 5, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )

        assert TenantContract.objects.filter(tenant=active_tenant).count() == 1
        assert Invoice.objects.count() == 0

    def test_w9_blocks_staff_from_moving_foreign_history_tenant_but_allows_owner(self) -> None:
        foreign_tenant = Tenant.objects.create(
            full_name="Dari Lokasi Lain",
            phone_number="0815555555",
            emergency_contact_phone="0816666666",
        )
        TenantContract.objects.create(
            tenant=foreign_tenant,
            room=self.room_sim,
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            monthly_rent_amount=Decimal("1500000.00"),
            is_active=False,
        )

        with pytest.raises(PermissionDenied):
            onboard(
                foreign_tenant,
                room=self.room_cycle,
                move_in=date(2026, 5, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )
        assert not TenantContract.objects.filter(tenant=foreign_tenant, is_active=True).exists()

        contract = onboard(
            foreign_tenant,
            room=self.room_cycle,
            move_in=date(2026, 5, 1),
            rent=Decimal("1500000.00"),
            by=self.owner,
        )
        assert contract.is_active is True

    def test_onboard_rejects_oversized_ktp_photo_without_creating_records(self) -> None:
        oversized = SimpleUploadedFile(
            "ktp.jpg", b"x" * (5 * 1024 * 1024 + 1), content_type="image/jpeg"
        )
        with pytest.raises(ValidationError):
            onboard(
                TenantData(
                    full_name="Foto Besar",
                    phone_number="0815555555",
                    emergency_contact_phone="0816666666",
                    ktp_photo=oversized,
                ),
                room=self.room_cycle,
                move_in=date(2026, 5, 1),
                rent=Decimal("1500000.00"),
                by=self.staff_cycle,
            )

        assert Tenant.objects.count() == 0
        assert TenantContract.objects.count() == 0
        assert Invoice.objects.count() == 0


@pytest.mark.django_db
class TestOnboardingViews:
    """View, form validation, location scoping, and one-time PIN confirmation tests (R-016)."""

    @pytest.fixture(autouse=True)
    def _plain_staticfiles(self, settings: Any) -> None:
        settings.STORAGES = {
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }

    def setup_method(self) -> None:
        self.loc_a = KostLocation.objects.create(
            name="Kost Ancol",
            address="Jl. Ancol",
            billing_mode=KostLocation.BillingMode.PER_ROOM_CYCLE.value,
            bills_electricity=True,
        )
        self.loc_b = KostLocation.objects.create(
            name="Kost Kana",
            address="Jl. Kana",
            billing_mode=KostLocation.BillingMode.SIMULTANEOUS.value,
            bills_electricity=False,
        )
        self.room_a_free = Room.objects.create(
            kost_location=self.loc_a, room_number="A-01", price_monthly=Decimal("1500000.00")
        )
        self.room_a_taken = Room.objects.create(
            kost_location=self.loc_a, room_number="A-02", price_monthly=Decimal("1600000.00")
        )
        self.room_b_free = Room.objects.create(
            kost_location=self.loc_b, room_number="K-01", price_monthly=Decimal("1400000.00")
        )
        occupant = Tenant.objects.create(
            full_name="Sudah Ada",
            phone_number="0810000000",
            emergency_contact_phone="0820000000",
        )
        TenantContract.objects.create(
            tenant=occupant,
            room=self.room_a_taken,
            start_date=date(2026, 1, 1),
            monthly_rent_amount=Decimal("1600000.00"),
            is_active=True,
        )

        self.staff_a = User.objects.create_user(username="staff_va", password="x", is_staff=True)
        AdminProfile.objects.create(user=self.staff_a, assigned_location=self.loc_a)
        self.owner = User.objects.create_superuser(username="owner_v", email="", password="x")

        self.staff_client = Client()
        self.staff_client.force_login(self.staff_a)
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)

    def test_get_onboard_offers_only_empty_rooms_at_staff_location(self) -> None:
        resp = self.staff_client.get(reverse("tenant_add"))
        assert resp.status_code == 200
        body = resp.content.decode("utf-8")
        assert "A-01" in body
        assert "A-02" not in body
        assert "K-01" not in body
        for cdn in ("cdn.jsdelivr.net", "cdnjs.cloudflare.com"):
            assert cdn not in body

    def test_post_valid_onboard_creates_all_three_and_shows_pin_once_with_copy_button(self) -> None:
        resp = self.staff_client.post(
            reverse("tenant_add"),
            {
                "full_name": "Dewi Lestari",
                "phone_number": "081234567890",
                "emergency_contact_phone": "081298765432",
                "room": str(self.room_a_free.pk),
                "start_date": "2026-04-10",
                "monthly_rent_amount": "1500000",
            },
        )
        assert resp.status_code == 302
        contract = TenantContract.objects.get(tenant__full_name="Dewi Lestari", is_active=True)
        assert Invoice.objects.filter(contract=contract).count() == 1

        confirm = self.staff_client.get(resp["Location"])
        assert confirm.status_code == 200
        confirm_body = confirm.content.decode("utf-8")
        assert contract.payment_pin in confirm_body
        assert "Salin PIN" in confirm_body

        # PIN is shown once: revisiting confirmation does not reveal the PIN again.
        second_visit = self.staff_client.get(resp["Location"])
        assert second_visit.status_code == 302

    def test_post_validation_errors_create_nothing_and_render_field_error(self) -> None:
        oversized = SimpleUploadedFile(
            "ktp.jpg", b"x" * (5 * 1024 * 1024 + 1), content_type="image/jpeg"
        )
        resp_photo = self.staff_client.post(
            reverse("tenant_add"),
            {
                "full_name": "Gagal Foto",
                "phone_number": "081234567890",
                "emergency_contact_phone": "081298765432",
                "ktp_photo": oversized,
                "room": str(self.room_a_free.pk),
                "start_date": "2026-04-10",
                "monthly_rent_amount": "1500000",
            },
        )
        assert resp_photo.status_code == 200
        assert not Tenant.objects.filter(full_name="Gagal Foto").exists()
        assert Invoice.objects.count() == 0
        assert 'aria-invalid="true"' in resp_photo.content.decode("utf-8")

        resp_occupied = self.staff_client.post(
            reverse("tenant_add"),
            {
                "full_name": "Gagal Kamar",
                "phone_number": "081234567890",
                "emergency_contact_phone": "081298765432",
                "room": str(self.room_a_taken.pk),
                "start_date": "2026-04-10",
                "monthly_rent_amount": "1500000",
            },
        )
        assert resp_occupied.status_code == 200
        assert not Tenant.objects.filter(full_name="Gagal Kamar").exists()

        resp_blank_name = self.staff_client.post(
            reverse("tenant_add"),
            {
                "full_name": "   ",
                "phone_number": "081234567890",
                "emergency_contact_phone": "081298765432",
                "room": str(self.room_a_free.pk),
                "start_date": "2026-04-10",
                "monthly_rent_amount": "1500000",
            },
        )
        assert resp_blank_name.status_code == 200
        assert TenantContract.objects.count() == 1  # only pre-existing occupant
        assert Invoice.objects.count() == 0
        assert 'aria-invalid="true"' in resp_blank_name.content.decode("utf-8")

    def test_returning_tenant_preselected_via_assign_url_and_w9_enforced(self) -> None:
        returning = Tenant.objects.create(
            full_name="Lama Ancol",
            phone_number="081200001111",
            emergency_contact_phone="081200002222",
        )
        TenantContract.objects.create(
            tenant=returning,
            room=self.room_a_free,
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            monthly_rent_amount=Decimal("1500000.00"),
            is_active=False,
        )

        get_resp = self.staff_client.get(reverse("tenant_assign_room", args=[returning.pk]))
        assert get_resp.status_code == 200
        assert "Lama Ancol" in get_resp.content.decode("utf-8")

        post_resp = self.staff_client.post(
            reverse("tenant_assign_room", args=[returning.pk]),
            {
                "room": str(self.room_a_free.pk),
                "start_date": "2026-05-01",
                "monthly_rent_amount": "1550000",
            },
        )
        assert post_resp.status_code == 302
        new_contract = TenantContract.objects.get(tenant=returning, is_active=True)
        assert Invoice.objects.filter(contract=new_contract).count() == 1

        foreign = Tenant.objects.create(
            full_name="Lama Kana",
            phone_number="081300001111",
            emergency_contact_phone="081300002222",
        )
        TenantContract.objects.create(
            tenant=foreign,
            room=self.room_b_free,
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            monthly_rent_amount=Decimal("1400000.00"),
            is_active=False,
        )
        assert (
            self.staff_client.get(reverse("tenant_assign_room", args=[foreign.pk])).status_code
            == 404
        )
        assert (
            self.owner_client.get(reverse("tenant_assign_room", args=[foreign.pk])).status_code
            == 200
        )
