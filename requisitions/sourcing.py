"""Competitive sourcing, supplier delivery and deadline enforcement."""

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from configuration.services import format_kampala_datetime
from core.email import email_transport_configured, send_procurement_mail as send_mail
from core.permissions import CanAccessProcurement
from notifications.services import notify_user
from suppliers.models import Supplier

from .models import Requisition, SingleSourcePurchase, Solicitation, SolicitationInvitation, SupplierQuote, SupplierQuoteLine, SupplierQuoteStatusChange, SolicitationRequisition, RequisitionAttachment


def invitation_url(invitation):
    return f"{settings.FRONTEND_URL.rstrip('/')}/supplier/sign-in?supplierInvitation={invitation.token}"


def ensure_responses_reviewable(solicitation):
    """Supplier responses stay sealed until the closing and opening times pass."""
    if solicitation.effective_status != "CLOSED" or (solicitation.opening_at and solicitation.opening_at > timezone.now()):
        raise PermissionDenied("Responses can be reviewed after the closing and opening times.")


def solicitation_requests(solicitation):
    linked = [link.requisition for link in solicitation.request_links.select_related("requisition__department").prefetch_related("requisition__items__catalogue_item", "requisition__attachments")]
    return linked or [solicitation.requisition]


def _check_procurement(request, requisition, prepared_quotation=None):
    from .catalogue_workflow import validate_fulfilment
    validate_fulfilment(requisition)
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


def sourcing_request_total(requests):
    """The value of the requests being sourced, in UGX.

    A line saved without an estimate takes its catalogue item's current approved
    price, so items priced after the request was raised can still be sourced.
    """
    total = Decimal("0.00")
    unpriced = []
    for requisition in requests:
        for item in requisition.items.select_related("catalogue_item"):
            cost = item.estimated_unit_cost
            if (cost is None or cost <= 0) and item.catalogue_item_id:
                cost = item.catalogue_item.unit_price
            if item.quantity <= 0 or cost is None or cost <= 0:
                unpriced.append(f"{item.display_name} ({requisition.title})" if len(requests) > 1 else item.display_name)
            else:
                total += item.quantity * cost
    if unpriced:
        raise ValidationError({"procurement_rule": (
            "The procurement rule depends on the request value, but these items have no quantity or estimated cost, "
            "and no catalogue price: " + ", ".join(unpriced)
            + ". Set a price on the catalogue item, or a cost on the request line."
        )})
    return total


def procurement_rule_for_total(kind, total):
    from configuration.models import ProcurementRule

    return (
        ProcurementRule.objects.filter(
            is_active=True, procurement_method=kind.lower(), currency="UGX", min_amount__lte=total,
        )
        .filter(Q(max_amount__isnull=True) | Q(max_amount__gte=total))
        .order_by("-min_amount", "pk")
        .first()
    )


def matching_procurement_rule(kind, requests):
    """The rule for a draft, or None while the request value is incomplete."""
    try:
        return procurement_rule_for_total(kind, sourcing_request_total(requests))
    except ValidationError:
        return None


def uses_standard_method(kind, prepared):
    return prepared or kind in (
        Solicitation.Kind.DIRECT, Solicitation.Kind.RESTRICTED_TENDER, Solicitation.Kind.OPEN_TENDER,
    )


def validate_invitation_mode(kind, mode, prepared=False):
    if prepared and kind == Solicitation.Kind.RFP and mode == Solicitation.InvitationMode.DIRECT:
        return
    allowed = {
        Solicitation.Kind.RFP: (Solicitation.InvitationMode.INVITED, Solicitation.InvitationMode.OPEN),
        Solicitation.Kind.RFQ: (Solicitation.InvitationMode.INVITED, Solicitation.InvitationMode.OPEN),
    }
    if mode not in allowed.get(kind, (Solicitation.default_invitation_mode(kind),)):
        raise ValidationError({"invitation_mode": "This invitation mode is unavailable for the selected method."})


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
    previous_kind = getattr(serializer.instance, "kind", None)
    requested_kind = serializer.validated_data.get("kind", previous_kind)
    prepared_kind = quotation.content.get("kind") if quotation else None
    kind = (Solicitation.Kind.RFP if prepared_kind == Solicitation.Kind.RFP else
            requested_kind or prepared_kind or Solicitation.Kind.RFQ)
    mode = serializer.validated_data.get("invitation_mode")
    if mode is None:
        if requested_kind and requested_kind != kind:
            # Older clients sent the distribution choice in the kind field.
            mode = Solicitation.default_invitation_mode(requested_kind)
        elif serializer.instance and kind == previous_kind:
            mode = serializer.instance.invitation_mode
        else:
            mode = Solicitation.default_invitation_mode(kind)
    validate_invitation_mode(kind, mode, quotation is not None)
    rule = None if uses_standard_method(kind, quotation is not None) else matching_procurement_rule(kind, requests)
    serializer.validated_data.update(
        kind=kind, invitation_mode=mode, procurement_rule=rule,
    )
    opening = serializer.validated_data.get("opening_at", getattr(serializer.instance, "opening_at", None))
    if kind in ["OPEN_TENDER", "RESTRICTED_TENDER"] and (not opening or opening < closing):
        raise ValidationError({"opening_at": "Set a tender opening time at or after its closing time."})
    if quotation and quotation.content.get("kind") == "RFP":
        proposal_dates = [
            (field, parse_datetime(quotation.content[field]))
            for field in ("site_visit_at", "questions_by") if quotation.content.get(field)
        ]
        proposal_dates.append(("closing_at", closing))
        if opening:
            proposal_dates.append(("opening_at", opening))
        for (previous_field, previous), (field, value) in zip(proposal_dates, proposal_dates[1:]):
            if value <= previous:
                raise ValidationError({field: f"Must be after {previous_field}."})
    shared = serializer.validated_data.get("shared_attachment_ids", getattr(serializer.instance, "shared_attachment_ids", []))
    if set(shared) - set(RequisitionAttachment.objects.filter(requisition_id__in=ids).values_list("pk", flat=True)):
        raise ValidationError({"shared_attachment_ids": "Only attachments from the selected requests can be shared."})
    saved = serializer.save(**({"created_by": request.user, "requisition": requests[0]} if not serializer.instance else {}))
    for index, requisition in enumerate(requests):
        SolicitationRequisition.objects.get_or_create(solicitation=saved, requisition=requisition, defaults={"order": index})
    record_audit(action=AuditLog.Action.UPDATE if before else AuditLog.Action.CREATE,
        module="requisitions", request=request, instance=saved,
        details="Sourcing document draft saved.", changes=diff(before, snapshot(saved)))


@transaction.atomic
def publish_solicitation(solicitation, suppliers, request, invitation_mode=None):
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
    mode = invitation_mode or solicitation.invitation_mode
    prepared = solicitation.prepared_quotation_id is not None
    validate_invitation_mode(solicitation.kind, mode, prepared)
    standard = uses_standard_method(solicitation.kind, prepared)
    rule = None
    if not standard:
        total = sourcing_request_total(requests)
        rule = procurement_rule_for_total(solicitation.kind, total)
        if rule is None:
            raise ValidationError({"procurement_rule": (
                f"No active {solicitation.get_kind_display()} procurement rule covers UGX {total:,.0f}. "
                "Ask an administrator to add or activate one in Procurement rules."
            )})
    if mode == Solicitation.InvitationMode.OPEN:
        suppliers = list(Supplier.objects.filter(status=Supplier.Status.ACTIVE).exclude(email=""))
    ids = [supplier.pk for supplier in suppliers]
    if len(ids) != len(set(ids)):
        raise ValidationError({"suppliers": "Select each supplier only once."})
    suppliers = list(Supplier.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if mode == Solicitation.InvitationMode.DIRECT and len(suppliers) != 1:
        raise ValidationError({"suppliers": "Direct procurement requires exactly one supplier."})
    if mode == Solicitation.InvitationMode.INVITED and standard and len(suppliers) != 3:
        raise ValidationError({"suppliers": "Restricted tender requires exactly three suppliers."})
    if mode == Solicitation.InvitationMode.INVITED and rule and len(suppliers) < rule.minimum_quotes:
        raise ValidationError({"suppliers": f"Invite at least {rule.minimum_quotes} suppliers under {rule.name}."})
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
    from .sourcing_documents import document_data, generate_document
    before = snapshot(solicitation)
    solicitation.invitation_mode = mode
    solicitation.procurement_rule = rule
    solicitation.requirements = document_data(solicitation)
    solicitation.status = Solicitation.Status.PUBLISHED
    solicitation.published_at = timezone.now()
    solicitation.published_by = request.user
    changes = diff(before, snapshot(solicitation))
    solicitation.published_pdf, _ = generate_document(solicitation)
    solicitation.save(update_fields=[
        "status", "published_at", "published_by", "requirements",
        "invitation_mode", "procurement_rule", "published_pdf",
    ])
    if solicitation.prepared_quotation_id and solicitation.prepared_quotation.content.get("kind") == "RFP":
        seed_prepared_proposal_criteria(solicitation)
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
        changes={**changes, "suppliers": {"from": [], "to": ids}})
    for requisition in requests:
        notify_user(requisition.requester, title=f"{solicitation.kind} published",
            message=f"Competitive sourcing for '{requisition.title}' closes at {solicitation.closing_at.isoformat()}.",
            related=requisition, deduplication_key=f"solicitation-published:{solicitation.pk}:{requisition.pk}")
    return solicitation


def seed_prepared_proposal_criteria(solicitation):
    from evaluations.models import EvaluationCommittee, EvaluationCriterion

    content = solicitation.prepared_quotation.content
    criteria = content.get("criteria")
    if not criteria:
        return  # Older prepared proposals have no criteria to seed.
    quality_weight, price_weight = content["quality_weight"], content["price_weight"]
    committee, created = EvaluationCommittee.objects.get_or_create(
        solicitation=solicitation,
        defaults={
            "technical_weight": quality_weight,
            "commercial_weight": price_weight,
            "deadline": solicitation.closing_at + timedelta(days=7),
            "minimum_members": getattr(solicitation.procurement_rule, "minimum_evaluation_committee_members", 3),
        },
    )
    if not created:
        return
    # The prepared weights are points out of the overall score. Committee
    # criterion weights are percentages within their section.
    weights = [
        (Decimal(entry["weight"]) * 100 / quality_weight).quantize(Decimal("0.01"))
        for entry in criteria
    ]
    largest = max(range(len(weights)), key=weights.__getitem__)
    weights[largest] += Decimal("100") - sum(weights)
    rows = [
        EvaluationCriterion(
            committee=committee, section=EvaluationCriterion.Section.TECHNICAL,
            name=entry["name"], weight=weight, order=index,
        )
        for index, (entry, weight) in enumerate(zip(criteria, weights, strict=True))
    ]
    if price_weight:
        rows.append(EvaluationCriterion(
            committee=committee, section=EvaluationCriterion.Section.COMMERCIAL, name="Price", weight=100,
        ))
    EvaluationCriterion.objects.bulk_create(rows)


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
        from .sourcing_documents import document_data, generate_document

        document = document_data(solicitation)
        content, mime = generate_document(solicitation)
        reference = document["reference"]
        title = document["title"]
        instructions = document["instructions"]
        filename = f"{reference.replace('/', '-')}.pdf"
        closing = format_kampala_datetime(solicitation.closing_at)
        is_rfq = solicitation.kind == Solicitation.Kind.RFQ

        sent = send_mail(
            f"{reference}: {title}",
            f"Closing date: {closing}\n"
            f"View requirements and submit your response using your private link:\n{url}\n\n"
            f"{instructions}",
            settings.DEFAULT_FROM_EMAIL,
            [invitation.email],
            fail_silently=False,
            attachments=[(filename, content, mime)],
            branding={
                "title": solicitation.get_kind_display(),
                "reference": reference,
                "greeting": f"Hello {invitation.supplier.name},",
                "summary": f"Greenhill invites you to respond to {title}. Review the attached document for details.",
                "body": instructions,
                "deadline": closing,
                "deadline_label": "Submission deadline",
                "action_url": url,
                "action_label": "View RFQ and submit quote" if is_rfq else "View invitation and respond",
                "attachment_name": filename,
                "footer_note": "This invitation link is private. Please share it only with the person responsible for your response.",
            },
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


def early_close_blocker(solicitation):
    """Why this RFQ/RFP cannot be closed early, or ``None`` when it can."""
    if solicitation.status != Solicitation.Status.PUBLISHED:
        return "Only a published RFQ or RFP can be closed."
    if solicitation.closing_at <= timezone.now():
        return "This RFQ or RFP has already closed."
    if (solicitation.kind not in (Solicitation.Kind.RFQ, Solicitation.Kind.RFP)
            or solicitation.invitation_mode != Solicitation.InvitationMode.INVITED):
        return ("Only an RFQ or RFP sent to invited suppliers can be closed early. "
                "Open invitations and tenders close at their published time.")
    waiting = sorted(item.supplier.name for item in solicitation.invitations.all() if not hasattr(item, "quote"))
    if waiting:
        return ("It can be closed early only after every invited supplier has responded. "
                "Still waiting for: " + ", ".join(waiting) + ".")
    return None


@transaction.atomic
def close_solicitation_early(solicitation, request):
    """Close an invited RFQ/RFP before its deadline once every invited supplier has responded.

    Responses cannot be changed after submission, so nobody loses a chance to bid.
    Open invitations and tenders keep their published closing and opening times.
    """
    requisition = Requisition.objects.select_for_update().get(pk=solicitation.requisition_id)
    solicitation = Solicitation.objects.select_for_update().get(pk=solicitation.pk)
    _check_procurement(request, requisition, solicitation.prepared_quotation)
    blocker = early_close_blocker(solicitation)
    if blocker:
        raise ValidationError({"detail": blocker})
    before = snapshot(solicitation)
    solicitation.closing_at = timezone.now()
    solicitation.save(update_fields=["closing_at"])
    record_audit(action=AuditLog.Action.UPDATE, module="requisitions", request=request, instance=solicitation,
                 details="Closed early after every invited supplier responded.", changes=diff(before, snapshot(solicitation)))
    return solicitation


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
    from suppliers.services import procurement_notification_recipients
    procurement_users = procurement_notification_recipients()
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
