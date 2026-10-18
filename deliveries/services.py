"""Delivery actions: recording a delivery and settling it.

Recording a delivery is what puts a requisition in the DELIVERED state and
sends the requester the "delivered" notification; the requester's own
confirmation (or problem report) settles the delivery and moves the
requisition to VERIFIED or DISPUTED.
"""

from django.utils import timezone

from notifications.models import NotificationEvent
from notifications.services import notify_staff, notify_user
from requisitions.models import Requisition

from .models import Delivery


def record_delivery(requisition, *, recorded_by, delivered_at=None, notes=""):
    """Record a delivery and tell the requester (acceptance criterion 1)."""

    delivery = Delivery.objects.create(
        requisition=requisition,
        recorded_by=recorded_by,
        delivered_at=delivered_at or timezone.now(),
        notes=notes,
    )
    requisition.status = Requisition.Status.DELIVERED
    requisition.save(update_fields=["status", "updated_at"])

    notify_user(
        requisition.requester,
        event=NotificationEvent.DELIVERED,
        title="Delivery recorded",
        message=f"Your requisition '{requisition.title}' has been delivered.",
        related=requisition,
    )
    return delivery


def verify_delivery(requisition, *, outcome, user, problem=""):
    """Settle a delivery: confirmed (VERIFIED) or disputed (DISPUTED).

    ``outcome`` must be one of ``Delivery.Verification.CONFIRMED`` or
    ``Delivery.Verification.DISPUTED``. Administrators are alerted when the
    requester reports a problem.
    """

    delivery = requisition.delivery
    delivery.verification = outcome
    delivery.verified_by = user
    delivery.verified_at = timezone.now()
    if problem:
        delivery.problem_report = problem
    delivery.save(
        update_fields=[
            "verification",
            "verified_by",
            "verified_at",
            "problem_report",
            "updated_at",
        ]
    )

    confirmed = outcome == Delivery.Verification.CONFIRMED
    requisition.status = (
        Requisition.Status.VERIFIED
        if confirmed
        else Requisition.Status.DISPUTED
    )
    requisition.save(update_fields=["status", "updated_at"])

    if not confirmed:
        notify_staff(
            event=NotificationEvent.GENERAL,
            title="Delivery problem reported",
            message=(
                f"'{requisition.title}' was delivered but the requester "
                f"reported a problem: {problem}"
            ),
            related=requisition,
        )
    return delivery
