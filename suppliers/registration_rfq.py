from django.db import transaction

from notifications.models import NotificationEvent
from notifications.services import notify_user, notify_users
from requisitions.models import Solicitation, SolicitationInvitation
from requisitions.sourcing import deliver_invitation, invitation_url, solicitation_requests

from .models import Supplier, SupplierRegistrationInvitation


def deliver_registered_supplier_rfqs(supplier_id, request):
    supplier = Supplier.objects.filter(pk=supplier_id, status=Supplier.Status.ACTIVE).first()
    if supplier is None:
        return
    invitations = SupplierRegistrationInvitation.objects.filter(
        registered_supplier=supplier, status=SupplierRegistrationInvitation.Status.REGISTERED,
    ).select_related("invited_by")
    for invitation in invitations:
        with transaction.atomic():
            message = f"{supplier.name} was approved."
            if invitation.solicitation_id:
                message += _queue_solicitation_invitation(invitation.solicitation_id, supplier, request)
            notify_user(
                invitation.invited_by, event=NotificationEvent.SUPPLIER_INVITATION_APPROVED,
                title="Invited supplier approved", message=message, related=supplier,
                deduplication_key=f"supplier-invitation-approved:{invitation.pk}",
            )


def _queue_solicitation_invitation(solicitation_id, supplier, request):
    solicitation = Solicitation.objects.select_for_update().get(pk=solicitation_id)
    if (
        solicitation.effective_status != Solicitation.Status.PUBLISHED
        or any(item.is_archived for item in solicitation_requests(solicitation))
    ):
        reason = "not yet published" if solicitation.effective_status == Solicitation.Status.DRAFT else "closed or archived"
        return f" {solicitation.reference} was {reason}, so no RFQ invitation was sent."

    invitation, created = SolicitationInvitation.objects.get_or_create(
        solicitation=solicitation, supplier=supplier, defaults={"email": supplier.email},
    )
    if not created:
        return f" An invitation already exists for {solicitation.reference}."

    url = invitation_url(invitation)
    transaction.on_commit(lambda: deliver_invitation(invitation.pk, url, request), robust=True)
    notify_users(
        [account.user for account in supplier.accounts.select_related("user").filter(user__is_active=True)],
        event=NotificationEvent.RFQ_ISSUED,
        title=f"{solicitation.kind} invitation",
        message=f"You have been invited to {solicitation.reference}. Closing at {solicitation.closing_at.isoformat()}.",
        related=solicitation, deduplication_key=f"rfq-issued:{invitation.pk}",
    )
    return f" An invitation for {solicitation.reference} was queued for email delivery."
