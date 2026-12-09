"""Board workflow services for BRD-001.

Board members see the procurement requests that require a Board decision and
record that decision. Requests reach the Board when their current approval
level is a Board/Committee stage. Decisions reuse the established requisition
approval workflow so status, notifications and audit records stay consistent.
"""

from django.db import transaction

from audit.models import AuditLog
from audit.services import diff, record_audit, snapshot
from notifications.models import NotificationEvent
from notifications.services import notify_users

BOARD_LEVEL_PATTERN = r"^board([ _-]members?)?$"
MODULE = "evaluations"


def is_board_level(level):
    """Whether an approval level belongs to the Board or a Committee."""

    from .board_access import is_board_level as explicit_board_level
    return explicit_board_level(level)


def pending_board_level(requisition):
    """The pending Board/Committee level for ``requisition``, if any."""

    from requisitions.services import pending_approval_levels

    for level in pending_approval_levels(requisition):
        if is_board_level(level):
            return level
    return None


def board_attention_items():
    """Return ``(requisition, board_level)`` pairs awaiting a Board decision."""

    from requisitions.models import Requisition

    queryset = Requisition.objects.filter(
        status=Requisition.Status.SUBMITTED,
        current_level__role__iregex=BOARD_LEVEL_PATTERN,
    ).select_related("department", "requester", "current_level", "workflow_route")
    items = []
    for requisition in queryset:
        level = pending_board_level(requisition)
        if level is not None:
            items.append((requisition, level))
    return items


def active_board_users():
    """Active users holding a Board membership profile."""

    from users.models import User

    return User.objects.filter(
        is_active=True, board_member__is_active=True
    ).distinct()


def notify_board_attention(requisition, level):
    """Tell every active Board member that ``requisition`` needs a decision."""

    recipients = list(active_board_users())
    if not recipients:
        return []
    label = requisition.department.name if requisition.department_id else "the organisation"
    return notify_users(
        recipients,
        event=NotificationEvent.BOARD_ATTENTION_REQUIRED,
        title="Procurement item requires Board attention",
        message=(
            f"'{requisition.title}' from {label} is awaiting the Board's "
            f"decision at '{level.name}'."
        ),
        related=requisition,
        approval_level=level,
        submission_at=requisition.submitted_at,
        deduplication_key=(
            f"board-attention:{requisition.pk}:{requisition.submitted_at}:{level.pk}"
        ),
    )


def reconcile_board_notifications():
    """Ensure every board-attention item has an in-app alert for board members.

    Uses a stable deduplication key so repeated calls never duplicate alerts.
    """

    for requisition, level in board_attention_items():
        notify_board_attention(requisition, level)


def board_exception_items():
    """Authorized exception-route requests currently awaiting a Board stage."""
    return [
        (requisition, level)
        for requisition, level in board_attention_items()
        if requisition.workflow_route_id
        and requisition.workflow_route.is_exception_path
    ]


@transaction.atomic
def record_board_decision(requisition, *, user, decision, comment="", request=None):
    """Record a Board approve/reject decision and advance the requisition.

    ``decision`` must be ``RequisitionReview.Decision.APPROVED`` or
    ``.REJECTED``. The decision is stored in the requisition review history,
    the established approval workflow advances (or closes) the request, and an
    audit record is written.
    """

    from rest_framework.exceptions import PermissionDenied, ValidationError

    from requisitions.models import Requisition, RequisitionReview
    from requisitions.services import approve_requisition, reject_requisition

    requisition = Requisition.objects.select_for_update().get(pk=requisition.pk)

    level = pending_board_level(requisition)
    if level is None:
        raise ValidationError(
            {"detail": "This requisition is not awaiting Board attention."}
        )
    from .board_access import uses_collective_board
    if uses_collective_board(requisition, level):
        raise PermissionDenied("Record the decision through the Board voting endpoint.")
    if requisition.requester_id == user.pk:
        raise PermissionDenied("You cannot decide on your own requisition.")

    valid = {
        RequisitionReview.Decision.APPROVED,
        RequisitionReview.Decision.REJECTED,
        "clarification",
    }
    if decision not in valid:
        raise ValidationError(
            {"decision": "Decision must be 'approved' or 'rejected'."}
        )

    comment = (comment or "").strip()
    if decision in {RequisitionReview.Decision.REJECTED, "clarification"} and not comment:
        raise ValidationError(
            {"comment": "A reason is required for rejection or clarification."}
        )

    before = snapshot(requisition)

    if decision == RequisitionReview.Decision.APPROVED:
        RequisitionReview.objects.create(
            requisition=requisition,
            reviewer=user,
            level=level,
            decision=RequisitionReview.Decision.APPROVED,
            comment=comment,
        )
        approve_requisition(requisition, deciding_level=level)
        action = AuditLog.Action.APPROVE
        details = f"Board approval recorded at '{level.name}'."
    elif decision == "clarification":
        from requisitions.services import return_requisition

        return_requisition(requisition, comment)
        action = AuditLog.Action.RETURN
        details = f"Board requested clarification at '{level.name}'. Request returned to requester. Details: {comment}"
    else:
        reject_requisition(requisition, comment)
        RequisitionReview.objects.create(
            requisition=requisition,
            reviewer=user,
            level=level,
            decision=RequisitionReview.Decision.REJECTED,
            comment=comment,
        )
        action = AuditLog.Action.REJECT
        details = f"Board rejection recorded at '{level.name}'. Reason: {comment}"

    requisition.refresh_from_db()
    record_audit(
        action=action,
        module=MODULE,
        request=request,
        instance=requisition,
        details=details,
        changes=diff(before, snapshot(requisition)),
    )
    if decision in {RequisitionReview.Decision.APPROVED, RequisitionReview.Decision.REJECTED, "clarification"}:
        notify_users(
            list(active_board_users()),
            event=NotificationEvent.BOARD_DECISION_RECORDED,
            title="Board decision recorded",
            message=f"The Board recorded {decision} for '{requisition.title}'.",
            related=requisition,
            deduplication_key=f"board-decision:{requisition.pk}:{requisition.updated_at}:{decision}",
        )
    return requisition
