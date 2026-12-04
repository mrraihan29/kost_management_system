"""Daily UU 27/2022 data retention management command (EKM-35)."""

from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from tenants.retention import apply_retention


class Command(BaseCommand):
    help = "Apply UU 27/2022 retention: remove expired KTP photos (30d) and records (>5y)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--today",
            type=str,
            default=None,
            help="Override reference date (YYYY-MM-DD) for deterministic runs.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        raw_today = options.get("today")
        ref_date = date.fromisoformat(raw_today) if isinstance(raw_today, str) else None
        result = apply_retention(today=ref_date)
        self.stdout.write(
            f"ktp_photos_removed={result.ktp_photos_removed} "
            f"tenants_deleted={result.tenants_deleted} "
            f"contracts_deleted={result.contracts_deleted} "
            f"invoices_deleted={result.invoices_deleted} "
            f"payments_deleted={result.payments_deleted} "
            f"tickets_deleted={result.tickets_deleted} "
            f"files_deleted={result.files_deleted}"
        )
