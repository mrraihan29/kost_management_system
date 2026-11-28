"""R-017: every REJECTED payment carries a reason (backfill first, then the constraint)."""

from django.db import migrations, models
from django.db.models import Q
from django.db.models.functions import Length, Trim
from django.db.models.lookups import GreaterThan

UNRECORDED = "Ditolak (alasan tidak tercatat)"


def backfill_rejection_notes(apps, schema_editor):
    Payment = apps.get_model("finance", "Payment")
    rejected = Payment.objects.filter(status="REJECTED")
    rejected.filter(Q(rejection_note__isnull=True) | Q(rejection_note__regex=r"^\s*$")).update(
        rejection_note=UNRECORDED
    )


class Migration(migrations.Migration):
    dependencies = [
        ("finance", "0008_alter_invoice_due_date_help_text"),
    ]

    operations = [
        migrations.RunPython(backfill_rejection_notes, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(
                condition=~models.Q(status="REJECTED")
                | (
                    models.Q(rejection_note__isnull=False)
                    & models.Q(GreaterThan(Length(Trim("rejection_note")), 0))
                ),
                name="payment_rejected_has_reason",
            ),
        ),
    ]
