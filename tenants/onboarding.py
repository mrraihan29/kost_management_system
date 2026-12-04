"""Unified tenant, contract, and first-invoice onboarding (R-016)."""

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.contrib.auth.base_user import AbstractBaseUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction

from core.models import KostLocation, Room
from core.scoping import NoLocation, location_for
from finance import billing
from finance.forms import validate_image_file
from tenants.models import Tenant, TenantContract

security_logger = logging.getLogger("security")


@dataclass(frozen=True, slots=True)
class TenantData:
    """Personal details required when onboarding a new Tenant."""

    full_name: str
    phone_number: str
    emergency_contact_phone: str
    ktp_photo: UploadedFile | None = None


def can_staff_onboard_tenant(tenant: Tenant, user_location: KostLocation | None) -> bool:
    """Enforce W9: Staff can onboard a fresh tenant or one with history at Staff's location."""
    if user_location is None:
        return True
    has_contracts = tenant.contracts.exists()
    if not has_contracts:
        return True
    return tenant.contracts.filter(room__kost_location=user_location).exists()


def onboard(
    tenant_data: TenantData | Tenant,
    room: Room,
    move_in: date,
    rent: Decimal,
    by: AbstractBaseUser,
) -> TenantContract:
    """Create Tenant (if new), active TenantContract with PIN, and first Invoice atomically."""
    try:
        user_location = location_for(by)
    except NoLocation as exc:
        raise PermissionDenied("Staff harus ditugaskan ke lokasi terlebih dahulu.") from exc

    if user_location is not None and room.kost_location != user_location:
        raise PermissionDenied("Anda tidak memiliki akses ke kamar di lokasi ini.")

    if rent <= Decimal("0"):
        raise ValidationError({"monthly_rent_amount": "Harga sewa harus lebih besar dari 0."})

    if not isinstance(tenant_data, Tenant) and tenant_data.ktp_photo is not None:
        try:
            validate_image_file(tenant_data.ktp_photo)
        except ValidationError as exc:
            raise ValidationError({"ktp_photo": "; ".join(exc.messages)}) from exc

    with transaction.atomic():
        locked_room = (
            Room.objects.select_for_update().select_related("kost_location").get(pk=room.pk)
        )
        if TenantContract.objects.filter(room=locked_room, is_active=True).exists():
            raise ValidationError({"room": "Kamar ini sudah memiliki kontrak aktif."})

        if isinstance(tenant_data, Tenant):
            tenant = Tenant.objects.select_for_update().get(pk=tenant_data.pk)
            if not can_staff_onboard_tenant(tenant, user_location):
                raise PermissionDenied("Penghuni dari lokasi lain tidak dapat dipindahkan.")
            if tenant.contracts.filter(is_active=True).exists():
                raise ValidationError({"tenant": "Penghuni ini sudah memiliki kontrak aktif."})
        else:
            tenant = Tenant(
                full_name=tenant_data.full_name.strip(),
                phone_number=tenant_data.phone_number.strip(),
                emergency_contact_phone=tenant_data.emergency_contact_phone.strip(),
                ktp_photo=tenant_data.ktp_photo,
            )
            tenant.full_clean()
            tenant.save()

        contract = TenantContract.objects.create(
            tenant=tenant,
            room=locked_room,
            start_date=move_in,
            monthly_rent_amount=rent,
            is_active=True,
        )
        billing.first_invoice(contract)

    security_logger.info(
        "AUDIT | user=%s | action=TENANT_ONBOARDED | tenant=%s | room=%s | contract=%s",
        by.get_username(),
        tenant.pk,
        locked_room.room_number,
        contract.pk,
    )
    return contract
