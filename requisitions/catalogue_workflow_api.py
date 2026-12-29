"""Authenticated queues and decisions for category tasks and scope budgets."""
from core.read_cache import cached_read
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import IsRequester, IsNotStoreManager, acts_as_admin
from shared_auth.grants import (APPROVE_PERMISSION, BOARD_PERMISSION, CFO_PERMISSION, FINANCE_REVIEW_PERMISSION,
                                PROCUREMENT_OFFICER_PERMISSION, has_pms_permission, organisation_approvers,
                                step_role_approvers, users_with_permission)
from .models import Requisition, OrganisationBudget, OrganisationBudgetPrice, CatalogueReviewTask, CatalogueApprovalGroup, CatalogueEscalation
from . import catalogue_workflow as workflow
from .holder import current_holder


def higher_candidates(level):
    """Who may decide a configured higher stage: the holders of its role's permission.

    Finance, CFO, Procurement and Board stages have their own duty permission
    (they are not school Approvers). Any other stage needs the approval grant
    and its configured role.
    """
    role = level.role.strip().casefold()
    if 'cfo' in role or 'chief financial' in role:
        return users_with_permission(CFO_PERMISSION).distinct()
    if role in ('finance', 'finance officer'):
        return users_with_permission(FINANCE_REVIEW_PERMISSION).distinct()
    if role in ('procurement', 'procurement officer', 'procurement manager'):
        return users_with_permission(PROCUREMENT_OFFICER_PERMISSION).distinct()
    if 'board' in role or 'committee' in role:
        return users_with_permission(BOARD_PERMISSION).distinct()
    return workflow.grant_users(APPROVE_PERMISSION).filter(
        pk__in=step_role_approvers(level.role).values('pk'),
    ).distinct()


def higher_actor(level, user):
    return bool(user and user.is_active and higher_candidates(level).filter(pk=user.pk).exists())


def reviews_without_task(req, user):
    """View-only access for reviewers to requests whose items skipped review.

    Lines without a review task went straight to the approver; reviewers whose
    schools/shops cover the request may follow them.
    """
    from departments.reviewers import destination_scope_q
    from shared_auth.grants import REVIEW_PERMISSION, request_class_staff
    if req.requester_id == user.pk:
        return False
    skipped = req.items.filter(approval_group__isnull=False, review_task__isnull=True)
    classes = set(skipped.values_list('approval_group__procurement_class', flat=True))
    if not classes:
        return False
    return request_class_staff(REVIEW_PERMISSION, *sorted(classes)).filter(
        destination_scope_q(req.school, req.shop), pk=user.pk,
    ).exists()


def review_scope(req, user):
    """(in scope, tasks the user may review) for the reviewer dashboard."""
    tasks = [task for task in CatalogueReviewTask.objects.filter(group__requisition=req).exclude(status='CANCELLED')
             .select_related('group__requisition')
             if workflow.eligible_reviewers(task).filter(pk=user.pk).exists()]
    return bool(tasks) or reviews_without_task(req, user), tasks


def can_read(req, user):
    if not user or not user.is_active:
        return False
    if req.requester_id == user.pk or acts_as_admin(user):
        return True
    if req.status == 'DRAFT':
        return False
    from core.permissions import is_auditor
    if is_auditor(user):
        return True
    if req.fulfilment_requests.exists() and has_pms_permission(user, PROCUREMENT_OFFICER_PERMISSION):
        return True
    if req.catalogue_decisions.filter(actor=user).exists():
        return True
    if req.approval_groups.filter(approver=user).exists():
        return True
    if req.approval_groups.exclude(status='REVIEW').exists() and workflow.scope_approvers(req).filter(pk=user.pk).exists():
        return True
    if any(workflow.eligible_reviewers(task).filter(pk=user.pk).exists() for task in CatalogueReviewTask.objects.filter(group__requisition=req).select_related('group__requisition')):
        return True
    if reviews_without_task(req, user):
        return True
    return req.approval_groups.filter(status='APPROVED').exists() and any(higher_actor(item.level, user) for item in req.catalogue_escalations.select_related('level').filter(revision=req.catalogue_revision))


PRICE_PERMISSIONS = (
    APPROVE_PERMISSION, BOARD_PERMISSION, CFO_PERMISSION, FINANCE_REVIEW_PERMISSION,
    'pms.finance.access', PROCUREMENT_OFFICER_PERMISSION, 'pms.procurement.manage', 'pms.contract.manage',
    'pms.audit.read', 'pms.budget.hold', 'pms.shops.budget', 'pms.department.head', 'pms.store.manage',
    'pms.system.admin',
)


def sees_prices(req, user):
    """Who sees a catalogue request's prices (UAT 22 Dec, section 1).

    Reviewers check specifications only, so they see no prices. The requester
    sees their own request; approvers see the cost against the budget, and
    Finance, Procurement, the CFO, auditors and administrators need amounts
    for their work.
    """
    from shared_auth.grants import has_any_pms_permission
    if not user or not user.is_authenticated:
        return False
    if req.requester_id == user.pk or acts_as_admin(user):
        return True
    if has_any_pms_permission(user, *PRICE_PERMISSIONS):
        return True
    # Approvers of this request's school or shop, and its higher stages.
    if workflow.scope_approvers(req).filter(pk=user.pk).exists():
        return True
    return any(higher_actor(item.level, user) for item in req.catalogue_escalations.select_related('level'))


def request_budget_summary(req):
    """UAT 22 Dec: approvers read the request cost against the budget available."""
    group = req.approval_groups.select_related('budget__financial_year', 'budget__school', 'budget__shop').exclude(budget=None).first()
    if not group:
        return None
    budget = group.budget
    owner = budget.shop.name if budget.shop_id else (budget.school.name if budget.school_id else '')
    return {'id': budget.pk, 'name': f'{owner} · {budget.financial_year.name}'.strip(' ·'), **workflow.budget_figures(budget)}


def workflow_data(req, user):
    groups, tasks, higher = [], [], []
    prices = sees_prices(req, user)
    is_approver = bool(user and req.requester_id != user.pk
                       and workflow.scope_approvers(req).filter(pk=user.pk).exists())
    for group in req.approval_groups.select_related('claimed_by').order_by('pk'):
        child = Requisition.objects.filter(fulfilment_group=group).values_list('pk', flat=True).first()
        waiting = is_approver and group.status == 'PENDING'
        claimant_active = bool(group.claimed_by_id and workflow.group_approvers(group).filter(pk=group.claimed_by_id).exists())
        mine = bool(user and group.claimed_by_id == user.pk)
        groups.append({'id': group.pk, 'revision': group.revision, 'procurement_class': group.procurement_class,
            'status': group.status, 'line_ids': list(group.lines.values_list('pk', flat=True)),
            'approver': group.approver_id, 'reason': group.reason,
            'reserved_amount': str(group.reserved_amount) if prices else None, 'fulfilment_request': child,
            'can_correct': bool(user and req.requester_id == user.pk and group.status == 'RETURNED'),
            'claimed_by': group.claimed_by_id if claimant_active else None,
            'claimed_by_name': (group.claimed_by.get_full_name() or group.claimed_by.get_username()) if claimant_active else None,
            'can_claim': waiting and not mine and not claimant_active,
            'can_decide': waiting and mine})
        for task in group.review_tasks.exclude(status='CANCELLED').select_related('group__requisition', 'claimed_by'):
            eligible = bool(user and workflow.eligible_reviewers(task).filter(pk=user.pk).exists())
            tasks.append({'id': task.pk, 'group': group.pk, 'revision': task.revision,
                'reviewer_category': task.reviewer_category_id, 'department': task.department_id,
                'line_ids': list(task.lines.values_list('pk', flat=True)), 'status': task.status,
                'claimed_by': task.claimed_by_id,
                'claimed_by_name': (task.claimed_by.get_full_name() or task.claimed_by.username) if task.claimed_by else None,
                'reason': task.reason, 'can_claim': eligible and group.status == 'REVIEW' and task.status in ('OPEN', 'CLAIMED') and (task.claimed_by_id in (None, getattr(user, 'pk', None)) or not workflow.eligible_reviewers(task).filter(pk=task.claimed_by_id).exists()),
                'can_decide': eligible and group.status == 'REVIEW' and task.status == 'CLAIMED' and task.claimed_by_id == getattr(user, 'pk', None)})
    for escalation in req.catalogue_escalations.filter(revision=req.catalogue_revision).select_related('level'):
        higher.append({'id': escalation.pk, 'revision': escalation.revision, 'level': escalation.level_id,
            'name': escalation.level.name, 'status': escalation.status,
            'required_approvals': escalation.required_approvals,
            'can_decide': bool(user and req.requester_id != user.pk and escalation.status == 'PENDING' and higher_actor(escalation.level, user)
                and req.approval_groups.filter(status='APPROVED').exists()
                and not req.catalogue_escalations.filter(revision=req.catalogue_revision, level__order__lt=escalation.level.order).exclude(status='APPROVED').exists()
                and not req.catalogue_decisions.filter(escalation=escalation, actor=user).exists())})
    return {'revision': req.catalogue_revision, 'groups': groups, 'review_tasks': tasks, 'higher_approvals': higher,
            'budget': request_budget_summary(req) if prices and req.status == 'SUBMITTED' else None,
            'decisions': list(req.catalogue_decisions.order_by('created_at', 'pk').values('id', 'actor_id', 'group_id', 'task_id', 'escalation_id', 'revision', 'action', 'reason', 'created_at'))}


class RoutingPreviewView(APIView):
    permission_classes = [IsRequester]

    def get(self, request, pk):
        req = get_object_or_404(Requisition, pk=pk, requester=request.user, routing_mode='catalogue')
        return Response(workflow.preview(req, request.user))


class WorkflowQueueView(APIView):
    permission_classes = [IsRequester, IsNotStoreManager]

    @cached_read
    def get(self, request):
        readable = [req for req in Requisition.objects.filter(routing_mode='catalogue').exclude(status='DRAFT').select_related(
                'requester', 'school', 'shop').prefetch_related('items').order_by('-pk') if can_read(req, request.user)]
        from rest_framework.pagination import PageNumberPagination
        paginator = PageNumberPagination()
        # Build the costly workflow detail only for the rows on this page.
        page = paginator.paginate_queryset(readable, request, view=self)
        result = []
        for req in page:
            total = sum(((line.estimated_unit_cost or workflow.ZERO) * line.quantity for line in req.items.all()), workflow.ZERO)
            result.append({'id': req.pk, 'title': req.title, 'requester': req.requester_id,
                           'requester_name': req.requester.get_full_name() or req.requester.get_username(),
                           'destination': req.shop.name if req.shop_id else (req.school.name if req.school_id else ''),
                           'required_date': req.required_date, 'submitted_at': req.submitted_at,
                           'is_emergency': req.is_emergency, 'request_type': req.request_type,
                           'total': str(total) if sees_prices(req, request.user) else None,
                           'status': req.status, 'current_holder': current_holder(req),
                           **workflow_data(req, request.user)})
        return paginator.get_paginated_response(result)


class ReviewerDashboardView(APIView):
    """Catalogue requests in the signed-in reviewer's scope, and those awaiting them."""
    permission_classes = [IsRequester, IsNotStoreManager]

    def get(self, request):
        from collections import Counter
        try:
            limit = min(100, max(1, int(request.query_params.get('limit', 10))))
        except ValueError:
            limit = 10
        user = request.user
        visible, pending = [], []
        for req in Requisition.objects.filter(routing_mode='catalogue', catalogue_parent__isnull=True).exclude(
                status='DRAFT').order_by('-pk'):
            in_scope, tasks = review_scope(req, user)
            if not in_scope:
                continue
            visible.append(req)
            if any(task.group.status == 'REVIEW' and (task.status == 'OPEN' or (
                    task.status == 'CLAIMED' and task.claimed_by_id == user.pk)) for task in tasks):
                pending.append(req)

        def row(req):
            return {'id': req.pk, 'title': req.title, 'status': req.status, 'requester_id': req.requester_id,
                    'current_level_id': req.current_level_id, 'created_at': req.created_at}

        membership = user.department_memberships.filter(is_active=True, department__isnull=False).select_related('department').first()
        department = membership.department if membership else None
        return Response({
            'department': {'id': department.pk, 'name': department.name, 'code': department.code} if department else None,
            'total_requests': len(visible),
            'requests_by_status': dict(Counter(req.status for req in visible)),
            'requests_by_type': dict(Counter(req.request_type or 'unspecified' for req in visible)),
            'requests': [row(req) for req in visible[:limit]],
            'pending_approvals_count': len(pending),
            'pending_approvals': [row(req) for req in pending[:limit]],
            'recent_activity': [],
        })


class WorkflowDecisionHistoryView(APIView):
    """The signed-in person's own catalogue decisions, newest first."""
    permission_classes = [IsRequester, IsNotStoreManager]
    ACTIONS = {'approve': 'approved', 'return': 'returned', 'reject': 'rejected'}

    def get(self, request):
        from .catalogue_workflow_models import CatalogueWorkflowDecision
        decisions = CatalogueWorkflowDecision.objects.filter(
            actor=request.user, action__in=self.ACTIONS,
        ).select_related('requisition', 'group', 'task__reviewer_category', 'escalation__level').order_by('-created_at', '-pk')
        decision = request.query_params.get('decision', '').strip()
        if decision:
            wanted = [action for action, label in self.ACTIONS.items() if label == decision]
            decisions = decisions.filter(action__in=wanted)
        from rest_framework.pagination import PageNumberPagination
        paginator = PageNumberPagination()
        paginator.page_size_query_param = 'page_size'
        page = paginator.paginate_queryset(decisions, request, view=self)
        rows = []
        for item in page:
            if item.task_id:
                stage = 'review'
                detail = item.task.reviewer_category.name if item.task.reviewer_category_id else 'General review'
            elif item.escalation_id:
                stage, detail = 'higher_approval', item.escalation.level.name
            else:
                stage, detail = 'approval', ''
            rows.append({
                'id': item.pk, 'requisition': item.requisition_id, 'title': item.requisition.title,
                'request_status': item.requisition.status, 'decision': self.ACTIONS[item.action],
                'stage': stage, 'detail': detail,
                'procurement_class': item.group.procurement_class if item.group_id else '',
                'reason': item.reason, 'decided_at': item.created_at,
            })
        return paginator.get_paginated_response(rows)


class WorkflowActionInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=['approve', 'return', 'reject'])
    reason = serializers.CharField(required=False, allow_blank=True, max_length=10000, default='')
    revision = serializers.IntegerField(min_value=1)


class WorkflowTaskView(APIView):
    permission_classes = [IsRequester, IsNotStoreManager]

    def post(self, request, pk, action):
        seed = get_object_or_404(CatalogueReviewTask.objects.select_related('group__requisition'), pk=pk)
        if not can_read(seed.group.requisition, request.user):
            raise PermissionDenied('This review task is outside your scope.')
        if action == 'claim':
            workflow.claim_task(pk, request.user)
        elif action == 'decision':
            form = WorkflowActionInput(data=request.data)
            form.is_valid(raise_exception=True)
            workflow.decide_task(pk, request.user, **form.validated_data)
        else:
            raise ValidationError('Unknown task action.')
        return Response(workflow_data(seed.group.requisition, request.user))


class WorkflowGroupView(APIView):
    permission_classes = [IsRequester]

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.kwargs.get('action') != 'correct':
            permissions.append(IsNotStoreManager())
        return permissions

    def post(self, request, pk, action):
        seed = get_object_or_404(CatalogueApprovalGroup.objects.select_related('requisition'), pk=pk)
        if not can_read(seed.requisition, request.user):
            raise PermissionDenied('This approval group is outside your scope.')
        if action == 'correct':
            revision = serializers.IntegerField(min_value=1).run_validation(request.data.get('revision'))
            workflow.correct_group(pk, request.user, request.data.get('items'), revision)
        elif action == 'claim':
            workflow.claim_group(pk, request.user)
        elif action == 'decision':
            form = WorkflowActionInput(data=request.data)
            form.is_valid(raise_exception=True)
            workflow.decide_group(pk, request.user, **form.validated_data)
        else:
            raise ValidationError('Unknown group action.')
        seed.requisition.refresh_from_db()
        return Response(workflow_data(seed.requisition, request.user))


class WorkflowEscalationView(APIView):
    permission_classes = [IsRequester, IsNotStoreManager]

    def post(self, request, pk):
        seed = get_object_or_404(CatalogueEscalation.objects.select_related('requisition', 'level'), pk=pk)
        form = WorkflowActionInput(data=request.data)
        form.is_valid(raise_exception=True)
        workflow.decide_escalation(pk, request.user, **form.validated_data)
        seed.requisition.refresh_from_db()
        return Response(workflow_data(seed.requisition, request.user))


class EstimateInput(serializers.ModelSerializer):
    unit_cost = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=workflow.Decimal('0.01'))
    class Meta:
        model = OrganisationBudgetPrice
        fields = ['catalogue_item', 'unit_cost']


class OrganisationBudgetInput(serializers.ModelSerializer):
    prices = EstimateInput(many=True, required=False)

    class Meta:
        model = OrganisationBudget
        fields = ['id', 'school', 'shop', 'financial_year', 'amount', 'approved', 'prices', 'pending_amount', 'pending_prices']
        read_only_fields = ['id', 'approved', 'pending_amount', 'pending_prices']

    def validate_prices(self, values):
        ids = [entry['catalogue_item'].pk for entry in values]
        if len(set(ids)) != len(ids):
            raise ValidationError('Provide each estimating price once.')
        return values

    def validate(self, attrs):
        if bool(attrs.get('school')) == bool(attrs.get('shop')):
            raise ValidationError('Choose exactly one school or shop.')
        if attrs['amount'] < 0:
            raise ValidationError({'amount': 'Budget amount cannot be negative.'})
        return attrs


def budget_owner(budget, user):
    if budget.school_id and budget.school.owner_id == user.pk:
        return True
    approvers = organisation_approvers(shop=budget.shop) if budget.shop_id else organisation_approvers(school=budget.school)
    return approvers.filter(pk=user.pk).exists()


class OrganisationBudgetView(APIView):
    permission_classes = [IsRequester, IsNotStoreManager]

    def get(self, request):
        from .services import is_finance_user
        result = []
        for budget in OrganisationBudget.objects.select_related('school', 'shop', 'financial_year'):
            if budget_owner(budget, request.user) or is_finance_user(request.user):
                result.append({**OrganisationBudgetInput(budget).data, **workflow.budget_figures(budget)})
        return Response(result)

    @transaction.atomic
    def post(self, request):
        form = OrganisationBudgetInput(data=request.data)
        form.is_valid(raise_exception=True)
        values = dict(form.validated_data)
        prices = values.pop('prices', [])
        proposed = OrganisationBudget(**values, created_by=request.user)
        from departments.models import School, Shop
        (Shop if proposed.shop_id else School).objects.select_for_update().get(pk=proposed.shop_id or proposed.school_id)
        if not budget_owner(proposed, request.user):
            raise PermissionDenied('Only the assigned school/shop budget holder can enter its budget.')
        if proposed.financial_year.is_closed:
            raise ValidationError('This financial year is closed.')
        if OrganisationBudget.objects.filter(school_id=proposed.school_id, shop_id=proposed.shop_id,
                financial_year=proposed.financial_year).exists():
            raise ValidationError('A budget already exists for this school/shop and financial year; propose an amendment instead.')
        proposed.save()
        for price in prices:
            OrganisationBudgetPrice.objects.create(budget=proposed, **price)
        from audit.services import record_audit
        record_audit(action='create', module='requisitions', request=request, instance=proposed, details='Organisation-wide budget submitted for Finance approval.')
        return Response(OrganisationBudgetInput(proposed).data, status=201)


class OrganisationBudgetApprovalView(APIView):
    permission_classes = [IsRequester, IsNotStoreManager]

    @transaction.atomic
    def post(self, request, pk):
        from .services import is_finance_user
        seed = get_object_or_404(OrganisationBudget, pk=pk)
        from departments.models import School, Shop
        (Shop if seed.shop_id else School).objects.select_for_update().get(pk=seed.shop_id or seed.school_id)
        budget = get_object_or_404(OrganisationBudget.objects.select_for_update(), pk=pk)
        if not is_finance_user(request.user) or request.user.pk == budget.created_by_id:
            raise PermissionDenied('An independent Finance user must approve this budget.')
        if budget.financial_year.is_closed:
            raise ValidationError('This financial year is closed.')
        workflow.validate_budget_cutover(budget)
        proposed = budget.pending_amount if budget.pending_amount is not None else budget.amount
        held = workflow.legacy_usage(budget)['held'] + (budget.catalogueapprovalgroup_set.aggregate(total=Sum('reserved_amount'))['total'] or workflow.ZERO)
        if held > proposed:
            raise ValidationError('This amount is below existing school/shop commitments and payments.')
        if not budget.approved or budget.pending_amount is not None:
            if budget.pending_amount is not None:
                budget.amount = budget.pending_amount
                budget.prices.all().delete()
                OrganisationBudgetPrice.objects.bulk_create([
                    OrganisationBudgetPrice(budget=budget, catalogue_item_id=entry['catalogue_item'], unit_cost=entry['unit_cost'])
                    for entry in budget.pending_prices])
                budget.pending_amount, budget.pending_prices = None, []
            budget.approved, budget.approved_by = True, request.user
            budget.save(update_fields=['approved', 'approved_by', 'amount', 'pending_amount', 'pending_prices'])
            from audit.services import record_audit
            record_audit(action='update', module='requisitions', request=request, instance=budget, details='Organisation-wide budget approved.')
        return Response(OrganisationBudgetInput(budget).data)


class OrganisationBudgetDetailView(APIView):
    permission_classes = [IsRequester, IsNotStoreManager]

    @transaction.atomic
    def patch(self, request, pk):
        budget = get_object_or_404(OrganisationBudget.objects.select_for_update(), pk=pk)
        if not budget_owner(budget, request.user):
            raise PermissionDenied('Only the assigned budget holder can propose this amendment.')
        if budget.financial_year.is_closed:
            raise ValidationError('This financial year is closed.')
        if any(key not in {'amount', 'prices'} for key in request.data):
            raise ValidationError('Only the amount and estimating prices may be amended.')
        amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=0).run_validation(request.data.get('amount', budget.amount))
        price_input = EstimateInput(data=request.data.get('prices', list(budget.prices.values('catalogue_item', 'unit_cost'))), many=True)
        price_input.is_valid(raise_exception=True)
        values = OrganisationBudgetInput().validate_prices(price_input.validated_data)
        budget.pending_amount = amount
        budget.pending_prices = [{'catalogue_item': entry['catalogue_item'].pk, 'unit_cost': str(entry['unit_cost'])} for entry in values]
        budget.save(update_fields=['pending_amount', 'pending_prices'])
        from audit.services import record_audit
        record_audit(action='update', module='requisitions', request=request, instance=budget, details='Budget amendment proposed; existing approved funds remain in effect until independent Finance approval.')
        return Response(OrganisationBudgetInput(budget).data)
