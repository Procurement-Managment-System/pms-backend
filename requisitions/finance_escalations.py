"""Eligibility and current-round state for manual Finance escalations."""

from .services import approval_level_for_user, is_finance_level, pending_approval_levels


from core.permissions import is_cfo  # noqa: F401  (re-exported)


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
