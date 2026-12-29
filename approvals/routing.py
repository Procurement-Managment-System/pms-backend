"""Temporary, scoped approval cover; never changes a user's permanent role."""
from django.utils import timezone

from configuration.services import organisation_date, organisation_today
from .models import Delegation


def request_school(requisition):
    from core.read_cache import remember

    return remember(("request-school", requisition.pk, requisition.department_id),
                    lambda: _request_school(requisition))


def _request_school(requisition):
    value = getattr(requisition, 'campus', '') or getattr(requisition, 'school', '')
    if value:
        return getattr(value, 'name', value)
    if not requisition.department_id:
        return ''
    schools = list(requisition.department.campuses.all())
    if len(schools) > 1:
        return ''  # Legacy requests cannot safely infer one of several schools.
    return schools[0].name if schools else requisition.department.campus


def escalation_rule(requisition, level):
    from core.read_cache import remember

    return remember(
        ("escalation-rule", requisition.pk, requisition.workflow_route_id, getattr(level, "pk", level)),
        lambda: _escalation_rule(requisition, level),
    )


def _escalation_rule(requisition, level):
    from django.db.models import Q
    from configuration.models import EscalationRule
    school = request_school(requisition)
    rules = EscalationRule.objects.filter(is_active=True).filter(
        Q(route_id=requisition.workflow_route_id) | Q(route__isnull=True)
    ).filter(Q(approval_level=level) | Q(approval_level__isnull=True)).filter(
        Q(scope__in=['', 'All schools', 'All approvals']) | Q(scope__iexact=school))
    return max(rules, key=lambda rule: (bool(rule.scope and rule.scope.lower() not in {'all schools', 'all approvals'}),
        rule.route_id is not None, rule.approval_level_id is not None, -rule.escalate_after_hours, -rule.pk), default=None)


def escalation_recipients(requisition, level, *, now=None):
    from django.contrib.auth import get_user_model
    from notifications.services import approval_deadline
    from requisitions.services import budget_holders_for_request, excluded_approver_ids, is_budget_holder_role
    rule = escalation_rule(requisition, level)
    due_at = approval_deadline(requisition, level)
    if not rule or not rule.escalate_to_role or not due_at or due_at > (now or timezone.now()):
        return rule, []
    from shared_auth.grants import step_role_approvers

    principals = step_role_approvers(rule.escalate_to_role).distinct()
    if is_budget_holder_role(rule.escalate_to_role):
        # A role alone spans every school; keep the heads of this request's school.
        principals = budget_holders_for_request(principals, requisition)
    school = request_school(requisition)
    return rule, covered_reviewers(principals, school=school, excluded=excluded_approver_ids(level, requisition))


def covered_assignments(principals, *, school='', area='requests', excluded=(), now=None):
    today = organisation_date(now) if now else organisation_today()
    excluded = set(excluded)
    principals = [u for u in principals if u.is_active and u.pk not in excluded]
    scopes = {'', 'all', 'all schools', 'all approvals'}
    if area == 'requests':
        scopes.update({'procurement approvals', 'requisition approvals'})
    if school:
        scopes.add(school.strip().casefold())
    rules = list(Delegation.objects.filter(
        delegator_id__in=[u.pk for u in principals], is_active=True,
        delegate__is_active=True, start_date__lte=today, end_date__gte=today,
    ).select_related('delegate').order_by('-start_date', '-pk'))
    assignments = []
    for principal in principals:
        matching = [rule for rule in rules if rule.delegator_id == principal.pk
            and rule.scope.strip().casefold() in scopes and rule.delegate_id not in excluded]
        matching.sort(key=lambda rule: rule.scope.strip().casefold() == school.strip().casefold() if school else False, reverse=True)
        rule = matching[0] if matching else None
        assignments.append((principal, rule.delegate if rule else principal, rule))
    return assignments


def covered_reviewers(principals, **kwargs):
    return list({actor.pk: actor for _, actor, _ in covered_assignments(principals, **kwargs)}.values())


def record_cover(request, instance, assignments):
    from audit.services import record_audit
    for principal, actor, rule in assignments:
        if actor.pk == request.user.pk and rule:
            record_audit(action='other', module='approvals', request=request, instance=instance,
                details=f'{actor.get_username()} acted for {principal.get_username()} under delegation {rule.pk}.',
                changes={'delegation': {'from': principal.pk, 'to': actor.pk}})
