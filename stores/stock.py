from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Lower
from rest_framework.exceptions import ValidationError

from audit.models import AuditLog
from audit.services import record_audit
from configuration.models import RecordCodeSequence
from notifications.models import NotificationEvent
from notifications.services import notify_users

from .models import StockIssue, StockIssueLine, StockItem, StockMovement

MAX_QUANTITY = 2**63 - 1


def stock_item_for(catalogue_item_id, item_name, unit):
    if catalogue_item_id is not None:
        return StockItem.objects.get_or_create(
            catalogue_item_id=catalogue_item_id, defaults={"item_name": item_name, "unit": unit},
        )[0]
    matches = StockItem.objects.alias(normalized_name=Lower("item_name")).filter(
        normalized_name=Lower(Value(item_name)),
    )
    return matches.get_or_create(
        catalogue_item=None, unit=unit,
        defaults={"item_name": item_name},
    )[0]


def lock_stock_items(item_ids):
    return {item.pk: item for item in StockItem.objects.select_for_update().filter(pk__in=item_ids).order_by("pk")}


def _receipt_cost(value):
    try:
        amount = Decimal(value)
        if amount.is_finite() and 0 <= amount < Decimal("99999999999999.995"):
            return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


def increase_stock(item, quantity, unit_cost):
    balance = item.quantity_on_hand + quantity
    if balance > MAX_QUANTITY:
        raise ValidationError({"quantity": f"Stock balance for item {item.pk} exceeds the supported maximum."})
    if unit_cost is not None:
        with localcontext() as context:
            context.prec = 50
            value = item.quantity_on_hand * item.average_unit_cost + quantity * unit_cost
            item.average_unit_cost = (value / balance).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    item.quantity_on_hand = balance
    item.save(update_fields=["quantity_on_hand", "average_unit_cost", "updated_at"])


def post_receipt_stock(order, receipt, lines):
    prices = {line["requisition_item"]: line.get("unit_price") for line in order.lines}
    accepted = sorted(
        (line for line in lines if line.accepted_qty > 0),
        key=lambda line: (line.catalogue_item_id or 0, line.item_name.lower(), line.unit, line.pk),
    )
    targets = [
        (line, stock_item_for(line.catalogue_item_id, line.item_name, line.unit).pk)
        for line in accepted
    ]
    items = lock_stock_items({item_id for _, item_id in targets})
    for line, item_id in targets:
        item = items[item_id]
        unit_cost = _receipt_cost(prices.get(line.po_line_key["requisition_item"]))
        increase_stock(item, line.accepted_qty, unit_cost)
        StockMovement.objects.create(
            stock_item=item, movement_type=StockMovement.Type.RECEIPT, direction=StockMovement.Direction.IN,
            quantity=line.accepted_qty, unit_cost=unit_cost, balance_after=item.quantity_on_hand,
            reference_type=StockMovement.ReferenceType.GRN_LINE, reference_id=line.pk,
            performed_by=receipt.verified_by,
        )


@transaction.atomic
def issue_stock(request, data):
    quantities = Counter()
    for line in data["lines"]:
        quantities[line["stock_item"]] += line["quantity"]
    items = lock_stock_items(quantities)
    if missing := sorted(quantities.keys() - items.keys()):
        raise ValidationError({"lines": f"Unknown stock items: {', '.join(map(str, missing))}."})
    shortages = [
        {"stock_item": item.pk, "requested": quantities[item.pk], "available": item.quantity_on_hand}
        for item in items.values() if quantities[item.pk] > item.quantity_on_hand
    ]
    if shortages:
        raise ValidationError({"insufficient_stock": shortages})

    RecordCodeSequence.objects.get_or_create(prefix="ISS")
    counter = RecordCodeSequence.objects.select_for_update().get(prefix="ISS")
    counter.value += 1
    counter.save(update_fields=["value"])
    issue = StockIssue.objects.create(
        number=f"ISS-{counter.value:04d}", issued_by=request.user,
        **{key: value for key, value in data.items() if key != "lines"},
    )
    recipients = None
    for item in items.values():
        quantity = quantities[item.pk]
        balance_before = item.quantity_on_hand
        item.quantity_on_hand -= quantity
        item.save(update_fields=["quantity_on_hand", "updated_at"])
        with localcontext() as context:
            context.prec = 50
            line = StockIssueLine.objects.create(
                issue=issue, stock_item=item, quantity=quantity, unit_cost=item.average_unit_cost,
                line_value=quantity * item.average_unit_cost,
            )
        movement = StockMovement.objects.create(
            stock_item=item, movement_type=StockMovement.Type.ISSUE, direction=StockMovement.Direction.OUT,
            quantity=quantity, unit_cost=line.unit_cost, balance_after=item.quantity_on_hand,
            reference_type=StockMovement.ReferenceType.ISSUE_LINE, reference_id=line.pk,
            department=issue.department, cost_center=issue.cost_center, performed_by=request.user,
        )
        if item.reorder_level is not None and balance_before > item.reorder_level >= item.quantity_on_hand:
            if recipients is None:
                from shared_auth.grants import STORE_PERMISSION, users_with_permission

                recipients = list(users_with_permission(STORE_PERMISSION).distinct())
            notify_users(
                recipients, event=NotificationEvent.LOW_STOCK, title="Low stock",
                message=f"{item.item_name} has {item.quantity_on_hand} {item.unit} remaining.",
                related=item, deduplication_key=f"low-stock:{movement.pk}",
            )
    record_audit(action=AuditLog.Action.CREATE, module="stores", request=request, instance=issue,
                 details="Stock issued to department.", changes={"quantities": quantities})
    return issue


@transaction.atomic
def adjust_stock(request, data):
    item = data.get("stock_item")
    if item is None:
        catalogue = data.get("catalogue_item")
        item = stock_item_for(catalogue.pk, catalogue.name, catalogue.unit) if catalogue else stock_item_for(
            None, data["item_name"], data["unit"],
        )
    item = StockItem.objects.select_for_update().get(pk=item.pk)
    delta = data["quantity_delta"]
    if delta > 0:
        unit_cost = data["unit_cost"]
        increase_stock(item, delta, unit_cost)
    else:
        if item.quantity_on_hand + delta < 0:
            raise ValidationError({"quantity_delta": f"Only {item.quantity_on_hand} units are available."})
        unit_cost = item.average_unit_cost
        item.quantity_on_hand += delta
        item.save(update_fields=["quantity_on_hand", "updated_at"])

    movement = StockMovement.objects.create(
        stock_item=item, movement_type=StockMovement.Type.ADJUSTMENT,
        direction=StockMovement.Direction.IN if delta > 0 else StockMovement.Direction.OUT,
        quantity=abs(delta), unit_cost=unit_cost, balance_after=item.quantity_on_hand,
        reference_type=StockMovement.ReferenceType.ADJUSTMENT, reference_id=item.pk,
        performed_by=request.user, note=data["reason"],
    )
    record_audit(action=AuditLog.Action.CREATE, module="stores", request=request, instance=movement,
                 details="Adjusted stock balance.", changes={"quantity_delta": delta, "reason": data["reason"]})
    return movement
