"""Competitive sourcing, supplier delivery and deadline enforcement."""

from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from configuration.services import format_kampala_datetime, get_setting
from core.email import email_transport_configured
from core.permissions import CanAccessProcurement
from notifications.services import notify_user
from suppliers.models import Supplier

from .models import Requisition, SingleSourcePurchase, Solicitation, SolicitationInvitation, SupplierQuote, SupplierQuoteLine, SupplierQuoteStatusChange, SolicitationRequisition, RequisitionAttachment


def send_mail(subject, message, from_email, recipient_list, fail_silently=False, attachments=()):
    email = EmailMessage(subject, message, from_email, recipient_list)
    for filename, content, mime in attachments:
        email.attach(filename, content, mime)
    return email.send(fail_silently=fail_silently)


def invitation_url(invitation):
    return f"{settings.FRONTEND_URL.rstrip('/')}?supplierInvitation={invitation.token}"


def ensure_responses_reviewable(solicitation):
    """Supplier responses stay sealed until the closing and opening times pass."""
    if solicitation.effective_status != "CLOSED" or (solicitation.opening_at and solicitation.opening_at > timezone.now()):
        raise PermissionDenied("Responses can be reviewed after the closing and opening times.")


def solicitation_requests(solicitation):
    linked = [link.requisition for link in solicitation.request_links.select_related("requisition__department").prefetch_related("requisition__items__catalogue_item", "requisition__attachments")]
    return linked or [solicitation.requisition]


def validate_policy(solicitation, requests):
    from .services import approval_request_total
    if not solicitation.procurement_rule_id:
        from configuration.models import ProcurementRule
        if (len(requests) > 1 or solicitation.kind not in ["RFQ", "RFP"]
                or ProcurementRule.objects.filter(is_active=True).exists()):
            raise ValidationError({"procurement_rule": "Select an active sourcing rule for this document."})
        return
    rule = solicitation.procurement_rule
    expected = {"RFQ": "rfq", "RFP": "rfp", "OPEN_TENDER": "open_tender", "RESTRICTED_TENDER": "restricted_tender", "DIRECT": "direct"}[solicitation.kind]
    if solicitation.prepared_quotation_id:
        items = [link.item for link in solicitation.prepared_quotation.item_links.select_related("item")]
        if not items or any(item.quantity <= 0 or item.estimated_unit_cost is None or item.estimated_unit_cost <= 0 for item in items):
            raise ValidationError({"items": "Every selected item needs a positive quantity and estimated cost."})
        total = sum((item.quantity * item.estimated_unit_cost for item in items), Decimal("0.00"))
    else:
        total = sum(approval_request_total(r) for r in requests)
    if not rule.is_active or rule.procurement_method != expected or rule.currency != "UGX" or total < rule.min_amount or (rule.max_amount is not None and total > rule.max_amount):
        raise ValidationError({"procurement_rule": "The selected route must match an active UGX policy for the combined value of all selected requests."})
    if rule.requires_rfq and solicitation.kind != "RFQ" and not (solicitation.prepared_quotation_id and solicitation.prepared_quotation.content.get("kind", "RFQ") == "RFQ"):
        raise ValidationError({"procurement_rule": "This sourcing rule requires an RFQ."})
    if rule.requires_board_approval and any(not r.reviews.filter(decision="approved", level__role__iregex=r"board|committee").exists() for r in requests):
        raise ValidationError({"procurement_rule": "Record the required board approval for every selected request before publishing."})


def validate_quote_minimum(solicitation):
    """Apply the selected rule to actual supplier responses before award."""
    if not solicitation.procurement_rule_id:
        return
    minimum = solicitation.procurement_rule.minimum_quotes
    received = SupplierQuote.objects.filter(invitation__solicitation=solicitation).values('invitation__supplier_id').distinct().count()
    if received < minimum:
        raise ValidationError({"quotes": f"At least {minimum} supplier quotations are required; {received} received."})


def _check_procurement(request, requisition, prepared_quotation=None):
    if not CanAccessProcurement().has_permission(request, None):
        raise PermissionDenied("Procurement access is required.")
    if requisition.requester_id == request.user.pk:
        raise PermissionDenied("You cannot process your own procurement request.")
    if requisition.status != Requisition.Status.APPROVED or requisition.is_archived:
        raise ValidationError({"requisition": "An approved, unarchived request is required."})
    if prepared_quotation is None and requisition.items.filter(quotation_file_line__isnull=False).exists():
        raise ValidationError({"requisition": "This request has prepared RFQ items. Remove the RFQ file before starting another sourcing document."})
    if SingleSourcePurchase.objects.filter(requisition=requisition).exists():
        raise ValidationError({"requisition": "This request is already processed as Single-Source."})
    if hasattr(requisition, "purchase_order"):
        raise ValidationError({"requisition": "A Purchase Order already exists for this request."})


@transaction.atomic
def save_solicitation(serializer, request):
    selected = serializer.validated_data.pop("requisitions", None)
    if selected is None:
        selected = solicitation_requests(serializer.instance) if serializer.instance else [serializer.validated_data["requisition"]]
    ids = [r.pk for r in selected]
    if len(ids) != len(set(ids)):
        raise ValidationError({"requisitions": "Select each request only once."})
    locked = {r.pk: r for r in Requisition.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
    requests = [locked[pk] for pk in ids]
    quotation = serializer.validated_data.get("prepared_quotation", getattr(serializer.instance, "prepared_quotation", None))
    if quotation is not None:
        from .models import QuotationDocument
        quotation = QuotationDocument.objects.select_for_update().get(pk=quotation.pk)
        quotation_request_ids = set(quotation.item_links.values_list("item__requisition_id", flat=True))
        if not quotation_request_ids or quotation_request_ids != set(ids):
            raise ValidationError({"prepared_quotation": "Select exactly the requests in the prepared quotation."})
    for requisition in requests:
        _check_procurement(request, requisition, quotation)
        prior = Solicitation.objects.filter(requisition=requisition).exclude(pk=serializer.instance.pk if serializer.instance else None)
        links = SolicitationRequisition.objects.filter(requisition=requisition).exclude(solicitation=serializer.instance)
        if quotation is not None:
            prior = prior.filter(prepared_quotation__isnull=True)
            links = links.filter(solicitation__prepared_quotation__isnull=True)
        if prior.exists() or links.exists():
            raise ValidationError({"requisitions": "A selected request already belongs to another sourcing document."})
    before = {}
    if serializer.instance:
        serializer.instance = Solicitation.objects.select_for_update().get(pk=serializer.instance.pk)
        if serializer.instance.status != Solicitation.Status.DRAFT:
            raise ValidationError("Published solicitations cannot be edited.")
        if ids != [r.pk for r in solicitation_requests(serializer.instance)]:
            raise ValidationError({"requisitions": "The requests of a saved document cannot be changed."})
        before = snapshot(serializer.instance)
    closing = serializer.validated_data.get("closing_at", getattr(serializer.instance, "closing_at", None))
    if closing <= timezone.now():
        raise ValidationError({"closing_at": "The closing date must be in the future."})
    kind = serializer.validated_data.get("kind", getattr(serializer.instance, "kind", "RFQ"))
    opening = serializer.validated_data.get("opening_at", getattr(serializer.instance, "opening_at", None))
    if kind in ["OPEN_TENDER", "RESTRICTED_TENDER"] and (not opening or opening < closing):
        raise ValidationError({"opening_at": "Set a tender opening time at or after its closing time."})
    shared = serializer.validated_data.get("shared_attachment_ids", getattr(serializer.instance, "shared_attachment_ids", []))
    if set(shared) - set(RequisitionAttachment.objects.filter(requisition_id__in=ids).values_list("pk", flat=True)):
        raise ValidationError({"shared_attachment_ids": "Only attachments from the selected requests can be shared."})
    saved = serializer.save(**({"created_by": request.user, "requisition": requests[0]} if not serializer.instance else {}))
    validate_policy(saved, requests)
    for index, requisition in enumerate(requests):
        SolicitationRequisition.objects.get_or_create(solicitation=saved, requisition=requisition, defaults={"order": index})
    record_audit(action=AuditLog.Action.UPDATE if before else AuditLog.Action.CREATE,
        module="requisitions", request=request, instance=saved,
        details="Sourcing document draft saved.", changes=diff(before, snapshot(saved)))


@transaction.atomic
def publish_solicitation(solicitation, suppliers, request):
    requests = solicitation_requests(solicitation)
    list(Requisition.objects.select_for_update().filter(pk__in=[r.pk for r in requests]).order_by("pk"))
    solicitation = Solicitation.objects.select_for_update().get(pk=solicitation.pk)
    for requisition in requests:
        requisition.refresh_from_db()
        _check_procurement(request, requisition, solicitation.prepared_quotation)
    if solicitation.status == Solicitation.Status.PUBLISHED:
        return solicitation
    if solicitation.closing_at <= timezone.now():
        raise ValidationError({"closing_at": "The closing date must be in the future."})
    validate_policy(solicitation, requests)
    minimum = max(1, solicitation.procurement_rule.minimum_quotes if solicitation.procurement_rule_id else 0)
    if solicitation.kind != "DIRECT":
        minimum = max(minimum, int(get_setting("procurement.rfq_min_suppliers", 3)))
    if solicitation.kind == "OPEN_TENDER":
        suppliers = list(Supplier.objects.filter(status=Supplier.Status.ACTIVE).exclude(email=""))
    ids = [supplier.pk for supplier in suppliers]
    if len(ids) != len(set(ids)):
        raise ValidationError({"suppliers": "Select each supplier only once."})
    suppliers = list(Supplier.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if solicitation.kind == "DIRECT" and len(suppliers) != 1:
        raise ValidationError({"suppliers": "Direct procurement requires exactly one supplier."})
    if len(suppliers) < minimum:
        raise ValidationError({"suppliers": f"Invite at least {minimum} suppliers."})
    inactive_suppliers = [
        f"{item.name} ({item.status})"
        for item in suppliers
        if item.status != Supplier.Status.ACTIVE
    ]
    if inactive_suppliers:
        raise ValidationError(
            {
                "suppliers": (
                    "Only ACTIVE suppliers may be invited. "
                    f"Non-active suppliers: {', '.join(inactive_suppliers)}."
                )
            }
        )
    suppliers_without_email = [item.name for item in suppliers if not item.email.strip()]
    if suppliers_without_email:
        raise ValidationError(
            {"suppliers": f"Every supplier must have an email address: {', '.join(suppliers_without_email)}."}
        )
    from .sourcing_documents import document_data
    before = snapshot(solicitation)
    solicitation.requirements = document_data(solicitation)
    solicitation.status = Solicitation.Status.PUBLISHED
    solicitation.published_at = timezone.now()
    solicitation.published_by = request.user
    solicitation.save(update_fields=["status", "published_at", "published_by", "requirements"])
    for supplier in suppliers:
        invitation = SolicitationInvitation.objects.create(solicitation=solicitation, supplier=supplier, email=supplier.email)
        url = invitation_url(invitation)
        transaction.on_commit(lambda pk=invitation.pk, url=url: deliver_invitation(pk, url, request), robust=True)
        from notifications.models import NotificationEvent
        from notifications.services import notify_users
        notify_users(
            [account.user for account in supplier.accounts.select_related("user").filter(user__is_active=True)],
            event=NotificationEvent.RFQ_ISSUED,
            title=f"{solicitation.kind} invitation",
            message=f"You have been invited to {solicitation.reference}. Closing at {solicitation.closing_at.isoformat()}.",
            related=solicitation,
            deduplication_key=f"rfq-issued:{invitation.pk}",
        )
    record_audit(action=AuditLog.Action.UPDATE, module="requisitions", request=request, instance=solicitation,
        details="Sourcing document published to selected suppliers.",
        changes={**diff(before, snapshot(solicitation)), "suppliers": {"from": [], "to": ids}})
    for requisition in requests:
        notify_user(requisition.requester, title=f"{solicitation.kind} published",
            message=f"Competitive sourcing for '{requisition.title}' closes at {solicitation.closing_at.isoformat()}.",
            related=requisition, deduplication_key=f"solicitation-published:{solicitation.pk}:{requisition.pk}")
    return solicitation


@transaction.atomic
def deliver_invitation(invitation_id, url, request):
    """Send after publication commits; failed deliveries remain explicitly retryable."""
    invitation = SolicitationInvitation.objects.select_for_update(of=("self",)).select_related(
        "solicitation__requisition", "supplier",
    ).get(pk=invitation_id)
    if invitation.delivery_status == SolicitationInvitation.DeliveryStatus.SENT:
        return
    solicitation = invitation.solicitation
    invitation.delivery_attempts += 1
    invitation.last_error = ""
    delivery_configured = email_transport_configured()
    try:
        if not delivery_configured:
            raise ValueError("Outgoing email is not configured.")
        if (solicitation.effective_status != Solicitation.Status.PUBLISHED
                or any(r.is_archived for r in solicitation_requests(solicitation)) or invitation.supplier.status != Supplier.Status.ACTIVE):
            raise ValueError("Invitation is no longer available.")
        from .sourcing_documents import generate_document
        content, mime = generate_document(solicitation)
        sent = send_mail(
            f"{solicitation.reference}: {solicitation.title or solicitation.requisition.title}",
            f"{solicitation.instructions}\n\nClosing date: {format_kampala_datetime(solicitation.closing_at)}\n"
            f"View requirements and submit your response using your private link:\n{url}",
            settings.DEFAULT_FROM_EMAIL, [invitation.email], fail_silently=False,
            attachments=[(f"{solicitation.reference}.pdf", content, mime)],
        )
        if sent != 1:
            raise ValueError("Email backend did not accept the invitation.")
    except Exception:
        # Do not store SMTP credentials or bearer links from transport exceptions.
        invitation.delivery_status = SolicitationInvitation.DeliveryStatus.FAILED
        invitation.last_error = ("Delivery failed; check email configuration and invitation eligibility before retrying." if delivery_configured else "Outgoing email is not configured. Configure an SMTP backend before retrying supplier invitations.")
    else:
        invitation.delivery_status = SolicitationInvitation.DeliveryStatus.SENT
        invitation.sent_at = timezone.now()
    invitation.save(update_fields=["delivery_attempts", "delivery_status", "last_error", "sent_at"])
    record_audit(
        action=AuditLog.Action.OTHER, module="requisitions", request=request, instance=solicitation,
        details=f"Supplier {invitation.supplier_id} invitation delivery: {invitation.delivery_status}.",
    )


@transaction.atomic
def retry_invitations(solicitation, request):
    requisition = Requisition.objects.select_for_update().get(pk=solicitation.requisition_id)
    solicitation = Solicitation.objects.select_for_update().get(pk=solicitation.pk)
    _check_procurement(request, requisition, solicitation.prepared_quotation)
    if solicitation.effective_status != Solicitation.Status.PUBLISHED:
        raise ValidationError("Only open published solicitations can send invitations.")
    for invitation in solicitation.invitations.exclude(delivery_status=SolicitationInvitation.DeliveryStatus.SENT):
        url = invitation_url(invitation)
        transaction.on_commit(lambda pk=invitation.pk, url=url: deliver_invitation(pk, url, request), robust=True)


def supplier_invitation(token):
    invitation = get_object_or_404(
        SolicitationInvitation.objects.select_related("supplier", "solicitation__requisition").prefetch_related(
            "solicitation__requisition__items__catalogue_item",
        ), token=token, supplier__status=Supplier.Status.ACTIVE,
        solicitation__status=Solicitation.Status.PUBLISHED, solicitation__requisition__archived_at__isnull=True,
    )
    if any(r.is_archived for r in solicitation_requests(invitation.solicitation)):
        from rest_framework.exceptions import NotFound
        raise NotFound("This invitation is no longer available.")
    return invitation


def transition_quote_status(quote, to_status, request=None, note=""):
    if quote.status == to_status:
        return quote
    before = quote.status
    quote.status = to_status
    quote.save(update_fields=["status"])
    SupplierQuoteStatusChange.objects.create(
        quote=quote,
        from_status=before,
        to_status=to_status,
        changed_by=getattr(request, "user", None) if request else None,
        note=note,
    )
    return quote


@transaction.atomic
def submit_supplier_quote(invitation, data, request):
    solicitation = Solicitation.objects.select_for_update().get(pk=invitation.solicitation_id)
    invitation = supplier_invitation(invitation.token)
    if solicitation.closing_at <= timezone.now():
        raise ValidationError("The closing date has passed.")
    if SupplierQuote.objects.filter(invitation=invitation).exists():
        raise ValidationError("A response has already been submitted using this invitation.")
    data = dict(data)
    lines = data.pop("lines", [])
    for line in lines:
        quantity = line["quantity"]
        unit_price = line["unit_price"]
        if quantity <= 0 or unit_price <= 0:
            raise ValidationError({"lines": "Line quantities and unit prices must be positive."})
    line_total = sum(
        (Decimal(str(line["quantity"])) * Decimal(str(line["unit_price"])) for line in lines),
        Decimal("0.00"),
    )
    amount = data.get("amount")
    if lines and amount is not None and Decimal(str(amount)) != line_total:
        raise ValidationError({"amount": "The quote amount must equal the sum of the line totals."})
    if lines and amount is None:
        data["amount"] = line_total
    if "amount" not in data:
        raise ValidationError({"amount": "Provide an amount or quote lines."})
    if Decimal(str(data["amount"])) <= 0:
        raise ValidationError({"amount": "Quote amount must be positive."})

    from configuration.models import RecordCodeSequence
    RecordCodeSequence.objects.get_or_create(prefix="QUO")
    counter = RecordCodeSequence.objects.select_for_update().get(prefix="QUO")
    counter.value += 1
    counter.save(update_fields=["value"])
    data["reference"] = f"QUO-{counter.value:04d}"
    quote = SupplierQuote.objects.create(invitation=invitation, **data)
    for line in lines:
        total = Decimal(str(line["quantity"])) * Decimal(str(line["unit_price"]))
        SupplierQuoteLine.objects.create(
            quote=quote,
            line_key=line["line_key"],
            quantity=line["quantity"],
            unit_price=line["unit_price"],
            line_total=total,
        )
    record_audit(
        action=AuditLog.Action.CREATE, module="requisitions", request=request, instance=quote,
        details=f"Supplier {invitation.supplier_id} submitted a {solicitation.kind} response.",
    )
    notify_user(
        solicitation.published_by, title=f"{solicitation.kind} response received",
        message=f"{invitation.supplier.name} responded to '{solicitation.requisition.title}'.",
        related=solicitation.requisition, deduplication_key=f"supplier-quote:{quote.pk}",
    )
    from notifications.models import NotificationEvent
    from django.contrib.auth import get_user_model
    from django.db.models import Q
    User = get_user_model()
    procurement_users = User.objects.filter(is_active=True).filter(
        Q(is_staff=True)
        | Q(is_superuser=True)
        | Q(groups__name__iregex=r"^(procurement|procurement officer|procurement manager)$")
    ).distinct()
    from notifications.services import notify_users
    notify_users(
        procurement_users,
        event=NotificationEvent.SUPPLIER_QUOTE_SUBMITTED,
        title="Supplier quote submitted",
        message=f"{invitation.supplier.name} submitted quote {quote.reference} for {solicitation.reference}.",
        related=quote,
        deduplication_key=f"supplier-quote-submitted:{quote.pk}",
    )
    return quote
