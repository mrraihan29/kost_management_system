from decimal import Decimal
from typing import Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import Room
from core.scoping import scoped
from finance.forms import validate_image_file  # Reuse existing validator
from users.models import User

from .models import Tenant, TenantContract


class TenantForm(forms.ModelForm):
    """Edit form for existing Tenant personal data."""

    class Meta:
        model = Tenant
        fields = ["full_name", "phone_number", "emergency_contact_phone", "ktp_photo"]
        widgets = {
            "full_name": forms.TextInput(
                attrs={"class": "form-control-clean", "placeholder": "Nama Lengkap"}
            ),
            "phone_number": forms.TextInput(
                attrs={"class": "form-control-clean", "placeholder": "08xxxxxxxx"}
            ),
            "emergency_contact_phone": forms.TextInput(
                attrs={"class": "form-control-clean", "placeholder": "Nomor Kontak Darurat"}
            ),
            "ktp_photo": forms.FileInput(attrs={"class": "form-control-clean"}),
        }
        labels = {
            "full_name": "Nama Lengkap",
            "phone_number": "Nomor HP",
            "emergency_contact_phone": "Kontak Darurat",
            "ktp_photo": "Foto KTP (Opsional)",
        }

    def clean_ktp_photo(self):
        """SEC-11b: Validasi file KTP (ukuran max 5MB, format gambar saja)."""
        f = self.cleaned_data.get("ktp_photo")
        if f:
            validate_image_file(f)
        return f


class OnboardingForm(forms.Form):
    """Single-step onboarding form for new or returning Tenants (R-016)."""

    full_name = forms.CharField(max_length=200, label="Nama lengkap")
    phone_number = forms.CharField(max_length=20, label="Nomor HP")
    emergency_contact_phone = forms.CharField(max_length=20, label="Nomor kontak darurat")
    ktp_photo = forms.ImageField(required=False, label="Foto KTP (opsional)")
    room = forms.ModelChoiceField(queryset=Room.objects.none(), label="Kamar")
    start_date = forms.DateField(
        label="Tanggal masuk",
        initial=lambda: timezone.localdate().isoformat(),
    )
    monthly_rent_amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("1"),
        label="Harga sewa bulanan (Rp)",
    )

    def __init__(
        self,
        *args: Any,
        user: User,
        tenant: Tenant | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.tenant = tenant
        if tenant is not None:
            for field_name in (
                "full_name",
                "phone_number",
                "emergency_contact_phone",
                "ktp_photo",
            ):
                self.fields[field_name].required = False

        occupied_room_ids = TenantContract.objects.filter(is_active=True).values_list(
            "room_id", flat=True
        )
        empty_rooms = (
            scoped(Room.objects.select_related("kost_location"), user, "kost_location")
            .exclude(id__in=occupied_room_ids)
            .order_by("kost_location__name", "room_number")
        )
        cast(forms.ModelChoiceField, self.fields["room"]).queryset = empty_rooms

    def clean_ktp_photo(self):
        f = self.cleaned_data.get("ktp_photo")
        if f:
            validate_image_file(f)
        return f

    def clean_room(self):
        room = self.cleaned_data.get("room")
        if room is not None and TenantContract.objects.filter(room=room, is_active=True).exists():
            raise ValidationError("Kamar ini sudah terisi. Pilih kamar kosong lainnya.")
        return room
