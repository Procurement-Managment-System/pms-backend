from collections import defaultdict

from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from configuration.models import RecordCodeSequence
from requisitions.models import RequisitionItem
from requisitions.orders import purchase_order_line_key

from .models import GoodsReceipt, GoodsReceiptLine


def verified_receipt_totals(order_ids):
    rows = (
        GoodsReceiptLine.objects.filter(
            receipt__purchase_order_id__in=order_ids,
            receipt__status=GoodsReceipt.Status.VERIFIED,
        )
        .order_by()
        .values("receipt__purchase_order_id", "po_line_key")
        .annotate(quantity=Sum("received_qty"))
    )
    totals = defaultdict(dict)
    for row in rows:
        totals[row["receipt__purchase_order_id"]][row["po_line_key"]["requisition_item"]] = row["quantity"]
    return totals


def po_line_progress(purchase_order, received_quantities=None):
    """Count physical arrivals, including rejected quantities, from verified receipts."""
    if received_quantities is None:
        received_quantities = verified_receipt_totals([purchase_order.pk])[purchase_order.pk]
    for line in purchase_order.lines:
        item_id = line["requisition_item"]
        received = received_quantities.get(item_id, 0)
        ordered = line["quantity"]
        outstanding = ordered - received
        yield {
            "po_line_key": purchase_order_line_key(item_id),
            "item_name": line["name"],
            "unit": line["unit"],
            "ordered_qty": ordered,
            "received_qty": received,
            "outstanding_qty": max(outstanding, 0),
            "raw_outstanding_qty": outstanding,
        }


def is_receiving_eligible(purchase_order, progress):
    return purchase_order.status in ("DISPATCHED", "ACKNOWLEDGED") and any(
        line["outstanding_qty"] > 0 for line in progress
    )


def receipt_line_values(purchase_order, delivery_type, lines):
    """Validate draft lines and assemble server-owned snapshot fields."""
    progress = {
        line["po_line_key"]["requisition_item"]: line
        for line in po_line_progress(purchase_order)
    }
    if not is_receiving_eligible(purchase_order, progress.values()):
        messages = {
            "GENERATED": "This purchase order has not been dispatched.",
            "DISPUTED": "This purchase order is disputed.",
        }
        raise ValidationError({
            "purchase_order": messages.get(purchase_order.status, "This purchase order is fully received."),
        })

    catalogue_items = dict(
        RequisitionItem.objects.filter(
            requisition_id=purchase_order.requisition_id, pk__in=progress,
        ).values_list("pk", "catalogue_item_id")
    )
    quantities = {}
    result = []
    for index, line in enumerate(lines, start=1):
        item_id = line["po_line_key"]["requisition_item"]
        if item_id not in progress:
            raise ValidationError({"lines": f"Line {index}: po_line_key does not exist on this purchase order."})
        if item_id in quantities:
            raise ValidationError({"lines": f"Line {index}: duplicate po_line_key."})
        received = line["received_qty"]
        if line["accepted_qty"] + line["rejected_qty"] != received:
            raise ValidationError({"lines": f"Line {index}: accepted_qty plus rejected_qty must equal received_qty."})

        quantities[item_id] = received
        snapshot = progress[item_id]
        result.append({
            **line,
            "catalogue_item_id": catalogue_items.get(item_id),
            "item_name": snapshot["item_name"],
            "unit": snapshot["unit"],
            "ordered_qty": snapshot["ordered_qty"],
            "previously_received_qty": snapshot["received_qty"],
        })

    if not any(quantities.values()):
        raise ValidationError({"lines": "At least one line must have a positive received quantity."})
    if delivery_type == GoodsReceipt.DeliveryType.FULL and any(
        quantities.get(item_id, 0) < line["outstanding_qty"]
        for item_id, line in progress.items()
    ):
        raise ValidationError({"delivery_type": "FULL requires all purchase order lines to be fully received."})
    return result


def next_grn_number():
    """Reserve a number within the transaction that writes the draft."""
    RecordCodeSequence.objects.get_or_create(prefix="GRN")
    counter = RecordCodeSequence.objects.select_for_update().get(prefix="GRN")
    counter.value += 1
    counter.save(update_fields=["value"])
    return f"GRN-{counter.value:04d}"


def purchase_order_matches(order, query):
    return any(query in value.casefold() for value in (
        order.reference, order.supplier_name, f"REQ-{order.requisition_id:04d}", order.department_name,
    ))
