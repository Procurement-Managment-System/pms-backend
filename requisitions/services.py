"""Routing and notification helpers for requisitions.

Two mechanisms run side by side when a requisition is submitted:

* ``current_level`` -- the classic approval level chain, which decides who is
  asked to approve (Reviewers, then later Finance/CFO) and notifies the
  requester.
* ``workflow_route`` -- the configured ``WorkflowRoute`` the requisition
  follows. Emergency requisitions are steered to the expedited route, the one
  flagged ``is_emergency_path``; everything else goes to the standard route
  matching their request type (falling back to an ``any`` route).
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from approvals.models import ApprovalLevel, ApprovalRule
from departments.models import ReviewerAssignment
from configuration.models import WorkflowRoute
from notifications.models import NotificationEvent
from notifications.services import notify_staff, notify_user, notify_users

from .models import Requisition, RequisitionReview, SpecificationDelegation

User = get_user_model()


# --------------------------------------------------------------------------
# Draft workflow (DH-003: a requester's own requests)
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
            if item.catalogue_item_id and item.catalogue_item.type != request_type
        ]
        if mismatched:
            errors["items"] = [
                f"These items are not {request_type} items: "
                f"{', '.join(mismatched)}."
            ]

    # DH-002: every item needs an estimated cost before the request is
    # submitted (a draft can be saved without them).
    missing_cost = [
        item.display_name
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
def get_first_level():
    """The first active approval level (lowest order), or None if none exist."""
    return ApprovalLevel.objects.filter(is_active=True).order_by("order").first()


def get_approvers(level, requisition):
    """Users assigned to review this requisition at the first approval level.

    Later levels go to active members of their configured Django Group role.
    Requesters cannot review their own requests.
    """
    if level is None or not level.is_active:
        return []
    first_level = get_first_level()
    if first_level is None:
        return []
    if level.pk != first_level.pk:
        return list(User.objects.filter(
            is_active=True, groups__name=level.role,
        ).exclude(pk=requisition.requester_id).distinct())
    assignment_ids = []
    assignments = ReviewerAssignment.objects.filter(
        user__is_active=True,
        user__groups__name__iexact="Reviewer",
    ).select_related("user")
    for assignment in assignments:
        if assignment.school is not None and assignment.school != requisition.school:
            continue
        if assignment.section is not None and assignment.section != requisition.section:
            continue
        if assignment.department_id is not None and assignment.department_id != requisition.department_id:
            continue
        if assignment.request_type != ReviewerAssignment.RequestType.ANY and assignment.request_type != requisition.request_type:
            continue
        if (assignment.school is not None or assignment.section is not None or
                assignment.department_id is not None or
                assignment.request_type != ReviewerAssignment.RequestType.ANY):
            if assignment.user_id != requisition.requester_id:
                assignment_ids.append(assignment.user_id)
    return list(User.objects.filter(pk__in=assignment_ids, is_active=True).distinct())


def reviewer_scope_query(user=None):
    """Build an OR query for the active Reviewer assignments that match requests."""
    assignments = ReviewerAssignment.objects.filter(
        user__is_active=True,
        user__groups__name__iexact="Reviewer",
    )
    if user is not None:
        assignments = assignments.filter(user=user)
    scope = Q(pk__in=[])
    for assignment in assignments:
        match = Q()
        has_scope = False
        if assignment.school is not None:
            match &= Q(school=assignment.school)
            has_scope = True
        if assignment.section is not None:
            match &= Q(section=assignment.section)
            has_scope = True
        if assignment.department_id is not None:
            match &= Q(department_id=assignment.department_id)
            has_scope = True
        if assignment.request_type != ReviewerAssignment.RequestType.ANY:
            match &= Q(request_type=assignment.request_type)
            has_scope = True
        if has_scope:
            scope |= match
    return scope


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
        )


def route_requisition(requisition):
    """Move a requisition to the first approval level and alert people."""
    level = get_first_level()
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
def next_level(current):
    """The active approval level after ``current``, or None when it is the last.

    ``None`` input means no level is waiting on the requisition, which counts
    as finished.
    """
    if current is None:
        return None
    return (
        ApprovalLevel.objects.filter(is_active=True, order__gt=current.order)
        .order_by("order")
        .first()
    )


# States of a stage in the approval workflow (DH-009).
STAGE_COMPLETED = "completed"
STAGE_CURRENT = "current"
STAGE_REJECTED = "rejected"
STAGE_UPCOMING = "upcoming"
STAGE_NOT_REQUIRED = "not_required"  # the workflow finished before this stage
STAGE_NOT_REACHED = "not_reached"  # the request was rejected before this stage

_APPROVED_STATUSES = (
    Requisition.Status.APPROVED,
    Requisition.Status.RECEIVED,
    Requisition.Status.DELIVERED,
    Requisition.Status.VERIFIED,
    Requisition.Status.DISPUTED,
)


def approval_stages(requisition):
    """Every stage of the approval workflow with where the request stands (DH-009).

    Only the decisions of the current round count: a request that was returned
    for revision and submitted again starts over from the first stage, though
    its earlier decisions stay in the history. A stage is completed, the
    current one, rejected, upcoming, not required (an approval limit finished
    the workflow before it) or not reached (the request was rejected first).
    """
    if requisition.submitted_at is not None:
        reviews = [
            review
            for review in requisition.reviews.select_related("reviewer")
            if review.created_at >= requisition.submitted_at
        ]
    else:
        reviews = []
    decided = {review.level_id: review for review in reviews if review.level_id}

    levels = ApprovalLevel.objects.filter(
        Q(is_active=True) | Q(pk__in=list(decided))
    ).order_by("order", "name")

    stages = []
    for level in levels:
        review = decided.get(level.pk)
        if review and review.decision == RequisitionReview.Decision.APPROVED:
            state = STAGE_COMPLETED
        elif review and review.decision == RequisitionReview.Decision.REJECTED:
            state = STAGE_REJECTED
        elif (
            requisition.status == Requisition.Status.SUBMITTED
            and requisition.current_level_id == level.pk
        ):
            state = STAGE_CURRENT
        elif requisition.status in _APPROVED_STATUSES:
            state = STAGE_NOT_REQUIRED
        elif requisition.status == Requisition.Status.REJECTED:
            state = STAGE_NOT_REACHED
        else:
            state = STAGE_UPCOMING

        reviewer = review.reviewer if review else None
        stages.append(
            {
                "id": level.pk,
                "name": level.name,
                "order": level.order,
                "role": level.role,
                "state": state,
                "approver": (
                    reviewer.get_full_name().strip() or reviewer.get_username()
                    if reviewer
                    else None
                ),
                "approver_id": reviewer.pk if reviewer else None,
                "acted_at": review.created_at if review else None,
                "comment": review.comment if review else "",
            }
        )
    return stages


def requisition_total(requisition):
    """The estimated total of a requisition (items without a cost count as 0)."""
    total = Decimal("0")
    for item in requisition.items.all():
        if item.estimated_unit_cost is not None:
            total += item.estimated_unit_cost * item.quantity
    return total


def within_approval_limit(level, requisition):
    """Whether ``level`` can give the final approval to ``requisition`` (DH-005).

    The limits are not hard coded: administrators configure them as approval
    rules (the approval matrix). An active rule for ``level`` with no
    procurement method covers a value band: the level can finish the workflow
    on its own when the request's estimated total falls inside that band
    (``min_amount`` up to ``max_amount``, or with no upper bound when
    ``max_amount`` is empty). A level with no matching rule never finishes
    early, so the chain continues exactly as before.
    """
    if level is None:
        return False
    total = requisition_total(requisition)
    rules = ApprovalRule.objects.filter(
        level=level,
        is_active=True,
        procurement_method="",
        min_amount__lte=total,
    )
    return any(
        rule.max_amount is None or total <= rule.max_amount for rule in rules
    )


def approve_requisition(requisition):
    """Record an approval decision.

    The requisition advances to the next approval level when one exists, and
    is marked approved once the last level has signed off. A request within
    the approving level's authority (DH-005) is marked approved right there.
    Returns the level the requisition now waits on (None when it is fully
    approved).
    """
    previous_level = requisition.current_level
    if within_approval_limit(previous_level, requisition):
        level = None
    else:
        level = next_level(previous_level)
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
    """Reject a requisition for good (DH-007).

    A rejected request does not proceed: it leaves the approval pool, is locked
    and keeps the approver's reason. The requester is told why and, if the need
    still stands, raises a new request.
    """
    requisition.status = Requisition.Status.REJECTED
    requisition.current_level = None
    requisition.rejection_reason = reason
    requisition.rejected_at = timezone.now()
    requisition.save(
        update_fields=[
            "status",
            "current_level",
            "rejection_reason",
            "rejected_at",
            "updated_at",
        ]
    )
    notify_user(
        requisition.requester,
        event=NotificationEvent.GENERAL,
        title="Requisition rejected",
        message=(
            f"Your requisition '{requisition.title}' was rejected: {reason}"
        ),
        related=requisition,
    )


# --------------------------------------------------------------------------
# Return for revision (DH-006)
# --------------------------------------------------------------------------
def is_reviewer(user, requisition):
    """Whether this active Reviewer is assigned to review this requisition."""
    if user is None or not user.is_active or user.pk == requisition.requester_id:
        return False
    first_level = get_first_level()
    if first_level is None or requisition.current_level_id != first_level.pk:
        return False
    if not user.groups.filter(name__iexact="Reviewer").exists():
        return False
    return ReviewerAssignment.objects.filter(
        user=user,
        user__is_active=True,
        user__groups__name__iexact="Reviewer",
    ).filter(
        Q(school__isnull=True) | Q(school=requisition.school),
        Q(section__isnull=True) | Q(section=requisition.section),
        Q(department__isnull=True) | Q(department_id=requisition.department_id),
        Q(request_type=ReviewerAssignment.RequestType.ANY) | Q(request_type=requisition.request_type),
    ).exclude(
        school__isnull=True,
        section__isnull=True,
        department__isnull=True,
        request_type=ReviewerAssignment.RequestType.ANY,
    ).exists()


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
