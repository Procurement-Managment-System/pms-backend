"""Workflow routing and notification helpers for requisitions.

The expedited approval path is represented by a ``WorkflowRoute`` whose
``is_emergency_path`` flag is set. Emergency requisitions are routed there;
all other requisitions are routed to the standard route that matches their
request type (falling back to an ``any`` route when none exists).
"""

from django.contrib.auth import get_user_model
from django.utils import timezone

from configuration.models import WorkflowRoute
from notifications.models import NotificationEvent
from notifications.services import notify_staff, notify_users

User = get_user_model()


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

    return User.objects.filter(is_active=True, groups__name__in=roles).distinct()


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
    """Mark a requisition submitted, route it, and alert approvers.

    Returns the resolved ``WorkflowRoute`` (may be ``None`` if no route is
    configured). Requires the caller to have already validated the emergency
    justification.
    """

    route = resolve_workflow_route(requisition)
    requisition.workflow_route = route
    requisition.status = requisition.Status.SUBMITTED
    requisition.submitted_at = timezone.now()
    requisition.save(
        update_fields=["workflow_route", "status", "submitted_at", "updated_at"]
    )

    if requisition.is_emergency:
        notify_emergency_approvers(requisition, route)

    return route
