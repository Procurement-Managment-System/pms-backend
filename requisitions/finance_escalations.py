"""Eligibility and current-round state for manual Finance escalations."""

from .services import approval_level_for_user, is_finance_level, pending_approval_levels


CFO_ROLE_PATTERN = r"^(cfo|chief financial officer)$"


def is_cfo(user):
    return bool(user and user.is_authenticated and user.groups.filter(
        name__iregex=CFO_ROLE_PATTERN,
    ).exists())


def escalation_level(user, requisition):
    if not requisition.submitted_at or is_cfo(user):
        return None
    level = approval_level_for_user(user, requisition)
    if is_finance_level(level):
        return level
    return None


def escalation_is_pending(escalation):
    requisition = escalation.requisition
    return bool(
        escalation.approval_level_id
        and escalation.submission_at == requisition.submitted_at
        and escalation.approval_level_id in {
            level.pk for level in pending_approval_levels(requisition)
        }
    )
