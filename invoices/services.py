from decimal import Decimal, InvalidOperation

from django.db.models import Sum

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


def compute_match(invoice):
    """Return a JSON-safe match snapshot without changing invoices or receipts."""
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
