"""Daily usage reminders; a change to out-of-budget alerts immediately."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from configuration.services import organisation_date

from notifications.models import Notification
from requisitions.budget_ledger import usage_totals
from .models import BudgetItem, BudgetUsageAlert


def process_budget_alerts():
    now = timezone.now()
    items = BudgetItem.objects.filter(end_date__gte=organisation_date(now),
        line__allocation__financial_year__is_closed=False,
        line__allocation__cost_center__owner__is_active=True,
        line__allocation__cost_center__owner__groups__name__iregex=r"^budget[ _-]holder$").select_related(
            "line__allocation__cost_center__owner", "catalogue_item", "school").distinct()
    created = 0
    # Batches bound aggregation memory and query parameter counts.
    last = 0
    while True:
        batch = list(items.filter(pk__gt=last).order_by("pk")[:200])
        if not batch:
            return created
        totals = usage_totals(batch)
        for item in batch:
            usage = totals[item.pk]
            if usage["status"] == "normal":
                continue
            with transaction.atomic():
                state, _ = BudgetUsageAlert.objects.get_or_create(budget_item=item,
                    recipient=item.line.allocation.cost_center.owner)
                state = BudgetUsageAlert.objects.select_for_update().get(pk=state.pk)
                if state.last_status == usage["status"] and state.last_sent_at and state.last_sent_at > now - timedelta(days=1):
                    continue
                title = "Out of budget" if usage["status"] == "out_of_budget" else "High budget usage"
                Notification.objects.create(recipient=state.recipient, title=title,
                    message=f"{item.catalogue_item.name} · {item.school.name}: {usage['usage_percent']}% used or reserved.",
                    related_type="configuration.BudgetItem", related_id=str(item.pk))
                state.last_sent_at, state.last_status = now, usage["status"]
                state.save(update_fields=["last_sent_at", "last_status"])
                created += 1
        last = batch[-1].pk
