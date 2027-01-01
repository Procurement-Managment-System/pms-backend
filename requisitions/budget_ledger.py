"""Item encumbrances and payment attribution, inside existing request locks."""
from decimal import Decimal, ROUND_DOWN

from django.db.models import Sum
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from configuration.models import BudgetItem
from configuration.budget_alert_settings import HIGH_USAGE_PERCENT, configured_budget_alert_value
from configuration.services import organisation_date
from .models import ItemBudgetReservation, PaymentItemAllocation

ZERO = Decimal("0.00")
CENT = Decimal("0.01")


def scoped_plans(requisition, plans):
    """Prefer the nearest section, then the school, then a shared department limit."""
    from departments.reviewers import section_ancestors

    ancestors = {pk: index for index, pk in enumerate(section_ancestors(requisition.section, requisition.school_id))}
    ranked = {}
    for plan in plans:
        if plan.shared_department:
            rank = len(ancestors) + 1
        elif plan.school_id != requisition.school_id:
            continue
        elif plan.section_id is None:
            rank = len(ancestors)
        elif plan.section_id in ancestors:
            rank = ancestors[plan.section_id]
        else:
            continue
        key = plan.catalogue_item_id
        if key not in ranked or rank < ranked[key][0]:
            ranked[key] = (rank, [plan])
        elif rank == ranked[key][0]:
            ranked[key][1].append(plan)
    return {key: value[1] for key, value in ranked.items()}


def matching_budget_items(requisition, rows=None, *, cache=True, year=None):
    """Resolve an unambiguous item budget in the request's own scope and period."""
    cache = cache and year is None
    if cache and hasattr(requisition, '_matched_item_budgets'):
        return requisition._matched_item_budgets
    rows = list(rows if rows is not None else requisition.items.all())
    matches = {}
    if requisition.school_id and requisition.department_id and requisition.submitted_at:
        day = organisation_date(requisition.submitted_at)
        plans = BudgetItem.objects.filter(
            line__allocation__cost_center__department_id=requisition.department_id,
            catalogue_item_id__in={row.catalogue_item_id for row in rows if row.catalogue_item_id},
            start_date__lte=day, end_date__gte=day).select_related('line__allocation__cost_center')
        if year is None:
            plans = plans.filter(line__allocation__financial_year__is_closed=False)
        else:
            plans = plans.filter(line__allocation__financial_year=year)
        by_item = scoped_plans(requisition, plans)
        for row in rows:
            candidates = by_item.get(row.catalogue_item_id, [])
            if len(candidates) == 1 and (not row.unit or row.unit == candidates[0].unit):
                matches[row.pk] = candidates[0]
    if cache:
        requisition._matched_item_budgets = matches
    return matches


@transaction.atomic
def apply_budget_prices(requisition, *, request=None):
    """Default missing estimates from one approved, scoped plan; preserve priced lines."""
    if not requisition.school_id or not requisition.department_id or not requisition.submitted_at:
        return 0
    rows = list(requisition.items.select_for_update().filter(estimated_unit_cost__isnull=True, catalogue_item__isnull=False))
    if not rows:
        return 0
    plans = matching_budget_items(requisition, rows, cache=False)
    changes = {}
    for row in rows:
        plan = plans.get(row.pk)
        if not plan:
            continue
        row.estimated_unit_cost, row.unit = plan.unit_cost, plan.unit
        row.save(update_fields=["estimated_unit_cost", "unit"])
        changes[str(row.pk)] = {"from": None, "to": str(plan.unit_cost), "budget_item": plan.pk}
    if changes:
        getattr(requisition, "_prefetched_objects_cache", {}).pop("items", None)
        from audit.services import record_audit
        record_audit(action="update", module="requisitions", request=request, instance=requisition,
            details="Item prices filled from the approved budget.", changes={"item_prices": changes})
    return len(changes)


def item_usage(budget):
    return usage_totals([budget])[budget.pk]


def usage_totals(budgets):
    ids = [budget.pk for budget in budgets]
    holds = {row["budget_item_id"]: row for row in ItemBudgetReservation.objects.filter(
        budget_item_id__in=ids, released_at__isnull=True).values("budget_item_id").annotate(amount=Sum("amount"), quantity=Sum("quantity"))}
    payments = {row["reservation__budget_item_id"]: row["amount"] for row in PaymentItemAllocation.objects.filter(
        reservation__budget_item_id__in=ids).values("reservation__budget_item_id").annotate(amount=Sum("amount"))}
    active_payments = {row["reservation__budget_item_id"]: row["amount"] for row in PaymentItemAllocation.objects.filter(
        reservation__budget_item_id__in=ids, reservation__released_at__isnull=True).values("reservation__budget_item_id").annotate(amount=Sum("amount"))}
    warning_percent = configured_budget_alert_value(HIGH_USAGE_PERCENT) if ids else None
    totals = {}
    for budget in budgets:
        hold = holds.get(budget.pk, {})
        quantity = hold.get("quantity", ZERO)
        paid = payments.get(budget.pk, ZERO)
        reserved = max(ZERO, hold.get("amount", ZERO) - active_payments.get(budget.pk, ZERO))
        used = reserved + paid
        percent = used / budget.amount * 100 if budget.amount else ZERO
        status = "normal"
        if used >= budget.amount or quantity >= budget.maximum_quantity:
            status = "out_of_budget"
        elif warning_percent is not None and percent > warning_percent:
            status = "high_usage"
        totals[budget.pk] = {"spent": paid, "reserved": reserved, "available": budget.amount - used,
            "quantity_used": quantity, "quantity_available": budget.maximum_quantity - quantity,
            "usage_percent": percent.quantize(CENT), "remaining": max(ZERO, budget.amount - used),
            "over_budget": max(ZERO, used - budget.amount),
            "status": status}
    return totals


def holder_can_use_plan(holder, requisition, plan):
    from .services import is_shop_budget_holder

    centre = plan.line.allocation.cost_center
    if requisition.shop_id and is_shop_budget_holder(holder):
        return centre.is_active
    return centre.is_active and (
        centre.owner_id == holder.pk
        or (centre.owner_id is None and requisition.school_id
            and requisition.school.owner_id == holder.pk
            and centre.campus.casefold() == requisition.school.name.casefold())
    )


def reserve_items(requisition, year, *, persist=True, holder=None):
    """Validate every match before writing, so a failed check never leaves holds."""
    budgets = BudgetItem.objects.filter(
        line__allocation__cost_center__department_id=requisition.department_id,
        line__allocation__financial_year=year,
    ).select_related("catalogue_item").order_by("pk")
    if persist:
        budgets = budgets.select_for_update()
    budgets = list(budgets)
    if not budgets:
        return  # Existing aggregate budgets remain usable until item budgets are uploaded.
    day = organisation_date(requisition.submitted_at)
    existing = {hold.requisition_item_id: hold for hold in requisition.item_budget_reservations.filter(
        submission_at=requisition.submitted_at, released_at__isnull=True)}
    by_item = scoped_plans(requisition, [budget for budget in budgets if budget.start_date <= day <= budget.end_date])
    pending = []
    for row in requisition.items.order_by("pk"):
        matches = by_item.get(row.catalogue_item_id, [])
        if not matches:
            scope = "this school and date"
            if requisition.section_id:
                scope = "the request's section, school or shared department for this date"
            raise ValidationError({"item_budget": (
                f"{row.display_name}: out of budget because no approved item budget matches "
                f"{scope}. Check the item budget or request exception review."
            )})
        if len(matches) != 1:
            raise ValidationError({"item_budget": f"{row.display_name}: multiple budget lines match. Ask the Budget Holder to correct them."})
        budget = matches[0]
        if holder and (requisition.section_id or budget.section_id or budget.shared_department):
            if not holder_can_use_plan(holder, requisition, budget):
                raise ValidationError({"item_budget": f"{row.display_name}: the applicable budget is outside your assigned scope."})
        if row.unit and row.unit != budget.unit:
            raise ValidationError({"item_budget": "The item unit changed. Ask the Budget Holder to review it."})
        if row.estimated_unit_cost is None or row.estimated_unit_cost <= ZERO:
            raise ValidationError({"item_budget": "Complete item prices before budget review."})
        amount = (row.estimated_unit_cost * row.quantity).quantize(CENT)
        hold = existing.get(row.pk)
        if hold:
            if hold.budget_item_id != budget.pk or hold.amount != amount or hold.quantity != row.quantity:
                raise ValidationError({"item_budget": "The reserved items changed. Return the request for correction."})
            continue
        usage = item_usage(budget)
        same_budget = [entry for entry in pending if entry.budget_item_id == budget.pk]
        amount_available = usage["available"] - sum((entry.amount for entry in same_budget), ZERO)
        quantity_available = usage["quantity_available"] - sum((entry.quantity for entry in same_budget), ZERO)
        if amount > amount_available or row.quantity > quantity_available:
            raise ValidationError({"item_budget": (
                f"{row.display_name}: out of budget for this item. "
                f"Available amount: {amount_available}; requested amount: {amount}. "
                f"Available quantity: {quantity_available}; requested quantity: {row.quantity}. "
                "Request exception review."
            )})
        pending.append(ItemBudgetReservation(requisition=requisition, requisition_item=row,
            budget_item=budget, submission_at=requisition.submitted_at, amount=amount, quantity=row.quantity))
    if persist:
        ItemBudgetReservation.objects.bulk_create(pending)


def release_items(requisition):
    requisition.item_budget_reservations.filter(released_at__isnull=True).update(released_at=timezone.now())


def allocate_payment(payment, items):
    """Largest remainder preserves exact payment totals, including partial cents."""
    if payment.item_allocations.exists():
        return
    previous = {entry["requisition_item_id"]: entry["total"] for entry in PaymentItemAllocation.objects.filter(
        payment__requisition=payment.requisition).exclude(payment=payment).values("requisition_item_id").annotate(total=Sum("amount"))}
    from .services import _payable_unit_cost

    rows = sorted(items, key=lambda item: item.pk)
    values = {row.pk: (_payable_unit_cost(row) or ZERO) * row.quantity for row in rows}
    weights = [(row, max(ZERO, values[row.pk] - previous.get(row.pk, ZERO))) for row in rows]
    total = sum((amount for _, amount in weights), ZERO)
    if payment.amount > total:
        # A higher award amount approved by Finance can take payments past the line estimates.
        # The caller has already held the payment to that approved amount, so split it by line value.
        weights = [(row, values[row.pk]) for row in rows]
        total = sum((amount for _, amount in weights), ZERO)
    if total <= ZERO:
        raise ValidationError({"amount": "Payment exceeds the remaining item values. Review the approved prices."})
    splits = []
    for row, weight in weights:
        exact = payment.amount * weight / total
        floor = exact.quantize(CENT, rounding=ROUND_DOWN)
        splits.append([row, floor, exact - floor])
    remainder = int((payment.amount - sum((entry[1] for entry in splits), ZERO)) / CENT)
    for entry in sorted(splits, key=lambda entry: (-entry[2], entry[0].pk))[:remainder]:
        entry[1] += CENT
    holds = {hold.requisition_item_id: hold for hold in payment.requisition.item_budget_reservations.filter(
        released_at__isnull=True, submission_at=payment.requisition.submitted_at)}
    PaymentItemAllocation.objects.bulk_create([PaymentItemAllocation(payment=payment,
        requisition_item=row, reservation=holds.get(row.pk), amount=amount)
        for row, amount, _ in splits if amount > ZERO])
