"""Idempotent synthetic seed data generator for local dev and staging benchmarks (R-005)."""

import random
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone
from faker import Faker

from core.models import KostLocation, Room
from finance.models import ElectricityReading, Invoice, Payment
from tenants.models import MaintenanceTicket, Tenant, TenantContract

_DEFAULT_LOCATIONS: list[tuple[str, str, Decimal, str, bool, int]] = [
    (
        "Kost Ancol",
        "Jl. Pasir Putih, Ancol",
        Decimal("1500.00"),
        KostLocation.BillingMode.PER_ROOM_CYCLE.value,
        True,
        40,
    ),
    (
        "Kost Kana",
        "Jl. Dago Pakar, Bandung",
        Decimal("1700.00"),
        KostLocation.BillingMode.SIMULTANEOUS.value,
        False,
        6,
    ),
    (
        "Kost UNS",
        "Jl. Ir Sutami, Solo",
        Decimal("1300.00"),
        KostLocation.BillingMode.SIMULTANEOUS.value,
        False,
        22,
    ),
]


class Command(BaseCommand):
    help = "Seed synthetic kost locations, rooms, contracts, and monthly invoices."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--locations", type=int, default=3, help="Number of kost locations.")
        parser.add_argument(
            "--rooms",
            type=int,
            default=None,
            help="Rooms per location (defaults to legacy counts 40/6/22).",
        )
        parser.add_argument(
            "--months", type=int, default=1, help="Months of invoices per active contract."
        )
        parser.add_argument("--seed", type=int, default=42, help="PRNG seed for reproducibility.")
        parser.add_argument(
            "--force-staging",
            action="store_true",
            help="Allow running when DEBUG=False (staging benchmark only).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.DEBUG and not options["force_staging"]:
            raise CommandError(
                "Refusing to run seed_data when DEBUG=False. Pass --force-staging on staging."
            )

        num_locations: int = max(1, int(options["locations"]))
        rooms_override: int | None = int(options["rooms"]) if options["rooms"] is not None else None
        months: int = max(1, int(options["months"]))
        seed_val: int = int(options["seed"])

        rng = random.Random(seed_val)
        fake = Faker(["id_ID"])
        fake.seed_instance(seed_val)

        with transaction.atomic():
            locations = self._ensure_locations_and_rooms(num_locations, rooms_override, rng)
            empty_rooms = list(
                Room.objects.filter(kost_location__in=locations, contracts__isnull=True)
                .select_related("kost_location")
                .order_by("pk")
            )
            if not empty_rooms:
                self.stdout.write(self.style.WARNING("All rooms already occupied; skipping."))
                return

            target_occupied = min(int(len(empty_rooms) * 0.8) or len(empty_rooms), len(empty_rooms))
            chosen_rooms = rng.sample(empty_rooms, target_occupied)
            self._seed_contracts_and_invoices(chosen_rooms, months, rng, fake)

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {num_locations} locations, {Room.objects.count()} total rooms, "
                f"{target_occupied} new contracts x {months} months."
            )
        )

    def _ensure_locations_and_rooms(
        self,
        num_locations: int,
        rooms_override: int | None,
        rng: random.Random,
    ) -> list[KostLocation]:
        locations: list[KostLocation] = []
        new_rooms: list[Room] = []
        prices = [Decimal("1000000"), Decimal("1500000"), Decimal("2000000")]

        for idx in range(num_locations):
            if idx < len(_DEFAULT_LOCATIONS):
                name, addr, rate, mode, bills_elec, default_count = _DEFAULT_LOCATIONS[idx]
                prefix = name.split()[-1][0].upper()
            else:
                name = f"Kost Lokasi {idx + 1}"
                addr = f"Jl. Contoh No. {idx + 1}"
                rate = Decimal("1500.00")
                mode = KostLocation.BillingMode.SIMULTANEOUS.value
                bills_elec = False
                default_count = 20
                prefix = f"L{idx + 1}"

            loc, _ = KostLocation.objects.get_or_create(
                name=name,
                defaults={
                    "address": addr,
                    "electricity_rate_per_kwh": rate,
                    "billing_mode": mode,
                    "bills_electricity": bills_elec,
                },
            )
            locations.append(loc)

            count = rooms_override if rooms_override is not None else default_count
            existing_nums = set(
                Room.objects.filter(kost_location=loc).values_list("room_number", flat=True)
            )
            for r_idx in range(1, count + 1):
                room_num = f"{prefix}-{100 + r_idx}"
                if room_num not in existing_nums:
                    new_rooms.append(
                        Room(
                            kost_location=loc,
                            room_number=room_num,
                            price_monthly=rng.choice(prices),
                            is_token_electricity=not loc.bills_electricity,
                        )
                    )

        if new_rooms:
            Room.objects.bulk_create(new_rooms)
        return locations

    def _seed_contracts_and_invoices(
        self,
        rooms: list[Room],
        months: int,
        rng: random.Random,
        fake: Faker,
    ) -> None:
        today = timezone.localdate()
        now = timezone.now()
        tz = timezone.get_current_timezone()

        tenants = Tenant.objects.bulk_create(
            [
                Tenant(
                    full_name=fake.name(),
                    phone_number=fake.phone_number()[:20],
                    emergency_contact_phone=fake.phone_number()[:20],
                )
                for _ in rooms
            ]
        )

        used_pins = set(TenantContract.objects.values_list("payment_pin", flat=True))
        contracts_to_create: list[TenantContract] = []
        for room, tenant in zip(rooms, tenants, strict=True):
            pin = self._next_pin(rng, used_pins)
            cycle_day = (
                rng.randint(1, 28)
                if room.kost_location.billing_mode == KostLocation.BillingMode.PER_ROOM_CYCLE.value
                else 1
            )
            start_date = (today - relativedelta(months=months)).replace(day=cycle_day)
            contracts_to_create.append(
                TenantContract(
                    tenant=tenant,
                    room=room,
                    start_date=start_date,
                    monthly_rent_amount=room.price_monthly,
                    payment_pin=pin,
                    is_active=True,
                )
            )
        contracts = TenantContract.objects.bulk_create(contracts_to_create)

        invoices_to_create: list[Invoice] = []
        meter_specs: list[tuple[int, int, Decimal]] = []  # (start_kwh, end_kwh, rate)
        for contract in contracts:
            is_metered = not contract.room.is_token_electricity
            rate = contract.room.kost_location.electricity_rate_per_kwh
            for offset in range(months - 1, -1, -1):
                period = (today - relativedelta(months=offset)).replace(
                    day=min(contract.start_date.day, 28)
                )
                due_date = period + timedelta(days=10)
                if offset > 0:
                    status = "LUNAS" if rng.random() < 0.9 else "TELAT_BAYAR"
                else:
                    status = rng.choices(
                        ["LUNAS", "BELUM_LUNAS", "MENUNGGU_VERIFIKASI", "TELAT_BAYAR"],
                        weights=[45, 30, 15, 10],
                        k=1,
                    )[0]
                    if period > today and status == "TELAT_BAYAR":
                        status = "BELUM_LUNAS"

                elec_amount = Decimal("0")
                if is_metered and (
                    status in ("LUNAS", "MENUNGGU_VERIFIKASI") or rng.random() < 0.8
                ):
                    kwh = rng.randint(40, 140)
                    elec_amount = Decimal(kwh) * rate
                    meter_specs.append((1000, 1000 + kwh, rate))
                else:
                    meter_specs.append((0, 0, Decimal("0")))

                invoices_to_create.append(
                    Invoice(
                        contract=contract,
                        billing_period_start=period,
                        due_date=due_date,
                        base_rent_amount=contract.monthly_rent_amount,
                        electricity_bill_amount=elec_amount,
                        total_amount=contract.monthly_rent_amount + elec_amount,
                        billing_period_year=period.year,
                        billing_period_month=period.month,
                        status=status,
                    )
                )

        invoices = Invoice.objects.bulk_create(invoices_to_create)

        readings: list[ElectricityReading] = []
        payments: list[Payment] = []
        for inv, (m_start, m_end, m_rate) in zip(invoices, meter_specs, strict=True):
            if m_end > m_start:
                readings.append(
                    ElectricityReading(
                        invoice=inv,
                        meter_reading_start=m_start,
                        meter_reading_end=m_end,
                        rate_per_kwh=m_rate,
                        calculated_amount=inv.electricity_bill_amount,
                    )
                )
            if inv.status == "LUNAS":
                verified_dt = min(
                    datetime.combine(inv.billing_period_start + timedelta(days=3), time(10, 0), tz),
                    now,
                )
                payments.append(
                    Payment(
                        invoice=inv,
                        payment_proof_file="payment_proofs/seed.png",
                        status="APPROVED",
                        verified_at=verified_dt,
                    )
                )
            elif inv.status == "MENUNGGU_VERIFIKASI":
                payments.append(
                    Payment(
                        invoice=inv,
                        payment_proof_file="payment_proofs/seed.png",
                        status="PENDING",
                    )
                )

        if readings:
            ElectricityReading.objects.bulk_create(readings)
        if payments:
            Payment.objects.bulk_create(payments)

        # Seed a few pending maintenance tickets across contracts for realistic work queue
        ticket_contracts = contracts[: min(9, len(contracts))]
        MaintenanceTicket.objects.bulk_create(
            [
                MaintenanceTicket(
                    contract=c,
                    title=f"Perbaikan ringan kamar {c.room.room_number}",
                    description="Laporan uji skala dari seed_data.",
                    status="PENDING",
                )
                for c in ticket_contracts
            ]
        )

    @staticmethod
    def _next_pin(rng: random.Random, used_pins: set[str]) -> str:
        while True:
            pin = f"{rng.randrange(1_000_000):06d}"
            if pin not in used_pins:
                used_pins.add(pin)
                return pin
