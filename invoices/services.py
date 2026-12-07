from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from audit.services import record_audit
from notifications.models import NotificationEvent
from notifications.services import notify_user
from requisitions.models import PurchaseOrder

from configuration.services import get_setting

from .models import SupplierInvoice


TOLERANCE_SETTING = "invoices.match_tolerance_percent"
DEFAULT_TOLERANCE = Decimal("2.0")
ZERO = Decimal("0.00")


def _match_tolerance():
    try:
        value = Decimal(str(get_setting(TOLERANCE_SETTING, DEFAULT_TOLERANCE)))
    except (InvalidOperation, TypeError, ValueError):
        return ZERO
    return max(value, ZERO) if value.is_finite() else ZERO


def _money(value):
    return format(value, ".2f")


def purchase_order_values(order):
    """Value ordered and accepted units at the unit prices on the PO snapshot."""
    from stores.models import GoodsReceipt, GoodsReceiptLine

    prices = {}
    ordered_total = ZERO
    ordered_errors = []
    for index, line in enumerate(order.lines, start=1):
        try:
            item_id = line["requisition_item"]
            quantity = line["quantity"]
            price = Decimal(str(line["unit_price"]))
            if (
                type(item_id) is not int or item_id <= 0 or item_id in prices
                or type(quantity) is not int or quantity <= 0
                or not price.is_finite() or not ZERO < price < Decimal("1000000000000")
                or price != price.quantize(Decimal("0.01"))
            ):
                raise ValueError
        except (InvalidOperation, KeyError, TypeError, ValueError):
            ordered_errors.append(f"PO line {index} has an invalid key, quantity, or unit price.")
            continue
        prices[item_id] = price
        ordered_total += quantity * price

    receipts = order.goods_receipts.filter(status=GoodsReceipt.Status.VERIFIED)
    has_receipt = receipts.exists()
    received_value = ZERO
    received_errors = []
    accepted = (
        GoodsReceiptLine.objects.filter(receipt__in=receipts, accepted_qty__gt=0)
        .order_by().values("po_line_key").annotate(quantity=Sum("accepted_qty"))
        .order_by("po_line_key")
    )
    for row in accepted:
        key = row["po_line_key"]
        item_id = key.get("requisition_item") if isinstance(key, dict) else None
        if type(item_id) is not int or item_id not in prices:
            received_errors.append("A verified receipt line has no valid priced PO line.")
            continue
        received_value += row["quantity"] * prices[item_id]

    return ordered_total, received_value, has_receipt, ordered_errors, received_errors


def compute_service_match(invoice):
    contract = invoice.contract
    confirmed = contract.milestones.filter(
        completed_at__isnull=False, evidence__status="APPROVED",
    ).distinct().aggregate(total=Sum("amount", default=ZERO))["total"]
    other = contract.invoices.exclude(status=SupplierInvoice.Status.REJECTED)
    if invoice.pk:
        other = other.exclude(pk=invoice.pk)
    invoiced = other.aggregate(total=Sum("amount", default=ZERO))["total"]
    amount = Decimal(invoice.amount)
    value = Decimal(contract.value)
    attempted = invoiced + amount
    checks = [
        {"code": "SUPPLIER_AND_CURRENCY",
         "passed": invoice.supplier_id == contract.supplier_id and invoice.currency == contract.currency},
        {"code": "WITHIN_CONFIRMED_MILESTONES", "passed": attempted <= min(confirmed, value)},
    ]
    failures = [check["code"] for check in checks if not check["passed"]]
    return {
        "match_status": SupplierInvoice.MatchStatus.MISMATCH if failures else SupplierInvoice.MatchStatus.MATCHED,
        "checks": checks, "failing_codes": failures, "confirmed_milestone_total": _money(confirmed),
        "ordered_total": _money(value), "received_value": _money(confirmed),
        "invoiced_total": _money(invoiced), "this_invoice": _money(amount),
        "remaining_receivable": _money(max(confirmed - attempted, ZERO)), "tolerance_percent": "0",
    }


def compute_match(invoice):
    """Return a JSON-safe match snapshot without changing invoices or receipts."""
    if invoice.contract_id:
        return compute_service_match(invoice)
    order = invoice.purchase_order
    ordered, received, has_receipt, ordered_errors, received_errors = purchase_order_values(order)
    other_invoices = order.invoices.exclude(status=SupplierInvoice.Status.REJECTED)
    if invoice.pk is not None:
        other_invoices = other_invoices.exclude(pk=invoice.pk)
    invoiced = other_invoices.aggregate(total=Sum("amount", default=ZERO))["total"]
    amount = Decimal(invoice.amount)
    attempted = invoiced + amount
    tolerance = _match_tolerance()
    multiplier = 1 + tolerance / 100
    ordered_limit = ordered * multiplier
    received_limit = received * multiplier
    checks = [
        {
            "code": "SUPPLIER_AND_CURRENCY",
            "passed": invoice.supplier_id == order.supplier_id and invoice.currency == order.currency,
            "invoice_supplier": invoice.supplier_id,
            "order_supplier": order.supplier_id,
            "invoice_currency": invoice.currency,
            "order_currency": order.currency,
        },
        {
            "code": "GOODS_RECEIVED",
            "passed": has_receipt,
            "verified_receipt_exists": has_receipt,
        },
        {
            "code": "WITHIN_ORDERED_TOTAL",
            "passed": not ordered_errors and attempted <= ordered_limit,
            "ordered_total": _money(ordered),
            "invoice_total": _money(attempted),
            "limit": format(ordered_limit, "f"),
            "reasons": ordered_errors,
        },
        {
            "code": "WITHIN_RECEIVED_VALUE",
            "passed": not received_errors and attempted <= received_limit,
            "received_value": _money(received),
            "invoice_total": _money(attempted),
            "limit": format(received_limit, "f"),
            "reasons": received_errors,
        },
    ]
    failing_codes = [check["code"] for check in checks if not check["passed"]]
    return {
        "match_status": SupplierInvoice.MatchStatus.MISMATCH if failing_codes else SupplierInvoice.MatchStatus.MATCHED,
        "checks": checks,
        "failing_codes": failing_codes,
        "tolerance_percent": format(tolerance, "f"),
        "ordered_total": _money(ordered),
        "received_value": _money(received),
        "invoiced_total": _money(invoiced),
        "this_invoice": _money(amount),
        "remaining_receivable": _money(max(received - attempted, ZERO)),
    }


def record_invoice(data, *, request):
    """Record the matched snapshot and private document as one logical operation."""
    from django.db import IntegrityError

    from core.record_codes import reserve_record_code

    from .models import DUPLICATE_INVOICE_MESSAGE

    storage = SupplierInvoice._meta.get_field("document").storage
    saved_name = None
    try:
        with transaction.atomic():
            contract = None
            order = None
            if data.get("contract"):
                from contracts.models import Contract

                contract = Contract.objects.select_for_update().get(pk=data["contract"].pk)
                if not contract.requisition_id or contract.kind != "SERVICES" or contract.status not in (Contract.Status.APPROVED, Contract.Status.CLOSED):
                    raise ValidationError({"contract": "Use an approved services contract linked to a requisition."})
            else:
                order = PurchaseOrder.objects.select_for_update().get(pk=data["purchase_order"].pk)
                if order.requisition.request_type == "services":
                    raise ValidationError({"contract": "Record the invoice against the service contract and its milestones."})
                if order.delivery_status != PurchaseOrder.DeliveryStatus.SENT:
                    raise ValidationError({"purchase_order": "Dispatch the purchase order before recording an invoice."})
            source = contract or order
            if data.get("currency", source.currency) != source.currency:
                raise ValidationError({"currency": "Use the invoice source currency."})
            number = data["invoice_number"]
            if SupplierInvoice.objects.filter(supplier_id=source.supplier_id, invoice_number=number).exclude(
                status=SupplierInvoice.Status.REJECTED,
            ).exists():
                raise ValidationError({"invoice_number": DUPLICATE_INVOICE_MESSAGE})
            invoice = SupplierInvoice(
                number=reserve_record_code("invoice"), invoice_number=number, purchase_order=order, contract=contract,
                requisition_id=source.requisition_id, supplier_id=source.supplier_id, currency=source.currency,
                invoice_date=data["invoice_date"], due_date=data.get("due_date"),
                amount=data["amount"], tax_amount=data.get("tax_amount"), recorded_by=request.user,
            )
            match = compute_match(invoice)
            invoice.match_status = match["match_status"]
            invoice.match_details = match
            document = data["document"]
            invoice.document.name = invoice.document.field.generate_filename(invoice, document.name)
            invoice.save(force_insert=True)
            saved_name = invoice.document.name
            saved_name = storage.save(saved_name, document)
            if saved_name != invoice.document.name:
                invoice.document.name = saved_name
                invoice.save(update_fields=["document"])
            record_audit(
                module="finance", action="create", request=request, instance=invoice,
                details="Supplier invoice recorded.",
                changes={"match_status": invoice.match_status, "purchase_order": invoice.purchase_order_id, "contract": invoice.contract_id},
            )
            return invoice
    except Exception as error:
        if saved_name is not None:
            storage.delete(saved_name)
        if isinstance(error, IntegrityError) and getattr(
            getattr(error.__cause__, "diag", None), "constraint_name", "",
        ) == "invoice_unique_active_supplier_number":
            raise ValidationError({"invoice_number": DUPLICATE_INVOICE_MESSAGE}) from error
        raise


class InvoiceConflict(APIException):
    status_code = 409
    default_detail = "This invoice has already been decided."


def _lock_open_invoice(pk):
    reference = get_object_or_404(SupplierInvoice.objects.only("purchase_order_id", "contract_id"), pk=pk)
    if reference.contract_id:
        from contracts.models import Contract

        Contract.objects.select_for_update().get(pk=reference.contract_id)
    else:
        PurchaseOrder.objects.select_for_update().get(pk=reference.purchase_order_id)
    invoice = get_object_or_404(SupplierInvoice.objects.select_for_update(), pk=pk)
    if invoice.status not in (SupplierInvoice.Status.RECORDED, SupplierInvoice.Status.ON_HOLD):
        raise InvoiceConflict()
    return invoice


def _refresh_match(invoice):
    invoice.match_details = compute_match(invoice)
    invoice.match_status = invoice.match_details["match_status"]


@transaction.atomic
def recheck_invoice(pk, *, request):
    invoice = _lock_open_invoice(pk)
    previous = invoice.match_status
    _refresh_match(invoice)
    invoice.save(update_fields=["match_status", "match_details", "updated_at"])
    record_audit(
        module="finance", action="update", request=request, instance=invoice,
        details="Supplier invoice match rechecked.",
        changes={"match_status": {"from": previous, "to": invoice.match_status}},
    )
    return invoice


@transaction.atomic
def decide_invoice(pk, status, *, reason, request):
    invoice = _lock_open_invoice(pk)
    previous = invoice.status
    if status == SupplierInvoice.Status.VERIFIED:
        if get_setting("invoices.enforce_separation_of_duties", True) and request.user.pk == invoice.recorded_by_id:
            raise PermissionDenied("An independent Finance user must verify this invoice.")
        _refresh_match(invoice)
        if invoice.match_status == SupplierInvoice.MatchStatus.MISMATCH:
            if len(reason) < 10:
                raise ValidationError({"override_reason": "Enter at least 10 characters to override a mismatch."})
        else:
            reason = ""
    invoice.status = status
    invoice.decided_by = request.user
    invoice.decided_at = timezone.now()
    invoice.decision_reason = reason
    invoice.save(update_fields=[
        "status", "decided_by", "decided_at", "decision_reason",
        "match_details", "match_status", "updated_at",
    ])
    record_audit(
        module="finance", action="update", request=request, instance=invoice,
        details=f"Supplier invoice {invoice.get_status_display().lower()}.",
        changes={
            "status": {"from": previous, "to": status},
            "match_status": invoice.match_status,
            "decision_reason": reason,
        },
    )
    if invoice.recorded_by_id != request.user.pk:
        notify_user(
            invoice.recorded_by, event=NotificationEvent.INVOICE_DECISION,
            title=f"Invoice {invoice.get_status_display().lower()}",
            message=f"{invoice.number} was marked {invoice.get_status_display().lower()}. {reason}".strip(),
            related=invoice,
        )
    return invoice


def payment_invoice_check(requisition_id, paid_total_after):
    order = PurchaseOrder.objects.filter(requisition_id=requisition_id).first()
    verified_total = ZERO
    verified = SupplierInvoice.objects.filter(requisition_id=requisition_id, status=SupplierInvoice.Status.VERIFIED)
    if order is None and not verified.filter(contract__isnull=False).exists():
        status = "NO_PURCHASE_ORDER"
    else:
        verified_total = verified.aggregate(
            total=Sum("amount", default=ZERO),
        )["total"]
        if verified_total == ZERO:
            status = "NO_VERIFIED_INVOICE"
        elif paid_total_after > verified_total:
            status = "EXCEEDS_VERIFIED_INVOICES"
        else:
            status = "OK"
    return {
        "verified_invoice_total": _money(verified_total),
        "paid_total_after": _money(paid_total_after),
        "status": status,
    }


def purchase_order_payment_readiness(order):
    ordered, received, _, ordered_errors, received_errors = purchase_order_values(order)
    invoices = list(order.invoices.all())
    recorded = sum((invoice.amount for invoice in invoices if invoice.status != SupplierInvoice.Status.REJECTED), ZERO)
    verified = sum((invoice.amount for invoice in invoices if invoice.status == SupplierInvoice.Status.VERIFIED), ZERO)
    paid = order.requisition.payments.aggregate(total=Sum("amount", default=ZERO))["total"]
    return {
        "ordered_total": _money(ordered),
        "received_value": _money(received),
        "invoiced_total_recorded": _money(recorded),
        "invoiced_total_verified": _money(verified),
        "paid_total": _money(paid),
        "remaining_payable": _money(max(verified - paid, ZERO)),
        "invoices": invoices,
        "receiving_status": order.receiving_status,
        "valuation_warnings": ordered_errors + received_errors,
    }
