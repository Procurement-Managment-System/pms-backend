from approvals.models import ApprovalLevel
from notifications.models import NotificationEvent
from notifications.services import notify_staff, notify_user, notify_users

from .models import Requisition


def get_first_level():
    """The first active approval level (lowest order), or None if none exist."""
    return ApprovalLevel.objects.filter(is_active=True).order_by("order").first()


def get_approvers(level, requisition):
    """Users who should be asked to approve this requisition at this level.

    For now the first level goes to the requester's department head.
    A head can never approve their own request (self-approval is blocked).
    TODO: later levels (Finance, CFO) are role based. Needs users/models.py.
    """
    head = requisition.department.head
    if head is None or not head.is_active or head.pk == requisition.requester_id:
        return []
    return [head]


def route_requisition(requisition):
    """Submit a requisition and send it to the first approval level."""
    level = get_first_level()
    requisition.status = Requisition.Status.SUBMITTED
    requisition.current_level = level
    requisition.save(update_fields=["status", "current_level", "updated_at"])

    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition submitted",
        message=f"Your requisition '{requisition.title}' was submitted successfully.",
        related=requisition,
    )

    if level is not None:
        label = "Emergency requisition" if requisition.is_emergency else "Requisition"
        message = (
            f"{label} '{requisition.title}' from "
            f"{requisition.department.name} is waiting for approval."
        )
        approvers = get_approvers(level, requisition)
        if approvers:
            notify_users(
                approvers,
                event=NotificationEvent.APPROVAL_REQUEST,
                title="Approval request",
                message=message,
                related=requisition,
            )
        else:
            # No available approver: route to an administrator instead.
            notify_staff(
                event=NotificationEvent.APPROVAL_REQUEST,
                title="Approval request (no approver available)",
                message=message,
                related=requisition,
            )
    return level