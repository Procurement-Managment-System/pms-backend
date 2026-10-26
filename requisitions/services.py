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
from django.db import transaction
from rest_framework.exceptions import ValidationError
from django.utils import timezone

from approvals.models import ApprovalLevel
from configuration.models import WorkflowRoute
from notifications.models import NotificationEvent
from notifications.services import notify_staff, notify_user, notify_users

from .models import Requisition, SpecificationDelegation

User = get_user_model()


# --------------------------------------------------------------------------
# Draft workflow (DH-003: a Department Head's own requests)
# --------------------------------------------------------------------------
def is_editable(requisition):
    """Only drafts and returned requests can be changed; submitted ones are locked.

    A requisition that was returned for revision (DH-006) goes back to the
    requester, so it is editable again until it is resubmitted.
    """

    return requisition.status in (
        Requisition.Status.DRAFT,
        Requisition.Status.RETURNED_FOR_REVISION,
    )


def submittable_errors(requisition):
    """Return a mapping of the problems blocking submission.

    An empty mapping means the draft holds enough data to be submitted.
    """

    errors = {}

    # A draft can be saved without a department; approval routing starts from
    # the department, so it must be set before the request is submitted.
    if requisition.department_id is None:
        errors["department"] = ["Choose a department before submitting."]

    if not (requisition.request_type or "").strip():
        errors["request_type"] = ["Choose a request type before submitting."]

    if not requisition.items.exists():
        errors["items"] = ["Add at least one item before submitting."]

    # A draft can sit for days; an item may have been retired meanwhile.
    if requisition.items.filter(catalogue_item__is_active=False).exists():
        errors["detail"] = "Remove inactive catalogue items before submitting."

    if requisition.is_emergency and not requisition.emergency_justification.strip():
        errors["emergency_justification"] = [
            "A justification is required for an emergency request."
        ]

    if pending_specification_delegation(requisition) is not None:
        errors["detail"] = (
            "Technical specifications are pending. The request cannot be "
            "submitted until the delegate returns it."
        )

    request_type = (requisition.request_type or "").strip()
    if request_type and "items" not in errors:
        mismatched = [
            item.catalogue_item.name
            for item in requisition.items.select_related("catalogue_item")
            if item.catalogue_item.type != request_type
        ]
        if mismatched:
            errors["items"] = [
                f"These items are not {request_type} items: "
                f"{', '.join(mismatched)}."
            ]

    # DH-002: every item needs an estimated cost before the request is
    # submitted (a draft can be saved without them).
    missing_cost = [
        item.catalogue_item.name
        for item in requisition.items.select_related("catalogue_item")
        if not item.estimated_unit_cost
    ]
    if missing_cost:
        errors.setdefault("items", []).append(
            f"Add an estimated cost for: {', '.join(missing_cost)}."
        )

    return errors


def notify_draft_saved(requisition):
    """Tell the requester that one of their drafts was saved."""

    return notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Draft saved",
        message=f"Your draft '{requisition.title}' was saved.",
        related=requisition,
    )


def notify_draft_updated(requisition):
    """Tell the requester that one of their drafts was updated."""

    return notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Draft updated",
        message=f"Your draft '{requisition.title}' was updated.",
        related=requisition,
    )


# --------------------------------------------------------------------------
# Approval level chain (who signs off)
# --------------------------------------------------------------------------
def get_first_level(requisition=None):
    """The first active approval level (lowest order), or None if none exist."""
    if requisition is not None and requisition.workflow_route_id:
        stages = _approval_stages(requisition)
        return stages[0].approval_level
    return ApprovalLevel.objects.filter(is_active=True).order_by("order").first()


def _approval_stages(requisition):
    """Validate the configured chain before advancing a request through it."""
    route = requisition.workflow_route
    stages = list(route.stages.select_related("approval_level").order_by("order", "pk"))
    levels = [stage.approval_level_id for stage in stages]
    if (
        not route.is_active or not stages or None in levels
        or len(set(levels)) != len(levels)
        or any(not stage.approval_level.is_active or stage.is_parallel for stage in stages)
    ):
        raise ValidationError({"workflow_route": "Configure an active sequential route with distinct active approval levels."})
    return stages


def get_approvers(level, requisition):
    """Users who should be asked to approve this requisition at this level.

    The first active level goes to the requester's department head. Later
    levels go to active members of the level's configured Django Group role.
    A head can never approve their own request (self-approval is blocked).
    """
    if level is None or not level.is_active:
        return []
    first_level = get_first_level(requisition)
    if first_level is None:
        return []
    if level.pk != first_level.pk or (
        requisition.workflow_route_id and requisition.workflow_route.is_emergency_path
    ):
        return list(User.objects.filter(
            is_active=True, groups__name=level.role,
        ).exclude(pk=requisition.requester_id).distinct())
    head = requisition.department.head if requisition.department_id else None
    if requisition.department_id and not requisition.department.is_active:
        return []
    if head is None or not head.is_active or head.pk == requisition.requester_id:
        return []
    return [head]


def alert_approvers(level, requisition):
    """Ask the approvers of ``level`` to review ``requisition``.

    Falls back to the administrators when no approver is available for the
    level (nobody is left holding the requisition).
    """
    if level is None:
        return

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
            exclude_user=requisition.requester,
        )


def route_requisition(requisition):
    """Move a requisition to the first approval level and alert people."""
    level = get_first_level(requisition)
    requisition.status = Requisition.Status.SUBMITTED
    requisition.current_level = level
    # The return reason belongs to the previous round: once the requester has
    # corrected the request and resubmitted it, the round starts clean (DH-006).
    requisition.return_reason = ""
    requisition.returned_at = None
    requisition.save(
        update_fields=[
            "status",
            "current_level",
            "return_reason",
            "returned_at",
            "updated_at",
        ]
    )

    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition submitted",
        message=(
            f"Your requisition '{requisition.title}' was submitted successfully."
        ),
        related=requisition,
    )

    alert_approvers(level, requisition)
    return level


# --------------------------------------------------------------------------
# Approval decisions (approve / reject / receive)
# --------------------------------------------------------------------------
def next_level(current, requisition=None):
    """The active approval level after ``current``, or None when it is the last.

    ``None`` input means no level is waiting on the requisition, which counts
    as finished.
    """
    if current is None:
        return None
    if requisition is not None and requisition.workflow_route_id:
        stages = _approval_stages(requisition)
        for index, stage in enumerate(stages):
            if stage.approval_level_id == current.pk:
                return stages[index + 1].approval_level if index + 1 < len(stages) else None
        raise ValidationError({"workflow_route": "The current approval level is not part of this request's route."})
    return (
        ApprovalLevel.objects.filter(is_active=True, order__gt=current.order)
        .order_by("order")
        .first()
    )


def approve_requisition(requisition):
    """Record an approval decision.

    The requisition advances to the next approval level when one exists, and
    is marked approved once the last level has signed off. Returns the level
    the requisition now waits on (None when it is fully approved).
    """
    previous_level = requisition.current_level
    level = next_level(previous_level, requisition)
    requisition.current_level = level

    if level is None:
        requisition.status = Requisition.Status.APPROVED
        requisition.save(update_fields=["status", "current_level", "updated_at"])
        notify_user(
            requisition.requester,
            event=NotificationEvent.GENERAL,
            title="Requisition approved",
            message=f"Your requisition '{requisition.title}' was approved.",
            related=requisition,
        )
        return None

    requisition.save(update_fields=["current_level", "updated_at"])
    alert_approvers(level, requisition)
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Approval stage updated",
        message=(
            f"Your requisition '{requisition.title}' was approved at "
            f"'{previous_level.name}' and is now waiting for approval at "
            f"'{level.name}'."
        ),
        related=requisition,
    )
    return level


def reject_requisition(requisition, reason):
    """Send a requisition back to draft with the approver's reason."""
    requisition.status = Requisition.Status.DRAFT
    requisition.current_level = None
    requisition.submitted_at = None
    requisition.save(
        update_fields=["status", "current_level", "submitted_at", "updated_at"]
    )
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition returned for changes",
        message=(
            f"Your requisition '{requisition.title}' was returned for changes: "
            f"{reason}"
        ),
        related=requisition,
    )


# --------------------------------------------------------------------------
# Return for revision (DH-006)
# --------------------------------------------------------------------------
def is_department_head(user, requisition):
    """Whether ``user`` is the Department Head of the requisition's department.

    Only the head of the requisition's own department may send a request back
    for revision (DH-006). A head cannot return their own request, and an
    inactive head no longer holds the role.
    """
    if user is None:
        return False
    head = requisition.department.head
    if head is None or not head.is_active:
        return False
    return head.pk == user.pk and requisition.requester_id != user.pk


def return_requisition(requisition, reason):
    """Send a submitted requisition back to the requester for revision (DH-006).

    The requisition leaves the approval pool and waits for the requester to
    correct it. The reason is kept on the request so the requester can see
    exactly what has to change.
    """
    requisition.status = Requisition.Status.RETURNED_FOR_REVISION
    requisition.current_level = None
    requisition.submitted_at = None
    requisition.return_reason = reason
    requisition.returned_at = timezone.now()
    requisition.save(
        update_fields=[
            "status",
            "current_level",
            "submitted_at",
            "return_reason",
            "returned_at",
            "updated_at",
        ]
    )
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition returned for revision",
        message=(
            f"Your requisition '{requisition.title}' was returned for revision: "
            f"{reason}"
        ),
        related=requisition,
    )


def receive_requisition(requisition):
    """Mark an approved requisition as received and awaiting delivery."""
    requisition.status = Requisition.Status.RECEIVED
    requisition.save(update_fields=["status", "updated_at"])
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition received",
        message=(
            f"The goods or services for '{requisition.title}' were received."
        ),
        related=requisition,
    )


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

    recipients = approver_recipients(route).exclude(pk=requisition.requester_id)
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
        exclude_user=requisition.requester,
    )


@transaction.atomic
def submit_requisition(requisition):
    """Submit a requisition: set the approval level, the workflow route, and
    tell everyone who needs to know.

    Returns the resolved ``WorkflowRoute`` (may be ``None`` if none is
    configured). Callers must have validated the emergency justification
    first.
    """

    route = resolve_workflow_route(requisition)
    requisition.workflow_route = route
    # Resolve the route before selecting and notifying its first approver.
    route_requisition(requisition)
    requisition.submitted_at = timezone.now()
    requisition.save(
        update_fields=["workflow_route", "submitted_at", "updated_at"]
    )

    if requisition.is_emergency:
        notify_emergency_approvers(requisition, route)

    return route


# --------------------------------------------------------------------------
# Technical specification delegation (REQ-06)
# --------------------------------------------------------------------------
def pending_specification_delegation(requisition):
    """Return the outstanding specification delegation for ``requisition``."""

    return requisition.specification_delegations.filter(
        status=SpecificationDelegation.Status.PENDING
    ).first()


def notify_delegate_assignment(delegation):
    """Tell the delegate that a request was assigned to them."""

    return notify_user(
        delegation.delegated_to,
        event=NotificationEvent.SPECIFICATION_ASSIGNED,
        title=f"Technical specifications requested: {delegation.requisition.title}",
        message=(
            f"'{delegation.requisition.title}' was delegated to you to complete "
            f"the technical specifications. Note: {delegation.note}"
            if delegation.note
            else (
                f"'{delegation.requisition.title}' was delegated to you to "
                f"complete the technical specifications."
            )
        ),
        related=delegation.requisition,
    )


def notify_requester_specifications_returned(delegation):
    """Tell the requester that the delegate returned the request."""

    return notify_user(
        delegation.delegated_by,
        event=NotificationEvent.SPECIFICATION_RETURNED,
        title=f"Technical specifications completed: {delegation.requisition.title}",
        message=(
            f"'{delegation.requisition.title}' was returned with the technical "
            f"specifications completed. You can now review and submit it."
        ),
        related=delegation.requisition,
    )
