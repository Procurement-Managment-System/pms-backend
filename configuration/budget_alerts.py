"""Send usage reminders on the configured interval and exhaustion immediately."""

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from configuration.services import organisation_date

from notifications.models import Notification, NotificationEvent
from requisitions.budget_ledger import usage_totals
from requisitions.services import BUDGET_HOLDER_ROLE_PATTERN
from .budget_alert_settings import REPEAT_DAYS, configured_budget_alert_value
from .models import BudgetItem, BudgetUsageAlert


def process_budget_alerts():
    now = timezone.now()
    today = organisation_date(now)
    repeat_days = configured_budget_alert_value(REPEAT_DAYS)
    items = BudgetItem.objects.filter(start_date__lte=today, end_date__gte=today,
        line__allocation__financial_year__is_closed=False,
        line__allocation__cost_center__is_active=True,
        line__allocation__cost_center__department__is_active=True,
        line__allocation__cost_center__owner__is_active=True,
        line__allocation__cost_center__owner__groups__name__iregex=BUDGET_HOLDER_ROLE_PATTERN,
        # Only the head of the item's school hears about that school's budget.
        school__owner=F("line__allocation__cost_center__owner")).select_related(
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
                if state.last_status == usage["status"] and state.last_sent_at:
                    if repeat_days is None or (now - state.last_sent_at).days < repeat_days:
                        continue
                title = "Out of budget" if usage["status"] == "out_of_budget" else "High budget usage"
                Notification.objects.create(recipient=state.recipient, title=title,
                    event=NotificationEvent.BUDGET_EXHAUSTION,
                    message=f"{item.catalogue_item.name} · {item.school.name}: {usage['usage_percent']}% used or reserved.",
                    related_type="configuration.BudgetItem", related_id=str(item.pk))
                state.last_sent_at, state.last_status = now, usage["status"]
                state.save(update_fields=["last_sent_at", "last_status"])
                created += 1
        last = batch[-1].pk
