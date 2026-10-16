"""Routing and notification helpers for requisitions.

Two mechanisms run side by side when a requisition is submitted:

* ``current_level`` -- the classic approval level chain, which decides who is
  asked to approve (department head, then later Finance/CFO) and notifies the
  requester.
* ``workflow_route`` -- the configured ``WorkflowRoute`` the requisition
  follows. Emergency requisitions are steered to the expedited route, the one
  flagged ``is_emergency_path``; everything else goes to the standard route
  matching their request type (falling back to an ``any`` route).
"""

from django.contrib.auth import get_user_model
from django.utils import timezone

from approvals.models import ApprovalLevel
from configuration.models import WorkflowRoute
from notifications.models import NotificationEvent
from notifications.services import notify_staff, notify_user, notify_users

from .models import Requisition

User = get_user_model()


# --------------------------------------------------------------------------
# Approval level chain (who signs off)
# --------------------------------------------------------------------------
def get_first_level():
    """The first active approval level (lowest order), or None if none exist."""
    return ApprovalLevel.objects.filter(is_active=True).order_by("order").first()


def get_approvers(level, requisition):
    """Users who should be asked to approve this requisition at this level.

    For now the first level goes to the requester's department head.
    A head can never approve their own request (self-approval is blocked).
    """
    head = requisition.department.head
    if head is None or not head.is_active or head.pk == requisition.requester_id:
        return []
    return [head]


def route_requisition(requisition):
    """Move a requisition to the first approval level and alert people."""
    level = get_first_level()
    requisition.status = Requisition.Status.SUBMITTED
    requisition.current_level = level
    requisition.save(update_fields=["status", "current_level", "updated_at"])

    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition submitted",
        message=(
            f"Your requisition '{requisition.title}' was submitted successfully."
        ),
        related=requisition,
    )

    if level is not None:
        label = (
            "Emergency requisition" if requisition.is_emergency else "Requisition"
        )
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


# --------------------------------------------------------------------------
# Workflow routes (which path, expedited or standard)
# --------------------------------------------------------------------------
def resolve_workflow_route(requisition):
    """Return the ``WorkflowRoute`` a requisition should follow."""

    routes = WorkflowRoute.objects.filter(is_active=True)
    if requisition.is_emergency:
        return routes.filter(is_emergency_path=True).order_by("id").first()

    request_type = (requisition.request_type or "").lower()
    route = routes.filter(
        is_emergency_path=False, requisition_type=request_type
    ).first()
    if route is None:
        route = routes.filter(
            is_emergency_path=False, requisition_type="any"
        ).first()
    return route


def approver_recipients(route):
    """Return active users whose role matches a stage on ``route``."""

    if route is None:
        return User.objects.none()

    roles = [
        role
        for role in route.stages.values_list("approval_level__role", flat=True)
        if role
    ]
    if not roles:
        return User.objects.none()

    return User.objects.filter(
        is_active=True, groups__name__in=roles
    ).distinct()


def notify_emergency_approvers(requisition, route):
    """Alert the approvers of an emergency requisition immediately.

    Prefers users assigned to the roles on the expedited route; if no matching
    role holders exist, falls back to notifying all administrators.
    """

    title = f"EMERGENCY requisition: {requisition.title}"
    message = (
        f"'{requisition.title}' was submitted as an emergency request and "
        f"requires expedited approval. Justification: "
        f"{requisition.emergency_justification}"
    )

    recipients = approver_recipients(route)
    if recipients.exists():
        return notify_users(
            recipients,
            event=NotificationEvent.APPROVAL_REQUEST,
            title=title,
            message=message,
            related=requisition,
        )

    return notify_staff(
        event=NotificationEvent.APPROVAL_REQUEST,
        title=title,
        message=message,
        related=requisition,
    )


def submit_requisition(requisition):
    """Submit a requisition: set the approval level, the workflow route, and
    tell everyone who needs to know.

    Returns the resolved ``WorkflowRoute`` (may be ``None`` if none is
    configured). Callers must have validated the emergency justification
    first.
    """

    route_requisition(requisition)

    route = resolve_workflow_route(requisition)
    requisition.workflow_route = route
    requisition.submitted_at = timezone.now()
    requisition.save(
        update_fields=["workflow_route", "submitted_at", "updated_at"]
    )

    if requisition.is_emergency:
        notify_emergency_approvers(requisition, route)

    return route
