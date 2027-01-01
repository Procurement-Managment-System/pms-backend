"""Generate immutable goods orders and dispatch their saved commercial details."""

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from rest_framework.exceptions import PermissionDenied, ValidationError

from audit.models import AuditLog
from audit.services import record_audit
from configuration.services import format_kampala_datetime, organisation_today
from core.email import email_transport_configured, procurement_email
from core.permissions import CanAccessProcurement, is_cfo
from notifications.services import notify_user, notify_users
from suppliers.models import Supplier

from .models import Award, BidEvaluation, ConflictOfInterestDeclaration, PurchaseOrder, Requisition, SingleSourcePurchase, SupplierQuote


def _check_order_access(request, requisition, *, allow_cfo=False):
    from .catalogue_workflow import validate_fulfilment
    validate_fulfilment(requisition)
    if not CanAccessProcurement().has_permission(request, None) and not (allow_cfo and is_cfo(request.user)):
        raise PermissionDenied("Procurement access is required.")
    if requisition.requester_id == request.user.pk:
        raise PermissionDenied("You cannot place an order for your own request.")
    if (requisition.status != Requisition.Status.APPROVED or requisition.is_archived
            or not requisition.request_type):
        raise ValidationError({"requisition": "An approved, unarchived requisition is required."})
    if ConflictOfInterestDeclaration.objects.filter(
        requisition=requisition, declared_by=request.user,
        status__in=[ConflictOfInterestDeclaration.Declaration.DECLARED, ConflictOfInterestDeclaration.Declaration.RECUSED],
    ).exists():
        raise PermissionDenied("A declared conflict of interest prevents placing this order.")


def purchase_order_line_key(requisition_item):
    """Stable goods-receipt key shared by PO lines and later receipt lines."""
    item_id = getattr(requisition_item, "pk", requisition_item)
    return {"requisition_item": int(item_id)}


def purchase_order_solicitation(requisition):
    link = requisition.sourcing_document_links.select_related("solicitation").first()
    return link.solicitation if link else requisition.solicitations.first()


def finalized_purchase_order_award(solicitation):
    if solicitation is None or solicitation.effective_status != "CLOSED":
        return None
    # A split committee ("review") is settled by the CFO's finalized award, so it counts like "award".
    if solicitation.invitation_mode != solicitation.InvitationMode.DIRECT and not BidEvaluation.objects.filter(
        requisition_id=solicitation.requisition_id,
        recommendation__in=[BidEvaluation.Recommendation.AWARD, BidEvaluation.Recommendation.REVIEW],
    ).exists():
        return None
    return Award.objects.filter(
        requisition_id=solicitation.requisition_id, solicitation=solicitation, status=Award.Status.FINALIZED,
        winning_quote__status=SupplierQuote.Status.AWARDED,
        winning_quote__invitation__solicitation=solicitation,
    ).select_related("winning_quote__invitation").first()


def chosen_document(requisition):
    """The one document the finalized award leads to, or '' for older awards."""
    award = Award.objects.filter(requisition=requisition, status=Award.Status.FINALIZED).exclude(
        next_document="").order_by("-pk").values_list("next_document", flat=True).first()
    return award or ""


def allowed_documents(requisition):
    return [Award.NextDocument.PURCHASE_ORDER, Award.NextDocument.CONTRACT]


def default_document(requisition):
    if requisition.request_type == Requisition.RequestType.SERVICES:
        return Award.NextDocument.CONTRACT
    if requisition.request_type == Requisition.RequestType.GOODS:
        return Award.NextDocument.PURCHASE_ORDER
    return ""


def purchase_order_items(requisition, items):
    chosen = chosen_document(requisition)
    if chosen == Award.NextDocument.CONTRACT:
        raise ValidationError({"requisition": "This award goes to a contract, not a purchase order."})
    if chosen == Award.NextDocument.PURCHASE_ORDER:
        return items
    if requisition.request_type == Requisition.RequestType.MIXED:
        return [item for item in items if item.item_type == Requisition.RequestType.GOODS]
    return items


def uses_requisition_quote_subtotal(requisition, solicitation):
    return requisition.request_type == Requisition.RequestType.MIXED or is_grouped_purchase_order(solicitation)


def is_grouped_purchase_order(solicitation):
    return (
        len((solicitation.requirements or {}).get("lots", [])) > 1
        or solicitation.request_links.count() > 1
    )


def awarded_line_prices(requisition, solicitation, quote, items):
    """Match positional quote keys against the saved RFQ, then uniquely to PO items."""
    lots = (solicitation.requirements or {}).get("lots", [])
    offset = 0
    requested_items = []
    for lot in lots:
        if lot.get("requisition_id") == requisition.pk:
            requested_items = lot.get("items", [])
            break
        offset += len(lot.get("items", []))
    quoted_lines = {line.line_key: line for line in quote.lines.all()}
    if len(requested_items) != len(items):
        return {}

    prices = {}
    for index, requested in enumerate(requested_items, offset + 1):
        line = quoted_lines.get(f"item-{index}")
        if line is None or line.unit_price <= 0 or line.quantity != requested.get("quantity"):
            return {}
        matches = [
            item for item in items
            if item.quantity == line.quantity
            and (item.unit or "") == (requested.get("unit") or "")
            and (item.catalogue_item.name if item.catalogue_item_id else item.custom_name)
            == requested.get("name")
        ]
        if len(matches) != 1 or matches[0].pk in prices:
            return {}
        prices[matches[0].pk] = line.unit_price
    return prices


@transaction.atomic
def generate_purchase_order(data, request):
    data = dict(data)
    requisition = Requisition.objects.select_for_update().get(pk=data.pop("requisition").pk)
    _check_order_access(request, requisition)
    if PurchaseOrder.objects.filter(requisition=requisition).exists():
        raise ValidationError({"requisition": "A Purchase Order already exists for this request."})
    supplier = Supplier.objects.select_for_update().get(pk=data.pop("supplier").pk)
    if supplier.status != Supplier.Status.ACTIVE or not supplier.email.strip():
        raise ValidationError({"supplier": "Select an active supplier with an email address."})
    single_source = SingleSourcePurchase.objects.filter(requisition=requisition).first()
    if single_source and single_source.supplier_id != supplier.pk:
        raise ValidationError({"supplier": "The supplier must match the Single-Source decision."})
    quote = data.pop("quote", None)
    solicitation = purchase_order_solicitation(requisition)
    award_id = None
    if solicitation:
        if solicitation.effective_status != "CLOSED":
            raise ValidationError({"requisition": "Competitive sourcing must close before an order is generated."})
        award = finalized_purchase_order_award(solicitation)
        if award is None:
            raise ValidationError({"quote": "Finalize the winning award before placing the order."})
        if quote is None or quote.pk != award.winning_quote_id or quote.invitation.supplier_id != supplier.pk:
            raise ValidationError({"quote": "The quotation and supplier must match the finalized award."})
        award_id = award.pk
    elif quote is not None:
        raise ValidationError({"quote": "The quote must belong to this requisition's solicitation."})
    all_items = list(requisition.items.select_related("catalogue_item").order_by("pk"))
    items = purchase_order_items(requisition, all_items)
    if not items or any(item.quantity <= 0 for item in items):
        raise ValidationError({"requisition": "At least one positive-quantity order line is required."})
    overrides = data.pop("line_prices", [])
    prices = {item["requisition_item"]: item["unit_price"] for item in overrides}
    if len(prices) != len(overrides) or set(prices) - {item.pk for item in items}:
        raise ValidationError({"line_prices": "Each price must identify a distinct item on this requisition."})
    if data.pop("priced_items_only", False):
        if solicitation or single_source or not prices:
            raise ValidationError({"line_prices": "Select priced items on an unsourced request."})
        items = [item for item in items if item.pk in prices]
    scoped_quote = solicitation and uses_requisition_quote_subtotal(requisition, solicitation)
    if solicitation and quote is not None:
        award_prices = awarded_line_prices(requisition, solicitation, quote, all_items)
        quoted_prices = {item.pk: award_prices[item.pk] for item in items if item.pk in award_prices}
        if scoped_quote and not quoted_prices:
            raise ValidationError({"line_prices": "The winning quote must cover every item on this request."})
        if any(price != quoted_prices[item_id] for item_id, price in prices.items() if item_id in quoted_prices):
            raise ValidationError({"line_prices": "Unit prices must match the finalized winning quotation."})
        prices.update(quoted_prices)
    lines = []
    total = Decimal("0.00")
    for item in items:
        price = prices.get(item.pk, item.estimated_unit_cost)
        if price is None or price <= 0:
            raise ValidationError({"line_prices": f"Enter a positive price for {item.display_name}."})
        line_total = price * item.quantity
        total += line_total
        lines.append({
            **purchase_order_line_key(item),
            "name": item.catalogue_item.name if item.catalogue_item_id else item.custom_name,
            "item_code": item.catalogue_item.code if item.catalogue_item_id else "",
            "details": "\n".join(filter(None, [item.notes, item.catalogue_item.description if item.catalogue_item_id else item.custom_details])),
            "quantity": item.quantity, "unit": item.unit,
            "item_type": item.item_type or requisition.request_type, "unit_price": str(price), "total": str(line_total),
        })
    from .catalogue_workflow import validate_fulfilment
    validate_fulfilment(requisition, total, None if chosen_document(requisition) else (
        'goods' if any(item.item_type == 'goods' for item in items) else 'services'))
    from .award_budget import approved_amount
    approved = approved_amount(requisition)
    service_commitment = 0
    if requisition.request_type == Requisition.RequestType.MIXED:
        contract = getattr(requisition, "service_contract", None)
        if contract and contract.status in (contract.Status.APPROVED, contract.Status.CLOSED):
            service_commitment = contract.value
    if total + service_commitment > approved:
        raise ValidationError({"line_prices": "The order total exceeds the approved amount."})
    if quote is not None and not scoped_quote and total != quote.amount:
        raise ValidationError({"line_prices": "The order total must match the selected supplier quote."})
    if quote is not None:
        data["expected_delivery_date"] = quote.delivery_date or (
            organisation_today() + timedelta(days=quote.delivery_days)
            if quote.delivery_days is not None else None
        )
        quote_terms = "\n\n".join(value.strip() for value in (quote.payment_terms, quote.delivery_terms) if value.strip())
        if quote_terms:
            data["terms"] = quote_terms
    data.setdefault("delivery_address", (
        getattr(getattr(requisition.school, "physical_campus", None), "address", "")
        or getattr(requisition.school, "address", "")
        or requisition.school.name if requisition.school_id else "Greenhill Holdings Ltd, Kampala, Uganda"
    ))
    data.setdefault(
        "terms",
        "Your invoice and delivery note should be sent to the above address.\n"
        "Delivery time is between 8:00am and 4:00pm.\n"
        "Delivery time for fresh foods is between 6:00am and 9:00am.",
    )
    expected = data.get("expected_delivery_date")
    if expected and expected < organisation_today():
        raise ValidationError({"expected_delivery_date": "Delivery date cannot be in the past."})
    order = PurchaseOrder.objects.create(
        requisition=requisition, supplier=supplier, quote=quote, generated_by=request.user,
        award_id=award_id,
        supplier_name=supplier.name, supplier_email=supplier.email, supplier_address=supplier.address,
        requisition_title=requisition.title, department_name=requisition.department.name if requisition.department_id else "",
        lines=lines, total=total, **data,
    )
    record_audit(
        action=AuditLog.Action.CREATE, module="requisitions", request=request, instance=order,
        details=f"{order.reference} generated for requisition {requisition.pk}; total {total} UGX.",
    )
    notify_user(
        requisition.requester,
        title="Purchase Order generated",
        message=f"{order.reference} was generated for '{requisition.title}'.",
        related=order,
        deduplication_key=f"purchase-order-generated:{order.pk}",
    )
    return order


@transaction.atomic
def edit_purchase_order(order_id, data, request):
    order = PurchaseOrder.objects.select_for_update().select_related("requisition", "supplier").get(pk=order_id)
    requisition = Requisition.objects.select_for_update().get(pk=order.requisition_id)
    _check_order_access(request, requisition)
    if (order.receiving_status != PurchaseOrder.ReceivingStatus.NOT_RECEIVED
            or order.delivery_updates.filter(status="DELIVERED").exists()):
        raise ValidationError({"purchase_order": "A purchase order cannot be edited after goods have been received."})

    original = {
        "supplier_id": order.supplier_id,
        "lines": order.lines,
        "total": order.total,
        "delivery_address": order.delivery_address,
        "expected_delivery_date": order.expected_delivery_date,
        "terms": order.terms,
    }
    data = dict(data)
    overrides = data.pop("line_prices", None)
    supplier = data.pop("supplier", None)
    if supplier is not None:
        if order.quote_id and supplier.pk != order.quote.invitation.supplier_id:
            raise ValidationError({"supplier": "A quotation based order must remain with its quoted supplier."})
        if supplier.status != Supplier.Status.ACTIVE or not supplier.email.strip():
            raise ValidationError({"supplier": "Select an active supplier with an email address."})
        order.supplier = supplier
        order.supplier_name = supplier.name
        order.supplier_email = supplier.email
        order.supplier_address = supplier.address

    lines = [dict(line) for line in order.lines]
    if overrides is not None:
        prices = {row["requisition_item"]: row["unit_price"] for row in overrides}
        if len(prices) != len(overrides):
            raise ValidationError({"line_prices": "Each order line can only be priced once."})
        known = {line.get("requisition_item") for line in lines}
        if set(prices) - known:
            raise ValidationError({"line_prices": "Prices must identify lines on this purchase order."})
        for line in lines:
            if line.get("requisition_item") in prices:
                price = prices[line["requisition_item"]]
                line["unit_price"] = str(price)
                line["total"] = str(price * line["quantity"])
        order.lines = lines
        order.total = sum((Decimal(line["total"]) for line in lines), Decimal("0.00"))

    from .award_budget import approved_amount
    approved = approved_amount(requisition)
    service_commitment = 0
    if requisition.request_type == Requisition.RequestType.MIXED:
        contract = getattr(requisition, "service_contract", None)
        if contract and contract.status in (contract.Status.APPROVED, contract.Status.CLOSED):
            service_commitment = contract.value
    if order.total > approved or order.total + service_commitment > approved:
        raise ValidationError({"line_prices": "The order total exceeds the approved amount."})

    for field in ("delivery_address", "expected_delivery_date", "terms"):
        if field in data:
            setattr(order, field, data[field])
    if not order.delivery_address.strip() or not order.terms.strip():
        raise ValidationError({"terms": "Delivery address and purchase terms are required."})
    if (order.expected_delivery_date and order.expected_delivery_date != original["expected_delivery_date"]
            and order.expected_delivery_date < organisation_today()):
        raise ValidationError({"expected_delivery_date": "Delivery date cannot be in the past."})

    if all(getattr(order, field) == value for field, value in original.items()):
        return order

    # Any edit invalidates a document already sent; the updated PDF must be sent again.
    order.uploaded_document = None
    order.signed_document = None
    order.signing_state = "UNSIGNED"
    order.signed_by = None
    order.signed_at = None
    order.delivery_status = PurchaseOrder.DeliveryStatus.PENDING
    order.dispatched_at = None
    order.dispatched_by = None
    order.distribution_recipient_ids = []
    order.last_error = ""
    order.save(update_fields=[
        "supplier", "supplier_name", "supplier_email", "supplier_address", "lines", "total",
        "delivery_address", "expected_delivery_date", "terms", "uploaded_document", "signed_document",
        "signing_state", "signed_by", "signed_at", "delivery_status", "dispatched_at", "dispatched_by",
        "distribution_recipient_ids", "last_error",
    ])
    record_audit(action=AuditLog.Action.UPDATE, module="requisitions", request=request, instance=order, details="Purchase order edited before goods receipt.")
    return order


def purchase_order_document(order):
    """Render only saved values; escaping also applies to supplier-entered text."""
    rows = format_html_join("", "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>", (
        (line["name"], line["details"], line["quantity"], line["unit"], line["unit_price"], line["total"]) for line in order.lines
    ))
    return format_html(
        '<!doctype html><html><head><meta charset="utf-8"><title>{}</title></head><body>'
        '<h1>Purchase Order {}</h1><p>Issued: {}</p><h2>Supplier</h2><p>{}<br>{}<br>{}</p>'
        '<p>Request: {}<br>Department: {}</p><table><thead><tr><th>Goods</th><th>Description</th>'
        '<th>Quantity</th><th>Unit</th><th>Unit price (UGX)</th><th>Total (UGX)</th></tr></thead>'
        '<tbody>{}</tbody></table><p>Total: {} UGX</p><h2>Delivery address</h2><pre>{}</pre>'
        '<p>Expected delivery: {}</p><h2>Terms</h2><pre>{}</pre></body></html>',
        order.reference, order.reference, order.generated_at.isoformat(), order.supplier_name,
        order.supplier_email, order.supplier_address, order.requisition_title, order.department_name,
        rows, order.total, order.delivery_address, order.expected_delivery_date or "As agreed", order.terms,
    )


def purchase_order_copy_recipients(recipient_ids):
    users = get_user_model().objects.filter(is_active=True).exclude(email="")
    cfos = users.none()
    if not recipient_ids:
        return [], []
    from .purchase_order_signing import order_copy_users

    selected = users.filter(
        pk__in=recipient_ids,
    ).filter(pk__in=order_copy_users().values("pk")).distinct()
    valid_ids = set(selected.values_list("pk", flat=True))
    if valid_ids != set(recipient_ids):
        raise ValidationError({"recipients": "Choose active store or finance users with email addresses."})
    return list(selected), list(cfos)


@transaction.atomic
def dispatch_purchase_order(order, request, recipient_ids, *, cfo_signed=False):
    # Receipt verification may lock the same requisition to record delivery.
    order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
    requisition = Requisition.objects.select_for_update().get(pk=order.requisition_id)
    cfo_authorized = bool(
        cfo_signed and is_cfo(request.user)
        and order.signing_state == "SIGNED"
        and order.signed_by_id == request.user.pk
    )
    _check_order_access(request, requisition, allow_cfo=cfo_authorized)
    if order.delivery_status == PurchaseOrder.DeliveryStatus.SENT:
        return order
    if order.award_id and (
        order.signing_state != "SIGNED"
        or not order.signed_by_id
        or not is_cfo(order.signed_by)
    ):
        raise ValidationError({
            "signing_state": "Award-backed purchase orders must be signed by a CFO before dispatch.",
        })
    if not isinstance(recipient_ids, list) or any(not isinstance(value, int) or isinstance(value, bool) for value in recipient_ids):
        raise ValidationError({"recipients": "Choose valid internal copy recipients."})
    recipients, _ = purchase_order_copy_recipients(recipient_ids)
    if not Supplier.objects.filter(pk=order.supplier_id, status=Supplier.Status.ACTIVE).exists():
        raise ValidationError({"supplier": "The supplier is no longer active."})
    order.distribution_recipient_ids = sorted({user.pk for user in recipients})
    order.save(update_fields=["distribution_recipient_ids"])
    record_audit(action=AuditLog.Action.OTHER, module="requisitions", request=request, instance=order, details="Purchase Order dispatch requested.")
    transaction.on_commit(
        lambda: deliver_purchase_order(order.pk, request, cfo_signed=cfo_authorized),
        robust=True,
    )
    return order


@transaction.atomic
def deliver_purchase_order(order_id, request, *, cfo_signed=False):
    order = PurchaseOrder.objects.select_for_update(of=("self",)).select_related("requisition", "supplier").get(pk=order_id)
    if order.delivery_status == PurchaseOrder.DeliveryStatus.SENT:
        return
    order.delivery_attempts += 1
    order.last_error = ""
    delivery_configured = email_transport_configured()
    try:
        if not delivery_configured:
            raise ValueError("Email delivery is not configured.")
        cfo_authorized = bool(
            cfo_signed and is_cfo(request.user)
            and order.signing_state == "SIGNED"
            and order.signed_by_id == request.user.pk
        )
        _check_order_access(request, order.requisition, allow_cfo=cfo_authorized)
        if order.supplier.status != Supplier.Status.ACTIVE:
            raise ValueError("The supplier is no longer active.")
        selected, cfos = purchase_order_copy_recipients(order.distribution_recipient_ids)
        recipients = {user.pk: user for user in (*selected, *cfos)}
        copy_emails = list(dict.fromkeys(user.email for user in recipients.values()))
        from .award_emails import supplier_portal_url

        portal_url = supplier_portal_url()
        filename = f"{order.reference}.pdf"
        email = procurement_email(
            f"Purchase Order {order.reference}",
            f"Please fulfil the attached Purchase Order {order.reference} for {order.total} UGX according to its delivery terms.\n"
            f"Total: UGX {order.total:,.2f}\n"
            f"Expected delivery: {format_kampala_datetime(order.expected_delivery_date) if order.expected_delivery_date else 'As agreed'}\n"
            "Questions about this order: reply to this email.\n"
            f"To acknowledge or dispute this order, sign in to the supplier portal: {portal_url}",
            settings.DEFAULT_FROM_EMAIL, [order.supplier_email], bcc=copy_emails,
            branding={
                "title": "Purchase order",
                "reference": order.reference,
                "action_url": portal_url,
                "action_label": "Open supplier portal",
                "attachment_name": filename,
            },
        )
        from .purchase_order_pdf import purchase_order_pdf
        email.attach(filename, purchase_order_pdf(order), "application/pdf")
        if email.send(fail_silently=False) != 1:
            raise ValueError("Email backend did not accept the order.")
    except ValidationError as error:
        order.delivery_status = PurchaseOrder.DeliveryStatus.FAILED
        order.last_error = str(error.detail["recipients"]) if isinstance(error.detail, dict) and "recipients" in error.detail else "Dispatch failed; check order eligibility before retrying."
    except Exception:
        order.delivery_status = PurchaseOrder.DeliveryStatus.FAILED
        order.last_error = (
            "Dispatch failed; check email configuration and order eligibility before retrying."
            if delivery_configured
            else "Email delivery is not configured."
        )
    else:
        order.delivery_status = PurchaseOrder.DeliveryStatus.SENT
        order.dispatched_at = timezone.now()
        order.dispatched_by = request.user
        notify_user(
            order.requisition.requester, title="Purchase Order dispatched",
            message=f"{order.reference} was placed with {order.supplier_name}.",
            related=order.requisition, deduplication_key=f"purchase-order-dispatched:{order.pk}",
        )
        notify_users(recipients.values(), event="general", title="Purchase order sent", message=f"{order.reference} has been sent to {order.supplier_name}.", related=order)
    if cfo_signed:
        notify_user(
            order.generated_by,
            title=("Purchase order sent to supplier" if order.delivery_status == PurchaseOrder.DeliveryStatus.SENT
                   else "Purchase order supplier dispatch failed"),
            message=(f"{order.reference} was sent to {order.supplier_name}." if order.delivery_status == PurchaseOrder.DeliveryStatus.SENT
                     else f"{order.reference} could not be sent to {order.supplier_name}: {order.last_error}"),
            related=order,
        )
    order.save(update_fields=["delivery_attempts", "delivery_status", "last_error", "dispatched_at", "dispatched_by"])
    record_audit(action=AuditLog.Action.OTHER, module="requisitions", request=request, instance=order, details=f"Purchase Order supplier dispatch: {order.delivery_status}.")
