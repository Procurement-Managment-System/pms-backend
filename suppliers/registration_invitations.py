from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from audit.models import AuditLog
from audit.services import record_audit
from configuration import services as configuration
from core.email import email_transport_configured, send_procurement_mail as send_mail
from notifications.models import NotificationEvent
from notifications.services import notify_user
from requisitions.models import Solicitation
from requisitions.sourcing import _check_procurement, solicitation_requests

from .models import Supplier, SupplierRegistrationInvitation
from .services import create_supplier_user, verify_supplier_onboarding_code


class InvitationConflict(APIException):
    status_code = 409


def invitation_for_token(token, *, lock=False):
    if not token or len(token) > 128:
        raise NotFound("This supplier invitation is unavailable.")
    rows = SupplierRegistrationInvitation.objects
    if lock:
        rows = rows.select_for_update()
    invitation = rows.filter(
        token_hash=sha256(token.encode()).hexdigest(),
        status=SupplierRegistrationInvitation.Status.PENDING,
        expires_at__gt=timezone.now(),
    ).first()
    if invitation is None or invitation.expires_at <= timezone.now():
        raise NotFound("This supplier invitation is unavailable.")
    return invitation


def require_invitation(token, email, *, lock=False):
    if not token:
        raise ValidationError({"invitation_token": "A supplier invitation is required."})
    try:
        invitation = invitation_for_token(token, lock=lock)
    except NotFound:
        raise ValidationError({"invitation_token": "This supplier invitation is unavailable."}) from None
    if invitation.email != email:
        raise ValidationError({"invitation_token": "This supplier invitation is unavailable."})
    return invitation


def register_invited_supplier(token, code, data, request):
    with transaction.atomic():
        invitation = require_invitation(token, data["email"], lock=True)
        try:
            verify_supplier_onboarding_code(data["email"], code)
        except ValidationError as error:
            # A wrong code updates the existing attempt counter. Commit it before responding.
            verification_error = error
        else:
            supplier, user = create_supplier_user(data, request)
            invitation.status = invitation.Status.REGISTERED
            invitation.registered_supplier = supplier
            invitation.save(update_fields=["status", "registered_supplier", "updated_at"])
            record_audit(action=AuditLog.Action.UPDATE, module="suppliers", request=request,
                         instance=invitation, details="Supplier registered using an invitation.")
            notify_user(
                invitation.invited_by, event=NotificationEvent.SUPPLIER_INVITATION_REGISTERED,
                title="Invited supplier registered",
                message=f"{supplier.name} registered and is waiting for approval.",
                related=supplier, deduplication_key=f"supplier-invitation-registered:{invitation.pk}",
            )
            return supplier, user
    raise verification_error


def _check_email_available(email):
    if (Supplier.objects.filter(email__iexact=email).exists()
            or get_user_model().objects.filter(email__iexact=email).exists()):
        raise InvitationConflict("A supplier or user already exists with this email.")


def _expire_pending_invitations(email, now, *, exclude=None):
    pending = SupplierRegistrationInvitation.objects.filter(
        email=email, status=SupplierRegistrationInvitation.Status.PENDING,
    ).exclude(pk=exclude)
    pending.filter(expires_at__lte=now).update(
        status=SupplierRegistrationInvitation.Status.EXPIRED, updated_at=now,
    )
    if pending.exists():
        raise InvitationConflict("A pending invitation already exists for this email. Resend the existing invitation.")


def _send_registration_invitation(invitation, link):
    expiry = invitation.expires_at
    format_expiry = getattr(configuration, "format_kampala_datetime", None)
    if format_expiry:
        expires = format_expiry(expiry)
    else:
        local = timezone.localtime(expiry, configuration.ORGANISATION_TIME_ZONE)
        expires = f"{local.day} {local:%B %Y, %H:%M} EAT"
    officer = invitation.invited_by.get_full_name() or invitation.invited_by.get_username()
    introduction = f"{officer} invited you to register as a supplier with GreenHill Procurement."
    next_steps = "After you register, Procurement will review your details and documents."
    body = (
        f"{introduction}\n\n"
        f"Open this link to register:\n{link}\n\n"
        "We will email you a verification code to confirm your address. "
        f"This link is personal and expires on {expires}.\n\n"
        f"{next_steps} If you did not expect this invitation, you can ignore this email."
    )
    sent = False
    if email_transport_configured():
        try:
            sent = send_mail(
                "Invitation to register as a supplier - GreenHill Procurement",
                body, settings.DEFAULT_FROM_EMAIL, [invitation.email], fail_silently=False,
                branding={
                    "title": "Invitation to register as a supplier",
                    "summary": introduction,
                    "body": f"We will email you a verification code to confirm your address. {next_steps}",
                    "deadline": expires,
                    "deadline_label": "Invitation expires",
                    "action_url": link,
                    "action_label": "Register as a supplier",
                    "footer_note": "If you did not expect this invitation, you can ignore this email.",
                },
            ) == 1
        except Exception:
            pass
    invitation.email_sent_at = timezone.now() if sent else None
    invitation.last_error = "" if sent else "The invitation email could not be sent."
    invitation.save(update_fields=["email_sent_at", "last_error", "updated_at"])
    return sent


def issue_registration_invitation(request, *, data=None, pk=None):
    raw = token_urlsafe(32)
    now = timezone.now()
    try:
        with transaction.atomic():
            if pk is None:
                solicitation = data.get("solicitation")
                if solicitation:
                    if solicitation.kind not in {Solicitation.Kind.RFQ, Solicitation.Kind.RFP, Solicitation.Kind.RESTRICTED_TENDER} or solicitation.closing_at <= now:
                        raise ValidationError({"solicitation": "Choose an RFQ that is still open."})
                    for requisition in solicitation_requests(solicitation):
                        _check_procurement(request, requisition, solicitation.prepared_quotation)
                invitation = SupplierRegistrationInvitation(invited_by=request.user, **data)
            else:
                invitation = SupplierRegistrationInvitation.objects.select_for_update().filter(pk=pk).first()
                if invitation is None:
                    raise NotFound()
                if invitation.effective_status not in {invitation.Status.PENDING, invitation.Status.EXPIRED}:
                    raise InvitationConflict("Only pending or expired invitations can be resent.")
            _check_email_available(invitation.email)
            _expire_pending_invitations(invitation.email, now, exclude=invitation.pk)
            invitation.status = invitation.Status.PENDING
            invitation.token_hash = sha256(raw.encode()).hexdigest()
            invitation.expires_at = now + timedelta(days=settings.SUPPLIER_INVITATION_VALID_DAYS)
            invitation.email_sent_at = None
            invitation.last_error = ""
            invitation.save()
            record_audit(
                action=AuditLog.Action.CREATE if pk is None else AuditLog.Action.UPDATE,
                module="suppliers", request=request, instance=invitation,
                details="Supplier registration invitation created." if pk is None else "Supplier registration invitation resent.",
            )
    except IntegrityError as error:
        if getattr(getattr(error.__cause__, "diag", None), "constraint_name", None) != "supplier_pending_invitation_email_uniq":
            raise
        raise InvitationConflict("A pending invitation already exists for this email. Resend the existing invitation.") from None

    link = f"{settings.FRONTEND_URL.rstrip('/')}/?supplierOnboarding={raw}"
    with transaction.atomic():
        current = SupplierRegistrationInvitation.objects.select_for_update().get(pk=invitation.pk)
        if current.token_hash != invitation.token_hash:
            raise InvitationConflict("This invitation was replaced. Use the latest invitation.")
        if current.effective_status != current.Status.PENDING:
            raise InvitationConflict("This invitation is no longer pending.")
        sent = _send_registration_invitation(current, link)
    return current, link, sent


@transaction.atomic
def revoke_registration_invitation(pk, request):
    invitation = SupplierRegistrationInvitation.objects.select_for_update().filter(pk=pk).first()
    if invitation is None:
        raise NotFound()
    if invitation.effective_status != invitation.Status.PENDING:
        raise InvitationConflict("Only pending invitations can be revoked.")
    invitation.status = invitation.Status.REVOKED
    invitation.save(update_fields=["status", "updated_at"])
    record_audit(action=AuditLog.Action.UPDATE, module="suppliers", request=request,
                 instance=invitation, details="Supplier registration invitation revoked.")
    return invitation
