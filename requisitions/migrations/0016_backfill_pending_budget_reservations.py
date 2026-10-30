from decimal import Decimal

from django.db import migrations
from django.db.models import Exists, OuterRef


def backfill_pending_reservations(apps, schema_editor):
    """Preserve completed budget decisions without changing workflow or history."""
    Requisition = apps.get_model("requisitions", "Requisition")
    Review = apps.get_model("requisitions", "RequisitionReview")
    alias = schema_editor.connection.alias
    approvals = Review.objects.using(alias).filter(
        requisition_id=OuterRef("pk"),
        decision="approved",
        level__role__iregex=r"^budget[ _-]holder$",
        created_at__gte=OuterRef("submitted_at"),
    )
    requests = (
        Requisition.objects.using(alias)
        .filter(status="SUBMITTED", submitted_at__isnull=False, budget_reserved_amount__isnull=True)
        .annotate(budget_approved=Exists(approvals))
        .filter(budget_approved=True)
        .prefetch_related("items")
    )
    for requisition in requests.iterator(chunk_size=200):
        items = list(requisition.items.all())
        # Leave incomplete legacy data unchanged rather than inventing a cost.
        if not items or any(
            item.quantity <= 0 or item.estimated_unit_cost is None or item.estimated_unit_cost <= 0
            for item in items
        ):
            continue
        total = sum((item.quantity * item.estimated_unit_cost for item in items), Decimal("0.00"))
        if total <= Decimal("9999999999999999.99"):
            Requisition.objects.using(alias).filter(
                pk=requisition.pk, budget_reserved_amount__isnull=True,
            ).update(budget_reserved_amount=total)


class Migration(migrations.Migration):
    dependencies = [("requisitions", "0015_requisition_budget_reservation")]

    operations = [
        migrations.RunPython(backfill_pending_reservations, migrations.RunPython.noop),
    ]
