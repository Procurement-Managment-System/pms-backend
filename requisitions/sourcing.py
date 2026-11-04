"""Competitive sourcing, supplier delivery and deadline enforcement."""

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from configuration.services import get_setting
from core.permissions import CanAccessProcurement
from notifications.services import notify_user
from suppliers.models import Supplier

from .models import Requisition, SingleSourcePurchase, Solicitation, SolicitationInvitation, SupplierQuote


def _check_procurement(request, requisition):
    if not CanAccessProcurement().has_permission(request, None):
        raise PermissionDenied("Procurement access is required.")
    if requisition.requester_id == request.user.pk:
        raise PermissionDenied("You cannot process your own procurement request.")
    if requisition.status != Requisition.Status.APPROVED or requisition.is_archived:
        raise ValidationError({"requisition": "An approved, unarchived request is required."})
    if SingleSourcePurchase.objects.filter(requisition=requisition).exists():
        raise ValidationError({"requisition": "This request is already processed as Single-Source."})
    if hasattr(requisition, "purchase_order"):
        raise ValidationError({"requisition": "A Purchase Order already exists for this request."})


@transaction.atomic
def save_solicitation(serializer, request):
    requisition = serializer.instance.requisition if serializer.instance else serializer.validated_data["requisition"]
    requisition = Requisition.objects.select_for_update().get(pk=requisition.pk)
    _check_procurement(request, requisition)
    before = {}
    if serializer.instance:
        serializer.instance = Solicitation.objects.select_for_update().get(pk=serializer.instance.pk)
        if serializer.instance.status != Solicitation.Status.DRAFT:
            raise ValidationError("Published solicitations cannot be edited.")
        before = snapshot(serializer.instance)
    elif Solicitation.objects.filter(requisition=requisition).exists():
        raise ValidationError({"requisition": "A solicitation already exists for this request."})
    closing_at = serializer.validated_data.get("closing_at", getattr(serializer.instance, "closing_at", None))
    if closing_at <= timezone.now():
        raise ValidationError({"closing_at": "The closing date must be in the future."})
    purchase = serializer.save(**({"created_by": request.user} if not serializer.instance else {}))
    record_audit(
        action=AuditLog.Action.UPDATE if before else AuditLog.Action.CREATE,
        module="requisitions", request=request, instance=purchase,
        details="RFQ/RFP draft saved.", changes=diff(before, snapshot(purchase)),
    )


@transaction.atomic
def publish_solicitation(solicitation, suppliers, request):
    requisition = Requisition.objects.select_for_update().get(pk=solicitation.requisition_id)
    solicitation = Solicitation.objects.select_for_update().get(pk=solicitation.pk)
    _check_procurement(request, requisition)
    if solicitation.status == Solicitation.Status.PUBLISHED:
        return solicitation
    now = timezone.now()
    if solicitation.closing_at <= now:
        raise ValidationError({"closing_at": "The closing date must be in the future."})
    minimum = max(1, int(get_setting("procurement.rfq_min_suppliers", 3)))
    ids = [supplier.pk for supplier in suppliers]
    if len(ids) != len(set(ids)):
        raise ValidationError({"suppliers": "Select each supplier only once."})
    suppliers = list(Supplier.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if len(suppliers) < minimum:
        raise ValidationError({"suppliers": f"Invite at least {minimum} suppliers."})
    if any(item.status != Supplier.Status.ACTIVE or not item.email.strip() for item in suppliers):
        raise ValidationError({"suppliers": "Every supplier must be active and have an email address."})
    before = snapshot(solicitation)
    solicitation.status = Solicitation.Status.PUBLISHED
    solicitation.published_at = now
    solicitation.published_by = request.user
    solicitation.save(update_fields=["status", "published_at", "published_by"])
    for supplier in suppliers:
        invitation = SolicitationInvitation.objects.create(
            solicitation=solicitation, supplier=supplier, email=supplier.email,
        )
        url = request.build_absolute_uri(reverse("supplier-solicitation", args=[invitation.token]))
        transaction.on_commit(lambda pk=invitation.pk, url=url: deliver_invitation(pk, url, request), robust=True)
    record_audit(
        action=AuditLog.Action.UPDATE, module="requisitions", request=request,
        instance=solicitation, details="RFQ/RFP published to selected suppliers.",
        changes={**diff(before, snapshot(solicitation)), "suppliers": {"from": [], "to": ids}},
    )
    notify_user(
        requisition.requester, title=f"{solicitation.kind} published",
        message=f"Competitive sourcing for '{requisition.title}' closes at {solicitation.closing_at.isoformat()}.",
        related=requisition, deduplication_key=f"solicitation-published:{solicitation.pk}",
    )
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
    try:
        if (solicitation.effective_status != Solicitation.Status.PUBLISHED
                or solicitation.requisition.is_archived or invitation.supplier.status != Supplier.Status.ACTIVE):
            raise ValueError("Invitation is no longer available.")
        sent = send_mail(
            f"{solicitation.kind}: {solicitation.requisition.title}",
            f"{solicitation.instructions}\n\nClosing date: {solicitation.closing_at.isoformat()}\n"
            f"View requirements and submit your response using your private link:\n{url}",
            settings.DEFAULT_FROM_EMAIL, [invitation.email], fail_silently=False,
        )
        if sent != 1:
            raise ValueError("Email backend did not accept the invitation.")
    except Exception:
        # Do not store SMTP credentials or bearer links from transport exceptions.
        invitation.delivery_status = SolicitationInvitation.DeliveryStatus.FAILED
        invitation.last_error = "Delivery failed; check email configuration and invitation eligibility before retrying."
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
    _check_procurement(request, requisition)
    if solicitation.effective_status != Solicitation.Status.PUBLISHED:
        raise ValidationError("Only open published solicitations can send invitations.")
    for invitation in solicitation.invitations.exclude(delivery_status=SolicitationInvitation.DeliveryStatus.SENT):
        url = request.build_absolute_uri(reverse("supplier-solicitation", args=[invitation.token]))
        transaction.on_commit(lambda pk=invitation.pk, url=url: deliver_invitation(pk, url, request), robust=True)


def supplier_invitation(token):
    return get_object_or_404(
        SolicitationInvitation.objects.select_related("supplier", "solicitation__requisition").prefetch_related(
            "solicitation__requisition__items__catalogue_item",
        ), token=token, supplier__status=Supplier.Status.ACTIVE,
        solicitation__status=Solicitation.Status.PUBLISHED, solicitation__requisition__archived_at__isnull=True,
    )


@transaction.atomic
def submit_supplier_quote(invitation, data, request):
    solicitation = Solicitation.objects.select_for_update().get(pk=invitation.solicitation_id)
    invitation = supplier_invitation(invitation.token)
    if solicitation.closing_at <= timezone.now():
        raise ValidationError("The closing date has passed.")
    if SupplierQuote.objects.filter(invitation=invitation).exists():
        raise ValidationError("A response has already been submitted using this invitation.")
    quote = SupplierQuote.objects.create(invitation=invitation, **data)
    record_audit(
        action=AuditLog.Action.CREATE, module="requisitions", request=request, instance=quote,
        details=f"Supplier {invitation.supplier_id} submitted a {solicitation.kind} response.",
    )
    notify_user(
        solicitation.published_by, title=f"{solicitation.kind} response received",
        message=f"{invitation.supplier.name} responded to '{solicitation.requisition.title}'.",
        related=solicitation.requisition, deduplication_key=f"supplier-quote:{quote.pk}",
    )
    return quote
