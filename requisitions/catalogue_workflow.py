"""Versioned, line-scoped catalogue workflow. No legacy records are rerouted."""
from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError, APIException

from audit.services import record_audit
from configuration.models import FinancialYear
from configuration.services import organisation_today
from departments.models import DepartmentMembership
from departments.reviewers import request_department_q, task_reviewer_q
from shared_auth.grants import (
    APPROVE_PERMISSION, REQUEST_ALL_SCHOOLS_PERMISSION, REQUEST_ALL_SHOPS_PERMISSION, REVIEW_PERMISSION,
    assignable_staff, has_pms_permission, organisation_approvers,
)
from .models import (
    Requisition, RequisitionItem, OrganisationBudget, CatalogueApprovalGroup,
    CatalogueReviewTask, CatalogueEscalation, CatalogueWorkflowDecision,
)

ZERO = Decimal('0.00')


class WorkflowConflict(APIException):
    status_code = 409
    default_detail = 'This request changed. Refresh it before continuing.'


def grant_users(permission):
    return assignable_staff(permission).distinct()


def destination_allowed(user, school=None, shop=None, section=None):
    if not user or not user.is_active:
        return False
    if school and shop:
        return False
    if section and (not school or section.school_id != school.pk):
        return False
    memberships = DepartmentMembership.objects.filter(user=user, is_active=True)
    if shop:
        return memberships.filter(shop=shop).exists() or has_pms_permission(user, REQUEST_ALL_SHOPS_PERMISSION)
    if school and school.is_active and not school.activation_pending:
        if has_pms_permission(user, REQUEST_ALL_SCHOOLS_PERMISSION):
            return True
        scope = Q(school=school)
        if school.physical_campus_id:
            scope |= Q(school__isnull=True, physical_campus_id=school.physical_campus_id)
        assigned = memberships.filter(shop__isnull=True).filter(scope)
        if section:
            assigned = assigned.filter(Q(section__isnull=True) | Q(section=section))
        return assigned.exists() or user.pk == school.owner_id
    return False


def validate_destination(req, user):
    if not req.school_id and not req.shop_id:
        raise ValidationError({'destination': 'Choose the school or shop for this request.'})
    if not destination_allowed(user, req.school, req.shop, req.section):
        raise PermissionDenied('Choose a school, shop and section assigned to you.')


def find_budget(req, lock=False):
    today = organisation_today()
    budgets = OrganisationBudget.objects.filter(
        school_id=req.school_id, shop_id=req.shop_id, approved=True,
        financial_year__is_closed=False,
        financial_year__start_date__lte=today, financial_year__end_date__gte=today,
    )
    if lock:
        budgets = budgets.select_for_update()
    records = list(budgets[:2])
    if len(records) != 1:
        pending = OrganisationBudget.objects.filter(
            school_id=req.school_id, shop_id=req.shop_id,
            financial_year__is_closed=False,
            financial_year__start_date__lte=today, financial_year__end_date__gte=today,
            approved=False,
        ).first()
        if pending:
            raise ValidationError({'budget': 'A budget already exists for this school or shop and financial year, but Finance approval is still pending.'})
        raise ValidationError({'budget': 'Set up one approved school or shop budget for the current financial year.'})
    return records[0]


def optional_budget(req, lock=False):
    """The approved school/shop budget, or None: requests do not need one."""
    try:
        budget = find_budget(req, lock=lock)
    except ValidationError:
        return None
    validate_budget_cutover(budget)
    return budget


def lock_budget(budget_id):
    if budget_id:
        OrganisationBudget.objects.select_for_update().get(pk=budget_id)


def budget_figures(budget):
    held = budget.catalogueapprovalgroup_set.aggregate(total=Sum('reserved_amount'))['total'] or ZERO
    spent = sum((group.fulfilment_request.payments.aggregate(total=Sum('amount'))['total'] or ZERO
                 for group in budget.catalogueapprovalgroup_set.filter(fulfilment_request__isnull=False)), ZERO)
    legacy = legacy_usage(budget)
    held += legacy['held']
    spent += legacy['spent']
    return {'amount': str(budget.amount), 'spent': str(spent),
            'reserved': str(max(ZERO, held - spent)), 'available': str(budget.amount - held)}


def legacy_usage(budget):
    """Scoped historic requests consume the same pool; fulfilment children are counted by groups."""
    from configuration.services import filter_organisation_dates
    requests = Requisition.objects.filter(routing_mode='legacy', catalogue_parent__isnull=True,
        school_id=budget.school_id, shop_id=budget.shop_id, submitted_at__isnull=False)
    requests = filter_organisation_dates(requests, 'submitted_at', {
        'date_from': budget.financial_year.start_date, 'date_to': budget.financial_year.end_date})
    held, spent = ZERO, ZERO
    for req in requests.prefetch_related('items', 'payments'):
        paid = sum((payment.amount for payment in req.payments.all()), ZERO)
        spent += paid
        if req.status in ('APPROVED', 'RECEIVED', 'DELIVERED', 'VERIFIED', 'DISPUTED') or (
            req.status == 'SUBMITTED' and req.budget_reserved_amount is not None):
            value = req.budget_reserved_amount
            if value is None:
                value = sum(((row.estimated_unit_cost or ZERO) * row.quantity for row in req.items.all()), ZERO)
            held += max(paid, value)
        else:
            held += paid
    return {'held': held, 'spent': spent}


def validate_budget_cutover(budget):
    """Do not guess which new pool should absorb an unscoped historic commitment."""
    from configuration.services import filter_organisation_dates
    unknown = Requisition.objects.filter(routing_mode='legacy', catalogue_parent__isnull=True,
        school__isnull=True, shop__isnull=True, submitted_at__isnull=False).filter(
        Q(budget_reserved_amount__gt=0) | Q(status__in=['APPROVED', 'RECEIVED', 'DELIVERED', 'VERIFIED', 'DISPUTED']) | Q(payments__isnull=False))
    unknown = filter_organisation_dates(unknown, 'submitted_at', {
        'date_from': budget.financial_year.start_date, 'date_to': budget.financial_year.end_date})
    if unknown.exists():
        raise ValidationError({'budget': 'Reconcile existing commitments without a school or shop before using the new organisation budgets.'})


def general_reviewer_q(req, classification, department_id):
    """Reviewers of this class for the request's school or shop, narrowed to its department if it names one."""
    return task_reviewer_q(None, classification, req.school, req.shop) & request_department_q(
        department_id, req.school if not req.shop_id else None)


def eligible_reviewers(task):
    req = task.group.requisition
    if task.reviewer_category_id:
        # Older tasks, from when items were routed by their reviewer category.
        scope = task_reviewer_q(task.department_id, task.group.procurement_class, req.school, req.shop)
    else:
        scope = general_reviewer_q(req, task.group.procurement_class, task.department_id)
    return grant_users(REVIEW_PERMISSION).filter(scope).exclude(pk=req.requester_id)


CLASS_LABELS = {'academic': 'academic', 'non_academic': 'non-academic', 'shop_services': 'shop'}


def general_review_missing_message(req, classification):
    place = req.shop.name if req.shop_id else (req.school.name if req.school_id else 'this school or shop')
    kind = CLASS_LABELS.get(classification, classification)
    if req.department_id:
        place = f'{req.department.name} at {place}'
    covering = grant_users(REVIEW_PERMISSION).filter(general_reviewer_q(req, classification, req.department_id))
    if covering.filter(pk=req.requester_id).exists():
        return (f"You are the only reviewer of {kind} requests for {place}, and you can't review your own request. "
                f"Ask an administrator to place another reviewer of {kind} requests at {place} in GreenHill Auth.")
    return (f"No reviewer of {kind} requests is assigned to {place}, so this request can't be reviewed yet. "
            f"Ask an administrator to place a reviewer of {kind} requests at {place} in GreenHill Auth.")


def general_review_available(req, classification):
    """Whether someone other than the requester can review this class of the request's items."""
    return grant_users(REVIEW_PERMISSION).filter(
        general_reviewer_q(req, classification, req.department_id),
    ).exclude(pk=req.requester_id).exists()


def request_classifications(req):
    """The classes of request ``req`` holds: one per approval group, else its own."""
    classes = set(req.approval_groups.values_list('procurement_class', flat=True))
    if not classes:
        classes = {'shop_services'} if req.shop_id else ({req.classification} if req.classification else set())
    return sorted(classes)


def scope_approvers(req, classifications=None):
    """Approvers for the request's school or shop (Approver role + linked there),
    and approvers linked to no school or shop, who approve for all of them.

    Only those who approve its class of request (academic, non-academic or
    shop) count: ``classifications``, or the request's own. The request's
    department does not narrow them: the Head of Admin approves non-academic
    requests for every department (only its reviewers depend on it).
    """
    from shared_auth.grants import requisition_approvers
    if classifications is None:
        classifications = request_classifications(req)
    if req.shop_id:
        return requisition_approvers(shop=req.shop, classifications=classifications)
    if req.school_id:
        return requisition_approvers(school=req.school, classifications=classifications)
    return get_user_model().objects.none()


def group_approvers(group):
    """Everyone who may decide ``group``: approvers of its class for the scope, except the requester."""
    req = group.requisition
    return scope_approvers(req, [group.procurement_class]).exclude(pk=req.requester_id)


def check_classification(req, classification):
    if req.shop_id:
        if classification != 'shop_services':
            raise ValidationError('Shop requests require the Shop services classification.')
    elif classification not in ('academic', 'non_academic'):
        raise ValidationError('School requests require Academic or Non-academic classification.')


def resolve_lines(req, rows=None, budget=None):
    from catalogue.services import published_items
    from catalogue.availability import items_for, request_pairs
    rows = list(rows if rows is not None else req.items.select_related('catalogue_item'))
    # Every published item is open to every school and shop.
    allowed = set(items_for(published_items(), request_pairs(None, req.school)).values_list('pk', flat=True))
    prices = dict(budget.prices.values_list('catalogue_item_id', 'unit_cost')) if budget else {}
    # Items carry no classification: a shop request is Shop services, and a
    # school request's own classification decides every line (older drafts
    # without one fall back to each line's).
    request_class = 'shop_services' if req.shop_id else req.classification
    results, issues = [], []
    for line_index, line in enumerate(rows):
        errors = []
        item = line.catalogue_item
        classification, category = '', None
        if item is None:
            # An item not in the catalogue: the requester names it and says how it
            # is used; it gets the general review, like an item without a category.
            if not line.custom_name.strip():
                errors.append('Name the item or service you need.')
            classification = request_class or line.requested_classification
            if classification not in ('academic', 'non_academic', 'shop_services'):
                errors.append('Choose whether this request is academic or non-academic.')
        elif item.pk not in allowed:
            errors.append('This catalogue item is unavailable for the selected school or shop.')
        else:
            classification = request_class or line.requested_classification
            # Items no longer choose who reviews them: the request's class,
            # school or shop and department do (see general_reviewer_q).
            from catalogue.units import normalize_unit
            if normalize_unit(line.unit) != normalize_unit(item.unit):
                errors.append('Use the catalogue unit of measure for this line.')
            if classification not in ('academic', 'non_academic', 'shop_services'):
                errors.append('Choose whether this request is academic or non-academic.')
            if (line.item_type or item.type) != item.type:
                errors.append('Goods/services type must match the catalogue item.')
        # The line's own estimate, else the school budget's price, else the catalogue item's price.
        cost = line.estimated_unit_cost if line.estimated_unit_cost is not None else prices.get(line.catalogue_item_id)
        if cost is None and item is not None:
            cost = item.unit_price
        # A line without an estimate is allowed and counts as zero.
        if cost is not None and cost <= 0:
            errors.append('An estimated price must be more than zero.')
        if classification:
            try:
                check_classification(req, classification)
            except ValidationError as exc:
                errors.extend(str(message) for message in exc.detail)
        if line.quantity < 1:
            errors.append('Quantity or service duration must be positive.')
        results.append({'line': line, 'classification': classification, 'category': category,
                        'unit_cost': cost if cost and cost > 0 else None,
                        'amount': (cost if cost and cost > 0 else ZERO) * line.quantity})
        if errors:
            issues.append({'line_id': line.pk, 'line_index': line_index, 'messages': errors})
    if not rows:
        issues.append({'line_id': None, 'messages': ['Add at least one item.']})
    return results, issues


def staffing_gaps(req, resolved, levels=()):
    """Who is missing to review or approve this request, as warnings.

    Missing staff never block a request: it is submitted and waits until
    someone holds the role. Reviewers and approvers attached to no school or
    shop act for all of them, so they fill any gap.
    """
    gaps = []
    others = lambda users: users.exclude(pk=req.requester_id).exists()
    departments = {row['category'].department_id for row in resolved if row['category']}
    for department_id in sorted(departments):
        rows = [row for row in resolved if row['category'] and row['category'].department_id == department_id]
        classes = sorted({row['classification'] for row in rows if row['classification']}) or ['']
        if not any(others(grant_users(REVIEW_PERMISSION).filter(task_reviewer_q(department_id, value, req.school, req.shop)))
                   for value in classes):
            gaps.append(f'No reviewer other than you can review {rows[0]["category"].name} yet. The request waits until one is assigned.')
    for classification in sorted({row['classification'] for row in resolved if row['category'] is None and row['classification']}):
        if not general_review_available(req, classification):
            gaps.append(general_review_missing_message(req, classification))
    for classification in sorted({row['classification'] for row in resolved if row['classification']}):
        if not others(scope_approvers(req, [classification])):
            kind = CLASS_LABELS.get(classification, classification)
            gaps.append(f'No approver of {kind} requests other than you covers this school/shop yet. The request waits until '
                        'someone has that approval role in GreenHill Auth, linked to it or to no school or shop.')
    try:
        validate_escalation_candidates(req, levels)
    except ValidationError:
        gaps.append('Not enough approvers hold the higher approval role yet. The request waits until they are assigned.')
    return gaps


FINANCE_LEVEL_ROLE = r'^\s*finance( officer)?\s*$'


def default_finance_level():
    """The Finance check every catalogue request passes after school approval.

    UAT 22 Dec: the default route is Reviewer -> Approver -> Finance ->
    Procurement. Finance confirms the budget before Procurement sources the
    items. Set CATALOGUE_FINANCE_STEP=False to skip it.
    """
    from django.conf import settings
    from approvals.models import ApprovalLevel
    if not getattr(settings, 'CATALOGUE_FINANCE_STEP', True):
        return None
    level = ApprovalLevel.objects.filter(is_active=True, role__iregex=FINANCE_LEVEL_ROLE).order_by('order', 'pk').first()
    if level:
        return level
    if ApprovalLevel.objects.filter(role__iregex=FINANCE_LEVEL_ROLE).exists():
        return None  # An administrator switched the Finance level off.
    return ApprovalLevel.objects.create(
        name='Finance budget check', role='Finance', order=0,
        description='Finance confirms the budget before Procurement sources a catalogue request.',
    )


def required_escalations(req, total):
    """Use the configured matrix and route; never apply thresholds to split totals."""
    from approvals.models import ApprovalRule, ApprovalLevel
    from .services import resolve_workflow_route, _approval_stages, is_department_head_level, is_budget_holder_level
    levels = {}
    for rule in ApprovalRule.objects.filter(is_active=True, level__is_active=True).select_related('level'):
        role = rule.level.role.casefold()
        if not any(word in role for word in ('cfo', 'chief financial', 'board', 'committee')):
            continue
        if rule.min_amount <= total and (rule.max_amount is None or total <= rule.max_amount):
            # Method-specific rules cannot safely be skipped before procurement chooses a method.
            levels[rule.level_id] = max(levels.get(rule.level_id, 1), rule.required_approvals)
    route = resolve_workflow_route(req)
    if route:
        req.workflow_route = route
        for stage in _approval_stages(req):
            if not is_department_head_level(stage.approval_level) and not is_budget_holder_level(stage.approval_level):
                levels.setdefault(stage.approval_level_id, 1)
    caps = ApprovalLevel.objects.filter(is_active=True, approval_limit__isnull=False,
        role__iregex=r'budget holder|head of school|head of admin|general manager|^approver$')
    if any(total > level.approval_limit for level in caps) and not levels:
        raise ValidationError({'approval_limits': 'The whole request exceeds configured authority. Configure the higher approval route before submitting.'})
    if levels:
        required = list(ApprovalLevel.objects.filter(pk__in=levels).order_by('order', 'pk'))
        final_order = required[-1].order
        if any(level.order == final_order and level.approval_limit is not None and total > level.approval_limit for level in required):
            raise ValidationError({'approval_limits': 'The configured higher approval stages do not cover the whole request total.'})
    finance = default_finance_level()
    if finance and not ApprovalLevel.objects.filter(pk__in=levels, role__iregex=FINANCE_LEVEL_ROLE).exists():
        levels[finance.pk] = 1
    return levels


def preview(req, user):
    if req.status != 'DRAFT':
        raise ValidationError('Routing preview is for drafts. Submitted requests expose their saved workflow.')
    validate_destination(req, user)
    setup_issues = []
    try:
        budget = optional_budget(req)
    except ValidationError as exc:
        budget = None
        setup_issues.append(exc.detail)
    rows, issues = resolve_lines(req, budget=budget)
    total = sum((row['amount'] for row in rows), ZERO)
    try:
        levels = required_escalations(req, total)
    except ValidationError as exc:
        setup_issues.append(exc.detail)
        levels = {}
    if budget and total > Decimal(budget_figures(budget)['available']):
        setup_issues.append({'budget': 'The school/shop budget cannot cover this request.'})
    return {'ready': not issues and not setup_issues, 'revision': req.catalogue_revision,
        'total': str(total), 'issues': issues, 'setup_issues': setup_issues,
        'warnings': staffing_gaps(req, rows, levels),
        'lines': [{'line_id': row['line'].pk, 'procurement_class': row['classification'],
                   'reviewer_category': row['category'].pk if row['category'] else None,
                   'reviewer_department': row['category'].department_id if row['category'] else req.department_id,
                   'amount': str(row['amount'])} for row in rows],
        'higher_approvals': [{'level': level, 'required_approvals': count} for level, count in levels.items()]}


def record(req, actor, action, *, group=None, task=None, escalation=None, reason='', details=None):
    CatalogueWorkflowDecision.objects.create(requisition=req, actor=actor, action=action,
        revision=req.catalogue_revision, group=group, task=task, escalation=escalation,
        reason=reason, details=details or {})
    record_audit(action='update', module='requisitions', request=SimpleNamespace(user=actor, META={}), instance=req,
        details=f'Catalogue workflow: {action} by user {actor.pk}.', changes=details or {})
    if action in ('return', 'reject'):
        from notifications.services import notify_user
        from notifications.models import NotificationEvent
        notify_user(req.requester, event=NotificationEvent.GENERAL,
            title='Request items need correction' if action == 'return' else 'Request items rejected',
            message=f'{req.title}: {reason}', related=req,
            deduplication_key=f'catalogue-decision:{req.pk}:{req.catalogue_revision}:{group.pk if group else "higher"}:{task.pk if task else "approval"}:{action}')


def validate_escalation_candidates(req, levels):
    for level, count in levels.items():
        from approvals.models import ApprovalLevel
        from .catalogue_workflow_api import higher_candidates
        approval_level = ApprovalLevel.objects.get(pk=level)
        candidates = higher_candidates(approval_level).exclude(pk=req.requester_id)
        if candidates.count() < count:
            raise ValidationError({'higher_approvals': 'Assign enough eligible independent approvers for the configured higher approval stage.'})


def set_escalations(req, total):
    # Missing higher approvers do not block: the stage waits for them.
    levels = required_escalations(req, total)
    for level, count in levels.items():
        CatalogueEscalation.objects.create(requisition=req, revision=req.catalogue_revision,
                                          level_id=level, required_approvals=count)


def build_group(req, resolved, budget, *, group=None):
    classification = resolved[0]['classification']
    amount = sum((entry['amount'] for entry in resolved), ZERO)
    if budget:
        other = (budget.catalogueapprovalgroup_set.exclude(pk=group.pk if group else None).aggregate(total=Sum('reserved_amount'))['total'] or ZERO) + legacy_usage(budget)['held']
        if other + amount > budget.amount:
            raise ValidationError({'budget': 'Insufficient school/shop budget after other reservations.'})
    if group is None:
        group = CatalogueApprovalGroup(requisition=req, procurement_class=classification, budget=budget)
    group.revision = req.catalogue_revision
    # Nothing is reserved without a budget.
    group.reserved_amount = amount if budget else ZERO
    group.approver_id, group.status, group.reason = None, 'REVIEW', ''
    group.claimed_by, group.claimed_at = None, None
    group.save()
    group.review_tasks.update(status='CANCELLED')
    # One review per group, by reviewers of its class (and the request's department, if set).
    for entry in resolved:
        category, line = entry['category'], entry['line']
        if category:
            task, _ = CatalogueReviewTask.objects.get_or_create(group=group, reviewer_category=category,
                defaults={'department': category.department})
        else:
            task = (CatalogueReviewTask.objects.filter(group=group, reviewer_category__isnull=True).first()
                    or CatalogueReviewTask.objects.create(group=group, revision=group.revision, department=req.department))
        if task.revision != group.revision or task.status == 'CANCELLED':
            task.revision, task.status, task.claimed_by, task.claimed_at, task.reason = group.revision, 'OPEN', None, None, ''
            task.department = category.department if category else req.department
            task.save()
        line.procurement_class, line.reviewer_category = classification, category
        line.reviewer_department = category.department if category else req.department
        line.estimated_unit_cost, line.approval_group, line.review_task = entry['unit_cost'], group, task
        line.item_type = line.catalogue_item.type if line.catalogue_item_id else (line.item_type or req.request_type)
        line.save()
    return group


def notify_group_ready(req, group, message):
    from notifications.services import notify_user
    from notifications.models import NotificationEvent
    for approver in group_approvers(group):
        notify_user(approver, event=NotificationEvent.APPROVAL_REQUEST,
            title='School/shop group ready for approval', message=f'{req.title}: {message}', related=req,
            deduplication_key=f'catalogue-group:{group.pk}:{group.revision}:{approver.pk}')


def require_specifications(lines):
    """Reviewers judge the specification, so no line reaches them without one."""
    missing = [line.display_name for line in lines if not (line.notes.strip() or line.custom_details.strip())]
    if missing:
        raise ValidationError({'items': f"Describe the specification for: {', '.join(missing)}. "
                                        'Request clarification if you are not sure.'})


@transaction.atomic
def submit(req, user):
    req = Requisition.objects.select_for_update().get(pk=req.pk)
    if req.requester_id != user.pk or req.routing_mode != 'catalogue' or req.status != 'DRAFT':
        raise PermissionDenied('Only the requester can submit their catalogue draft.')
    validate_destination(req, user)
    if req.approval_groups.exists():
        raise WorkflowConflict()
    budget = optional_budget(req, lock=True)
    resolved, issues = resolve_lines(req, budget=budget)
    if issues:
        raise ValidationError({'routing_issues': issues})
    from .services import requisition_item_type_error
    error = requisition_item_type_error(req.request_type, [(entry['line'].item_type, entry['line'].catalogue_item) for entry in resolved])
    if error:
        raise ValidationError({'items': error})
    require_specifications(entry['line'] for entry in resolved)
    if not req.title.strip() or not req.request_type or not req.required_date:
        raise ValidationError('Provide a title, request type and required date.')
    from .services import apply_emergency_deadline_policy
    apply_emergency_deadline_policy(req)
    req.catalogue_revision += 1
    groups = defaultdict(list)
    for entry in resolved:
        groups[entry['classification']].append(entry)
    built = [build_group(req, entries, budget) for entries in groups.values()]
    set_escalations(req, sum((entry['amount'] for entry in resolved), ZERO))
    req.status, req.submitted_at, req.current_level = 'SUBMITTED', timezone.now(), None
    req.budget_reserved_amount = sum((group.reserved_amount for group in built), ZERO) or None
    req.save()
    record(req, user, 'submit')
    notify_tasks(req)
    return req


REVIEW_ALERT_TITLE = 'Catalogue review required'
# The title alerts had while items were reviewed by reviewer category; still closed with the new ones.
REVIEW_ALERT_TITLES = (REVIEW_ALERT_TITLE, 'Catalogue category review required')


def review_alert_message(req, task):
    if task.reviewer_category_id:  # an older task, from when items had reviewer categories
        return f'{req.title}: review category {task.reviewer_category.name}.'
    return f'{req.title}: review this request.'


def notify_tasks(req):
    from notifications.services import notify_users
    from notifications.models import NotificationEvent
    for task in CatalogueReviewTask.objects.filter(group__requisition=req, status='OPEN').select_related('group__requisition'):
        notify_users(list(eligible_reviewers(task)), title=REVIEW_ALERT_TITLE,
            event=NotificationEvent.APPROVAL_REQUEST,
            message=review_alert_message(req, task), related=req,
            deduplication_key=f'catalogue-review:{task.pk}:{task.revision}')


@transaction.atomic
def claim_task(task_id, user):
    # All transitions take request -> budget -> task/group locks in that order.
    seed = CatalogueReviewTask.objects.select_related('group').get(pk=task_id)
    req = Requisition.objects.select_for_update().get(pk=seed.group.requisition_id)
    task = CatalogueReviewTask.objects.select_for_update().select_related('group__requisition').get(pk=task_id)
    if not eligible_reviewers(task).filter(pk=user.pk).exists():
        raise PermissionDenied('You are not an eligible reviewer for this category.')
    if task.group.status != 'REVIEW' or task.status not in ('OPEN', 'CLAIMED'):
        raise WorkflowConflict('This review task is no longer open.')
    peers = CatalogueReviewTask.objects.filter(group__requisition=req,
        reviewer_category_id=task.reviewer_category_id, group__status='REVIEW', status__in=['OPEN', 'CLAIMED'])
    for peer in peers.select_related('group__requisition'):
        if peer.claimed_by_id not in (None, user.pk) and eligible_reviewers(peer).filter(pk=peer.claimed_by_id).exists():
            raise WorkflowConflict('Another reviewer has claimed this category for this request.')
    if task.claimed_by_id == user.pk:
        return task
    task.claimed_by, task.claimed_at, task.status = user, timezone.now(), 'CLAIMED'
    task.save()
    peers.exclude(pk=task.pk).update(claimed_by=user, claimed_at=task.claimed_at, status='CLAIMED')
    record(req, user, 'claim', group=task.group, task=task)
    return task


def decision_status(action, reason):
    mapping = {'approve': 'APPROVED', 'return': 'RETURNED', 'reject': 'REJECTED'}
    if action not in mapping or (action != 'approve' and not reason.strip()):
        raise ValidationError('Choose approve, return or reject. Return/reject require a reason.')
    return mapping[action]


@transaction.atomic
def decide_task(task_id, user, action, reason, revision):
    seed = CatalogueReviewTask.objects.select_related('group').get(pk=task_id)
    req = Requisition.objects.select_for_update().get(pk=seed.group.requisition_id)
    lock_budget(seed.group.budget_id)
    task = CatalogueReviewTask.objects.select_for_update().select_related('group__requisition').get(pk=task_id)
    if task.claimed_by_id != user.pk or not eligible_reviewers(task).filter(pk=user.pk).exists():
        raise PermissionDenied('Only the eligible reviewer who claimed this task can decide it.')
    if task.status != 'CLAIMED' or task.group.status != 'REVIEW' or revision != task.revision:
        raise WorkflowConflict()
    task.status, task.reason = decision_status(action, reason), reason
    task.save()
    group = task.group
    if action != 'approve':
        group.status, group.reason, group.reserved_amount = task.status, reason, ZERO
        group.review_tasks.exclude(pk=task.pk).exclude(status='APPROVED').update(status='CANCELLED')
    elif not group.review_tasks.exclude(status__in=['APPROVED', 'CANCELLED']).exists():
        group.status = 'PENDING'
    group.save()
    record(req, user, action, group=group, task=task, reason=reason)
    if not CatalogueReviewTask.objects.filter(group__requisition=req, status__in=['OPEN', 'CLAIMED']).exists():
        # No review is left on this request: close the "review required" alerts.
        from notifications.models import Notification
        Notification.objects.filter(related_type=req._meta.label, related_id=str(req.pk), resolved_at__isnull=True,
            title__in=REVIEW_ALERT_TITLES).update(resolved_at=timezone.now())
    if group.status == 'PENDING':
        notify_group_ready(req, group, f'reviews are complete for {group.procurement_class}.')
    refresh_request(req)
    return task


def refresh_request(req):
    groups = list(req.approval_groups.all())
    req.budget_reserved_amount = sum((group.reserved_amount for group in groups), ZERO) or None
    escalations_done = not req.catalogue_escalations.filter(revision=req.catalogue_revision).exclude(status='APPROVED').exists()
    if groups and all(group.status == 'REJECTED' for group in groups):
        req.status = 'REJECTED'
    elif groups and all(group.status in ('APPROVED', 'REJECTED') for group in groups) and escalations_done:
        req.status = 'COMPLETED' if any(group.status == 'APPROVED' for group in groups) else 'REJECTED'
    else:
        req.status = 'SUBMITTED'
    req.save(update_fields=['budget_reserved_amount', 'status', 'updated_at'])
    if escalations_done:
        created = [child for child in (fulfil_group(group) for group in groups if group.status == 'APPROVED') if child]
        if created:
            notify_procurement(req, created)
    else:
        from notifications.services import notify_user
        from notifications.models import NotificationEvent
        from .catalogue_workflow_api import higher_candidates
        if any(group.status == 'APPROVED' for group in groups):
            for escalation in req.catalogue_escalations.filter(revision=req.catalogue_revision, status='PENDING').select_related('level'):
                if req.catalogue_escalations.filter(revision=req.catalogue_revision, level__order__lt=escalation.level.order).exclude(status='APPROVED').exists():
                    continue
                for user in higher_candidates(escalation.level).exclude(pk=req.requester_id):
                    notify_user(user, event=NotificationEvent.APPROVAL_REQUEST, title='Higher catalogue approval required',
                        message=f'{req.title}: review the whole-request total for {escalation.level.name}.', related=req,
                        deduplication_key=f'catalogue-higher:{escalation.pk}:{req.catalogue_revision}')


def fulfil_group(group):
    """Approved subrequests let existing sourcing/order/contract APIs consume only eligible lines."""
    if Requisition.objects.filter(fulfilment_group=group).exists():
        return None
    parent = group.requisition
    rows = list(group.lines.all())
    types = {row.item_type for row in rows}
    suffix = f" ({group.procurement_class.replace('_', '-', 1).replace('shop-', 'shop ').capitalize()})"
    child = Requisition.objects.create(requester=parent.requester, title=f'{parent.title[:255-len(suffix)]}{suffix}',
        catalogue_parent=parent, fulfilment_group=group, school=parent.school, shop=parent.shop,
        classification=parent.classification,
        section=parent.section, department=parent.department, request_type=next(iter(types)) if len(types) == 1 else 'mixed',
        required_date=parent.required_date, justification=parent.justification,
        is_emergency=parent.is_emergency, emergency_justification=parent.emergency_justification,
        submitted_at=parent.submitted_at, status='APPROVED', budget_reserved_amount=None)
    for row in rows:
        RequisitionItem.objects.create(requisition=child, catalogue_item=row.catalogue_item,
            custom_name=row.custom_name, custom_details=row.custom_details,
            item_type=row.item_type, purpose=row.purpose, requested_classification=row.requested_classification,
            procurement_class=row.procurement_class, reviewer_category=row.reviewer_category,
            reviewer_department=row.reviewer_department, quantity=row.quantity,
            estimated_unit_cost=row.estimated_unit_cost, unit=row.unit, notes=row.notes)
    return child


def notify_procurement(req, children):
    """Approved (and Finance-checked) requests reach Procurement at once."""
    from django.db import transaction as db_transaction
    from notifications.services import notify_users
    from notifications.models import NotificationEvent
    from shared_auth.grants import PROCUREMENT_OFFICER_PERMISSION, users_with_permission

    def send():
        recipients = users_with_permission(PROCUREMENT_OFFICER_PERMISSION).exclude(pk=req.requester_id).distinct()
        for child in children:
            notify_users(recipients, event=NotificationEvent.APPROVAL_REQUEST,
                title='Approved request ready for sourcing',
                message=f'{child.title} is approved and waiting for Procurement to choose how to source it.',
                related=child)
        from notifications.services import notify_user
        notify_user(req.requester, event=NotificationEvent.GENERAL, title='Request approved',
            message=f'{req.title} is approved and with Procurement, who will source the items.',
            related=req, deduplication_key=f'catalogue-approved:{req.pk}:{req.catalogue_revision}')
    db_transaction.on_commit(send)


def validate_fulfilment(req, amount=None, kind=None):
    if not req.fulfilment_group_id:
        return
    group = CatalogueApprovalGroup.objects.select_related('budget__financial_year').get(pk=req.fulfilment_group_id)
    if group.status != 'APPROVED' or (group.budget_id and not group.budget.approved):
        raise ValidationError('This fulfilment group is not approved and funded.')
    approved_lines = group.lines.filter(item_type=kind) if kind else group.lines.all()
    ceiling = sum(((row.estimated_unit_cost or ZERO) * row.quantity for row in approved_lines), ZERO)
    if amount is None:
        amount = sum(((row.estimated_unit_cost or ZERO) * row.quantity for row in req.items.all()), ZERO)
    from .award_budget import revised_amount
    revised = revised_amount(req)
    if revised:
        ceiling = max(ceiling, revised)
    if amount > ceiling:
        raise ValidationError('The procurement value exceeds the approved lines. If the award is above them, ask Finance to approve the higher award amount first.')


@transaction.atomic
def claim_group(group_id, user):
    """An approver takes the group's decision; others see who has it."""
    seed = CatalogueApprovalGroup.objects.get(pk=group_id)
    req = Requisition.objects.select_for_update().get(pk=seed.requisition_id)
    lock_budget(seed.budget_id)
    group = CatalogueApprovalGroup.objects.select_for_update().get(pk=group_id)
    approvers = group_approvers(group)
    if user.pk == req.requester_id or not approvers.filter(pk=user.pk).exists():
        raise PermissionDenied('Only an approver linked to this school or shop may claim this approval.')
    if group.status != 'PENDING':
        raise WorkflowConflict('This approval is no longer waiting for a decision.')
    if group.claimed_by_id == user.pk:
        return group
    if group.claimed_by_id and approvers.filter(pk=group.claimed_by_id).exists():
        raise WorkflowConflict('Another approver has claimed this approval.')
    group.claimed_by, group.claimed_at = user, timezone.now()
    group.save(update_fields=['claimed_by', 'claimed_at'])
    record(req, user, 'claim', group=group)
    return group


@transaction.atomic
def decide_group(group_id, user, action, reason, revision):
    seed = CatalogueApprovalGroup.objects.get(pk=group_id)
    req = Requisition.objects.select_for_update().get(pk=seed.requisition_id)
    lock_budget(seed.budget_id)
    group = CatalogueApprovalGroup.objects.select_for_update().get(pk=group_id)
    if user.pk == req.requester_id or not group_approvers(group).filter(pk=user.pk).exists():
        raise PermissionDenied('Only an approver linked to this school or shop may decide this group.')
    if group.status != 'PENDING' or revision != group.revision:
        raise WorkflowConflict()
    if group.claimed_by_id != user.pk:
        raise PermissionDenied('Claim this approval before deciding it.')
    # The group has no fixed approver; record who decided it.
    group.approver = user
    group.status, group.reason = decision_status(action, reason), reason
    if action != 'approve':
        group.reserved_amount = ZERO
    group.save()
    record(req, user, action, group=group, reason=reason)
    refresh_request(req)
    return group


@transaction.atomic
def decide_escalation(escalation_id, user, action, reason, revision):
    seed = CatalogueEscalation.objects.get(pk=escalation_id)
    req = Requisition.objects.select_for_update().get(pk=seed.requisition_id)
    escalation = CatalogueEscalation.objects.select_for_update().select_related('level').get(pk=escalation_id)
    from .catalogue_workflow_api import higher_actor
    if user.pk == req.requester_id or not escalation.level.is_active or not higher_actor(escalation.level, user):
        raise PermissionDenied('This higher approval is not assigned to your role.')
    if req.catalogue_revision != revision or escalation.revision != revision or escalation.status != 'PENDING':
        raise WorkflowConflict()
    if not req.approval_groups.filter(status='APPROVED').exists():
        raise ValidationError('A school/shop approver must approve a group before higher approval.')
    state = decision_status(action, reason)
    if req.catalogue_decisions.filter(escalation=escalation, actor=user).exists():
        raise WorkflowConflict('Your decision is already recorded.')
    earlier = req.catalogue_escalations.filter(revision=revision, level__order__lt=escalation.level.order).exclude(status='APPROVED')
    if earlier.exists():
        raise ValidationError('Complete the preceding higher approval first.')
    record(req, user, action, escalation=escalation, reason=reason)
    count = req.catalogue_decisions.filter(escalation=escalation, action='approve').count()
    if action != 'approve' or count >= escalation.required_approvals:
        escalation.status = state
        escalation.save()
    if action != 'approve':
        for group in req.approval_groups.exclude(status='REJECTED').order_by('pk'):
            lock_budget(group.budget_id)
            if not Requisition.objects.filter(fulfilment_group=group).exists():
                group.status, group.reason, group.reserved_amount = state, reason, ZERO
                group.save()
    refresh_request(req)
    return escalation


@transaction.atomic
def correct_group(group_id, user, data, revision):
    seed = CatalogueApprovalGroup.objects.get(pk=group_id)
    req = Requisition.objects.select_for_update().get(pk=seed.requisition_id)
    budget = OrganisationBudget.objects.select_for_update().get(pk=seed.budget_id) if seed.budget_id else None
    if budget:
        validate_budget_cutover(budget)
    group = CatalogueApprovalGroup.objects.select_for_update().get(pk=group_id)
    if user.pk != req.requester_id:
        raise PermissionDenied('Only the requester may correct a returned group.')
    if group.status != 'RETURNED' or group.revision != revision:
        raise WorkflowConflict('Only the current returned group can be corrected.')
    if not isinstance(data, list) or not 1 <= len(data) <= 2000:
        raise ValidationError({'items': 'Provide between 1 and 2,000 corrected lines.'})
    from .serializers import RequisitionItemSerializer
    existing = {row.pk: row for row in group.lines.all()}
    before = [{'id': row.pk, 'quantity': row.quantity, 'unit_cost': str(row.estimated_unit_cost),
               'catalogue_item': row.catalogue_item_id, 'purpose': row.purpose, 'notes': row.notes} for row in existing.values()]
    kept = set()
    for entry in data:
        line_id = entry.get('id') if isinstance(entry, dict) else None
        if line_id is not None and (type(line_id) is not int or line_id not in existing or line_id in kept):
            raise ValidationError({'items': 'Line IDs must be unique and belong to this returned group.'})
        serializer = RequisitionItemSerializer(existing.get(line_id), data=entry)
        serializer.is_valid(raise_exception=True)
        line = serializer.save(requisition=req, approval_group=group)
        kept.add(line.pk)
    group.lines.exclude(pk__in=kept).delete()
    resolved, issues = resolve_lines(req, rows=group.lines.select_related('catalogue_item'), budget=budget)
    if issues:
        raise ValidationError({'routing_issues': issues})
    require_specifications(row['line'] for row in resolved)
    if any(row['classification'] != group.procurement_class for row in resolved):
        raise ValidationError('Correct the returned classification separately; do not move lines into an approved group.')
    if budget and (not budget.approved or budget.financial_year.is_closed):
        raise ValidationError('The budget is no longer approved and open.')
    req.catalogue_revision += 1
    req.save(update_fields=['catalogue_revision'])
    build_group(req, resolved, budget, group=group)
    total = sum(((row.estimated_unit_cost or ZERO) * row.quantity for row in req.items.all()), ZERO)
    set_escalations(req, total)
    record(req, user, 'correct', group=group, details={'previous_lines': before})
    refresh_request(req)
    notify_tasks(req)
    return group


# Synthetic stage ids: negative, so they never match an approval level's id.
REVIEW_STAGE_ID, APPROVAL_STAGE_ID, PROCUREMENT_STAGE_ID = -1, -2, -3


def approval_stages(req):
    """Where a catalogue request stands, in the order its workflow runs.

    Review (when items need one), the school/shop approval, each higher
    approval of this round by level order (Finance validation, CFO, Board…),
    then Procurement. The older approval-level reviews say nothing about these
    requests, so the request tracker reads this instead.
    """
    decisions = list(req.catalogue_decisions.select_related('actor').order_by('created_at', 'pk'))

    def last(**match):
        found = [item for item in decisions if all(getattr(item, key) == value for key, value in match.items())]
        return found[-1] if found else None

    def stage(stage_id, name, order, role, state, decision=None, comment=''):
        actor = decision.actor if decision else None
        return {'id': stage_id, 'name': name, 'order': order, 'is_parallel': False, 'role': role, 'state': state,
                'approver': (actor.get_full_name().strip() or actor.get_username()) if actor else None,
                'approver_id': actor.pk if actor else None,
                'acted_at': decision.created_at if decision else None,
                'comment': comment or (decision.reason if decision else '')}

    def stopped(statuses):
        return 'rejected' if 'REJECTED' in statuses else 'returned' if 'RETURNED' in statuses else None

    groups = list(req.approval_groups.order_by('pk'))
    group_status = {group.status for group in groups}
    tasks = list(CatalogueReviewTask.objects.filter(group__requisition=req).exclude(status='CANCELLED').order_by('pk'))
    escalations = list(req.catalogue_escalations.filter(revision=req.catalogue_revision)
                       .select_related('level').order_by('level__order', 'pk'))
    rows = []
    order = 0

    if tasks:
        task_status = {task.status for task in tasks}
        if task_status & {'OPEN', 'CLAIMED'}:
            state = 'current'
        else:
            state = stopped(task_status) or 'completed'
        decision = next((item for item in reversed(decisions) if item.task_id), None)
        order += 1
        rows.append(stage(REVIEW_STAGE_ID, 'Review', order, 'Reviewer', state, decision))

    # The approver's own return or rejection; a higher stage's rejection also rejects the groups.
    approver_stop = stopped({group.status for group in groups
                             if group.status in ('RETURNED', 'REJECTED') and group.approver_id
                             and last(group_id=group.pk, task_id=None, escalation_id=None)})
    if 'PENDING' in group_status:
        state = 'current'
    elif 'APPROVED' in group_status:
        state = 'completed'
    elif approver_stop:
        state = approver_stop
    else:
        # Still in review, or returned by a reviewer for correction.
        state = 'not_reached' if req.status == 'REJECTED' else 'upcoming'
    decision = next((item for item in reversed(decisions) if item.group_id and not item.task_id and not item.escalation_id), None)
    order += 1
    rows.append(stage(APPROVAL_STAGE_ID, 'Approval', order, 'Approver', state, decision))

    approved_group = 'APPROVED' in group_status
    blocked = False
    for escalation in escalations:
        if escalation.status == 'APPROVED':
            state = 'completed'
        elif escalation.status in ('REJECTED', 'RETURNED'):
            state = escalation.status.lower()
        elif blocked:
            state = 'not_reached'
        elif approved_group and all(item.status == 'APPROVED' for item in escalations
                                    if item.level.order < escalation.level.order):
            state = 'current'
        else:
            state = 'upcoming'
        if escalation.status in ('REJECTED', 'RETURNED'):
            blocked = True
        order += 1
        rows.append(stage(escalation.level_id, escalation.level.name, order, escalation.level.role, state,
                          last(escalation_id=escalation.pk)))

    if req.status == 'REJECTED' or blocked:
        state = 'not_reached'
    elif req.fulfilment_requests.exists():
        state = 'current'
    else:
        state = 'upcoming'
    order += 1
    # Named Sourcing: a configured higher approval may itself be called Procurement.
    rows.append(stage(PROCUREMENT_STAGE_ID, 'Sourcing', order, 'Procurement', state))
    return rows
