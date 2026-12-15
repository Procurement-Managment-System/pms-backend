import logging
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Case, IntegerField, Q, Sum, Value, When
from django.db.models.expressions import RawSQL
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from audit.models import AuditLog
from audit.services import record_audit

from configuration.models import RecordCodeSequence
from core.query_codes import padded_code
from configuration.services import get_setting
from deliveries.models import Delivery
from deliveries.services import record_delivery
from requisitions.models import PurchaseOrder, Requisition, RequisitionItem
from requisitions.orders import purchase_order_line_key
from requisitions.services import receive_requisition

from .models import DeliveryDiscrepancy, GoodsReceipt, GoodsReceiptLine
from .sage import enqueue_verified_receipt
from .stock import post_receipt_stock

logger = logging.getLogger(__name__)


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
    if purchase_order.requisition.request_type == Requisition.RequestType.SERVICES:
        return
    for line in purchase_order.lines:
        if line.get("item_type") == Requisition.RequestType.SERVICES:
            continue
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


def refresh_receiving_status(purchase_order):
    """Refresh the stored aggregate while the verification holds the PO row lock."""
    statuses = PurchaseOrder.ReceivingStatus
    if not purchase_order.goods_receipts.filter(status=GoodsReceipt.Status.VERIFIED).exists():
        receiving_status = statuses.NOT_RECEIVED
    elif all(line["outstanding_qty"] == 0 for line in po_line_progress(purchase_order)):
        receiving_status = statuses.RECEIVED
    else:
        receiving_status = statuses.PARTIALLY_RECEIVED
    if purchase_order.receiving_status != receiving_status:
        purchase_order.receiving_status = receiving_status
        purchase_order.save(update_fields=["receiving_status"])
    return receiving_status


def is_receivable_status(status):
    return status in ("DISPATCHED", "ACKNOWLEDGED", PurchaseOrder.ReceivingStatus.PARTIALLY_RECEIVED)


def is_receiving_eligible(purchase_order, progress):
    return is_receivable_status(purchase_order.status) and any(
        line["outstanding_qty"] > 0 for line in progress
    )


def receipt_line_values(purchase_order, delivery_type, lines, *, allow_fully_received=False):
    """Validate draft lines and assemble server-owned snapshot fields."""
    progress = {
        line["po_line_key"]["requisition_item"]: line
        for line in po_line_progress(purchase_order)
    }
    if not is_receivable_status(purchase_order.status) or (
        not allow_fully_received and not any(line["outstanding_qty"] for line in progress.values())
    ):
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


def _outstanding_lines_sql():
    """Per-PO SQL over the JSON order lines minus verified physical arrivals."""
    po = PurchaseOrder._meta.db_table
    receipt = GoodsReceipt._meta.db_table
    receipt_line = GoodsReceiptLine._meta.db_table
    received = (
        f"COALESCE((SELECT SUM(rl.received_qty) FROM {receipt_line} rl "
        f"JOIN {receipt} r ON r.id = rl.receipt_id "
        f"WHERE r.purchase_order_id = {po}.id AND r.status = %s "
        f"AND (rl.po_line_key ->> 'requisition_item') = (line ->> 'requisition_item')), 0)"
    )
    if connection.vendor == "mysql":
        return _outstanding_lines_mysql_sql(po, receipt, receipt_line)
    outstanding = f"GREATEST((line ->> 'quantity')::numeric - {received}, 0)"
    return (
        f"(SELECT COALESCE(SUM({outstanding}), 0) FROM jsonb_array_elements({po}.lines) AS line "
        "WHERE (line ->> 'item_type') IS DISTINCT FROM %s)"
    )


def _outstanding_lines_mysql_sql(po, receipt, receipt_line):
    """MySQL form of ``_outstanding_lines_sql`` (JSON_TABLE in place of jsonb)."""
    received = (
        f"COALESCE((SELECT SUM(rl.received_qty) FROM {receipt_line} rl "
        f"JOIN {receipt} r ON r.id = rl.receipt_id "
        f"WHERE r.purchase_order_id = {po}.id AND r.status = %s "
        "AND JSON_UNQUOTE(JSON_EXTRACT(rl.po_line_key, '$.requisition_item')) = line.requisition_item), 0)"
    )
    outstanding = f"GREATEST(line.quantity - {received}, 0)"
    return (
        f"(SELECT COALESCE(SUM({outstanding}), 0) FROM JSON_TABLE({po}.lines, '$[*]' COLUMNS ("
        "quantity DECIMAL(30, 10) PATH '$.quantity', "
        "requisition_item VARCHAR(255) PATH '$.requisition_item', "
        "item_type VARCHAR(255) PATH '$.item_type')) AS line "
        "WHERE NOT (line.item_type <=> %s))"
    )


def store_purchase_orders(manager, query=""):
    """List orders awaiting goods and acknowledged service orders shared with this manager.

    Goods orders follow ``is_receiving_eligible``: a receivable status (DISPATCHED,
    ACKNOWLEDGED or PARTIALLY_RECEIVED, never DISPUTED) and at least one line
    with an outstanding quantity after verified receipts.
    """
    statuses = PurchaseOrder.ReceivingStatus
    receivable = Q(disputed_at__isnull=True) & (
        Q(receiving_status=statuses.PARTIALLY_RECEIVED)
        | Q(receiving_status=statuses.NOT_RECEIVED) & (
            Q(acknowledged_at__isnull=False) | Q(delivery_status=PurchaseOrder.DeliveryStatus.SENT)
        )
    )
    service_order = Q(requisition__request_type=Requisition.RequestType.SERVICES)
    shared_services = service_order & Q(
        acknowledged_at__isnull=False,
        receiving_status=statuses.NOT_RECEIVED,
        delivery_status=PurchaseOrder.DeliveryStatus.SENT,
        distribution_recipient_ids__contains=[manager.pk],
    )
    orders = PurchaseOrder.objects.filter(receivable, dispatched_at__isnull=False).annotate(
        outstanding_qty=Case(
            When(service_order, then=Value(0)),
            default=RawSQL(_outstanding_lines_sql(), (
                GoodsReceipt.Status.VERIFIED, Requisition.RequestType.SERVICES,
            )),
            output_field=IntegerField(),
        ),
    ).filter((~service_order & Q(outstanding_qty__gt=0)) | shared_services)
    query = query.strip()
    if query:
        orders = orders.annotate(
            reference_code=padded_code("PO-", "pk", 6),
            requisition_code=padded_code("REQ-", "requisition_id", 4),
        ).filter(
            Q(reference_code__icontains=query)
            | Q(supplier_name__icontains=query)
            | Q(requisition_code__icontains=query)
            | Q(department_name__icontains=query)
        )
    return orders.order_by("-generated_at", "-pk")


def purchase_order_matches(order, query):
    return any(query in value.casefold() for value in (
        order.reference, order.supplier_name, f"REQ-{order.requisition_id:04d}", order.department_name,
    ))


class ReceiptVerificationConflict(APIException):
    status_code = 409
    default_detail = "The purchase order status does not allow receiving goods."


def lock_receipt_with_order(receipt_id):
    """All receipt actions that lock both records acquire the PO lock first."""
    order_id = get_object_or_404(GoodsReceipt.objects.only("purchase_order"), pk=receipt_id).purchase_order_id
    order = PurchaseOrder.objects.select_for_update().get(pk=order_id)
    return order, get_object_or_404(GoodsReceipt.objects.select_for_update(), pk=receipt_id)


def record_delivery_for_received_po(purchase_order, actor, *, delivered_at=None):
    """Link a completed PO to the requester delivery workflow in a savepoint."""
    try:
        with transaction.atomic():
            order = PurchaseOrder.objects.select_for_update().get(pk=purchase_order.pk)
            if order.receiving_status != PurchaseOrder.ReceivingStatus.RECEIVED:
                return False, False, "The purchase order still has outstanding quantities."

            requisition = Requisition.objects.select_for_update().get(pk=order.requisition_id)
            if requisition.request_type == Requisition.RequestType.MIXED:
                from contracts.models import Contract

                if not Contract.objects.filter(requisition=requisition, status=Contract.Status.CLOSED).exists():
                    return False, False, "Goods are received. The service contract must close before recording delivery."
            if Delivery.objects.filter(requisition=requisition).exists():
                return False, False, "A delivery has already been recorded for this requisition."
            if requisition.status in (
                Requisition.Status.DELIVERED, Requisition.Status.VERIFIED, Requisition.Status.DISPUTED,
            ):
                return False, False, f"The requisition is already {requisition.status}."

            transitioned = requisition.status != Requisition.Status.RECEIVED
            if transitioned:
                if requisition.status != Requisition.Status.APPROVED:
                    return False, False, f"Requisition status {requisition.status} does not allow receiving."
                receive_requisition(requisition, notify_requester=False)

            grns = order.goods_receipts.filter(status=GoodsReceipt.Status.VERIFIED).order_by("pk")
            notes = "Goods receipts: " + ", ".join(grns.values_list("number", flat=True))
            record_delivery(requisition, recorded_by=actor, delivered_at=delivered_at, notes=notes)
    except (DjangoValidationError, ValidationError) as exc:
        return False, False, f"The delivery service rejected the requisition: {exc}"
    except IntegrityError:
        return False, False, "The delivery could not be recorded because of a database constraint."
    except Exception:
        logger.exception("Could not record delivery for purchase order %s", purchase_order.pk)
        return False, False, "An unexpected error prevented delivery recording."
    return True, transitioned, "Recorded the requisition delivery."


@transaction.atomic
def verify_receipt(receipt_id, request):
    order, receipt = lock_receipt_with_order(receipt_id)
    if receipt.status == GoodsReceipt.Status.VERIFIED:
        prior = AuditLog.objects.filter(
            module="stores", object_type="stores.GoodsReceipt", object_id=str(receipt.pk),
            action=AuditLog.Action.UPDATE, details=f"Verified goods receipt {receipt.number}.",
        ).first()
        changes = prior.changes if prior else {}
        receipt.delivery_recorded = changes.get("delivery_recorded", False)
        receipt.requisition_transitioned = changes.get("requisition_transitioned", False)
        receipt.delivery_reason = changes.get("delivery_reason", "Delivery outcome was not recorded for this verification.")
        return receipt, True
    if not is_receivable_status(order.status):
        raise ReceiptVerificationConflict(f"Purchase order status {order.status} does not allow receiving goods.")

    lines = list(receipt.lines.all())
    validated_lines = receipt_line_values(order, receipt.delivery_type, [
        {
            "po_line_key": line.po_line_key,
            "received_qty": line.received_qty,
            "accepted_qty": line.accepted_qty,
            "rejected_qty": line.rejected_qty,
        }
        for line in lines
    ], allow_fully_received=True)
    coverage = dict(
        receipt.discrepancies.filter(type=DeliveryDiscrepancy.Type.OVER_DELIVERED)
        .exclude(line=None).order_by().values("line_id")
        .annotate(total=Sum("quantity")).values_list("line_id", "total")
    )
    missing = []
    for line, validated in zip(lines, validated_lines):
        line.previously_received_qty = validated["previously_received_qty"]
        outstanding = max(validated["ordered_qty"] - line.previously_received_qty, 0)
        excess = max(line.received_qty - outstanding, 0)
        if excess > coverage.get(line.pk, 0):
            missing.append({
                "line": line.pk, "excess": excess,
                "missing_excess": excess - coverage.get(line.pk, 0),
            })
    if missing:
        raise ValidationError({"over_delivery": missing})

    GoodsReceiptLine.objects.bulk_update(lines, ["previously_received_qty"])
    receipt.status = GoodsReceipt.Status.VERIFIED
    receipt.verified_by = request.user
    receipt.verified_at = timezone.now()
    receipt.save(update_fields=["status", "verified_by", "verified_at", "updated_at"])
    refresh_receiving_status(order)
    post_receipt_stock(order, receipt, lines)
    sage_record = enqueue_verified_receipt(receipt)
    (
        receipt.delivery_recorded, receipt.requisition_transitioned, receipt.delivery_reason,
    ) = record_delivery_for_received_po(order, receipt.verified_by, delivered_at=receipt.verified_at)
    record_audit(
        action=AuditLog.Action.UPDATE, module="stores", request=request, instance=receipt,
        details=f"Verified goods receipt {receipt.number}.",
        changes={
            "delivery_recorded": receipt.delivery_recorded,
            "requisition_transitioned": receipt.requisition_transitioned,
            "delivery_reason": receipt.delivery_reason,
            "sage_sync_record": sage_record.pk,
            "lines": [
                {
                    "id": line.pk, "received_qty": line.received_qty, "accepted_qty": line.accepted_qty,
                    "rejected_qty": line.rejected_qty, "previously_received_qty": int(line.previously_received_qty),
                }
                for line in lines
            ],
        },
    )
    return receipt, False


VENDOR_SCORE_CRITERIA = ("delivery_timeliness", "quality", "quantity_accuracy", "documentation")


def calculate_vendor_overall(scores):
    weights = {}
    for criterion in VENDOR_SCORE_CRITERIA:
        try:
            weight = Decimal(get_setting(f"stores.vendor_score.weight.{criterion}", default=1))
        except (InvalidOperation, ValueError, TypeError):
            weight = Decimal(1)
        weights[criterion] = weight if weight.is_finite() and weight > 0 else Decimal(0)
    if not any(weights.values()):
        weights = dict.fromkeys(VENDOR_SCORE_CRITERIA, Decimal(1))
    value = sum(scores[key] * weight for key, weight in weights.items()) / sum(weights.values())
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
