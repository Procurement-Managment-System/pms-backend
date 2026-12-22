from datetime import timedelta
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import close_old_connections, connection
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase, APITransactionTestCase, APIClient

from approvals.models import ApprovalLevel, ApprovalRule
from catalogue.models import CatalogueCategory, CatalogueItem, ReviewerCategory
from configuration.models import FinancialYear, WorkflowRoute
from departments.models import Department, DepartmentMembership, School, Shop
from shared_auth.models import AuthIdentity
from .models import Requisition, OrganisationBudget, OrganisationBudgetPrice


@override_settings(OIDC_ISSUER='https://auth.example.test')
class CatalogueWorkflowTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.requester = users.create_user('catalogue-requester')
        self.expert = users.create_user('catalogue-expert')
        self.other_expert = users.create_user('catalogue-expert-two')
        self.academic = users.create_user('academic-approver')
        self.admin = users.create_user('admin-approver')
        self.finance = users.create_user('catalogue-finance')
        self.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        for user in [self.requester, self.expert, self.other_expert, self.academic, self.admin]:
            AuthIdentity.objects.create(user=user, issuer='https://auth.example.test', subject=user.username,
                can_review_requests=user in [self.requester, self.expert, self.other_expert],
                can_approve_requests=user in [self.academic, self.admin], grants_checked_at=timezone.now())
        self.school = School.objects.create(name='Catalogue school', code='CAT-SCHOOL', owner=self.academic)
        DepartmentMembership.objects.create(user=self.requester, school=self.school, is_primary=True)
        # Approvers: the Approver grant plus a link to the school (as Auth placements sync it).
        for approver in (self.academic, self.admin):
            DepartmentMembership.objects.create(user=approver, school=self.school)
        self.department = Department.objects.create(name='Digital Transformation', code='CAT-DIGITAL')
        self.department.reviewer_staff.add(self.expert, self.other_expert, self.requester)
        self.category = ReviewerCategory.objects.create(name='IT', department=self.department)
        goods = CatalogueCategory.objects.create(name='IT goods', code='CAT-G', type='goods')
        services = CatalogueCategory.objects.create(name='IT services', code='CAT-S', type='services')
        self.book = CatalogueItem.objects.create(name='Learning device', code='CAT-I1', unit='Each', type='goods',
            category=goods.name, category_record=goods, procurement_class='academic', reviewer_category=self.category)
        self.service = CatalogueItem.objects.create(name='Office installation', code='CAT-I2', unit='Day', type='services',
            category=services.name, category_record=services, procurement_class='non_academic', reviewer_category=self.category)
        today = timezone.localdate()
        self.year = FinancialYear.objects.create(name='Catalogue year', start_date=today - timedelta(days=30), end_date=today + timedelta(days=330))
        self.budget = OrganisationBudget.objects.create(school=self.school, financial_year=self.year, amount=1000,
            approved=True, created_by=self.academic, approved_by=self.finance)
        OrganisationBudgetPrice.objects.create(budget=self.budget, catalogue_item=self.book, unit_cost=100)
        OrganisationBudgetPrice.objects.create(budget=self.budget, catalogue_item=self.service, unit_cost=50)
        WorkflowRoute.objects.all().delete()
        ApprovalRule.objects.all().delete()
        ApprovalLevel.objects.all().delete()

    def call(self, user, url, data=None, method='post'):
        self.client.force_authenticate(user)
        return getattr(self.client, method)(url, data or {}, format='json')

    def draft(self):
        response = self.call(self.requester, reverse('requisition-list'), {
            'routing_mode': 'catalogue', 'school': self.school.pk,
            'title': 'Mixed classroom and office work', 'request_type': 'mixed',
            'required_date': (timezone.localdate() + timedelta(days=40)).isoformat(),
            'items': [
                {'catalogue_item': self.book.pk, 'item_type': 'goods', 'quantity': 2, 'unit': 'Each', 'notes': '16GB memory'},
                {'catalogue_item': self.service.pk, 'item_type': 'services', 'quantity': 1, 'unit': 'Day', 'notes': 'Install in the reception office'},
            ]})
        self.assertEqual(response.status_code, 201, response.data)
        return Requisition.objects.get(pk=response.data['id'])

    def submitted(self):
        req = self.draft()
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        req.refresh_from_db()
        return req

    def decide_group_as(self, user, group_pk, data):
        """An approver claims the group's approval, then decides it."""
        self.call(user, reverse('catalogue-approval-group', args=[group_pk, 'claim']))
        return self.call(user, reverse('catalogue-approval-group', args=[group_pk, 'decision']), data)

    def review(self, task, action='approve'):
        claimed = self.call(self.expert, reverse('catalogue-review-task', args=[task.pk, 'claim']))
        self.assertEqual(claimed.status_code, 200, claimed.data)
        result = self.call(self.expert, reverse('catalogue-review-task', args=[task.pk, 'decision']),
            {'action': action, 'reason': 'Correct the scope' if action != 'approve' else '', 'revision': task.revision})
        self.assertEqual(result.status_code, 200, result.data)

    def test_mixed_request_submits_without_department_and_reserves_one_budget(self):
        req = self.submitted()
        self.assertIsNone(req.department_id)
        self.assertEqual(req.approval_groups.count(), 2)
        self.assertEqual(req.budget_reserved_amount, Decimal('250'))
        self.assertEqual(list(req.items.order_by('pk').values_list('procurement_class', flat=True)), ['academic', 'non_academic'])
        self.assertEqual(req.catalogue_revision, 1)

    def test_preview_is_side_effect_free_and_preserves_budget(self):
        req = self.draft()
        response = self.call(self.requester, reverse('catalogue-routing-preview', args=[req.pk]), method='get')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['ready'], response.data)
        self.assertEqual(response.data['total'], '250.00')
        self.assertFalse(req.approval_groups.exists())
        req.refresh_from_db()
        self.assertIsNone(req.budget_reserved_amount)

    def test_claim_is_exclusive_and_self_review_is_denied(self):
        req = self.submitted()
        task = req.approval_groups.first().review_tasks.get()
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        self.assertEqual(self.call(self.requester, url).status_code, 403)
        self.assertEqual(self.call(self.expert, url).status_code, 200)
        self.assertEqual(self.call(self.other_expert, url).status_code, 409)
        blocked = self.call(self.other_expert, reverse('catalogue-review-task', args=[task.pk, 'decision']), {'action': 'approve', 'revision': 1})
        self.assertEqual(blocked.status_code, 403)

    def test_category_claim_covers_both_classification_groups(self):
        req = self.submitted()
        tasks = list(req.approval_groups.first().review_tasks.all())
        first = tasks[0]
        peer = req.approval_groups.exclude(pk=first.group_id).get().review_tasks.get()
        self.assertEqual(self.call(self.expert, reverse('catalogue-review-task', args=[first.pk, 'claim'])).status_code, 200)
        peer.refresh_from_db()
        self.assertEqual(peer.claimed_by_id, self.expert.pk)
        self.assertEqual(self.call(self.other_expert, reverse('catalogue-review-task', args=[peer.pk, 'claim'])).status_code, 409)

    def test_unscoped_historic_commitment_requires_reconciliation(self):
        Requisition.objects.create(requester=self.requester, title='Unassigned historic commitment',
            status='APPROVED', submitted_at=timezone.now(), budget_reserved_amount=Decimal('800'))
        req = self.draft()
        preview = self.call(self.requester, reverse('catalogue-routing-preview', args=[req.pk]), method='get')
        self.assertFalse(preview.data['ready'])
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(req.approval_groups.exists())

    def test_preview_blocks_missing_higher_approver(self):
        level = ApprovalLevel.objects.create(name='CFO', role='CFO', order=5)
        ApprovalRule.objects.create(name='Above 225', min_amount=225, level=level)
        req = self.draft()
        preview = self.call(self.requester, reverse('catalogue-routing-preview', args=[req.pk]), method='get')
        self.assertFalse(preview.data['ready'])
        self.assertFalse(req.catalogue_escalations.exists())

    def test_submission_and_correction_need_a_specification_for_every_line(self):
        req = self.draft()
        req.items.filter(catalogue_item=self.book).update(notes='  ')
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 400)
        self.assertIn('Learning device', str(response.data['items']))
        self.assertNotIn('Office installation', str(response.data['items']))
        req.refresh_from_db()
        self.assertEqual(req.status, 'DRAFT')
        req.items.filter(catalogue_item=self.book).update(notes='16GB memory')
        self.assertEqual(self.call(self.requester, reverse('requisition-submit', args=[req.pk])).status_code, 200)
        group = req.approval_groups.get(procurement_class='academic')
        self.review(group.review_tasks.get(), 'return')
        line = group.lines.get()
        response = self.call(self.requester, reverse('catalogue-approval-group', args=[group.pk, 'correct']), {
            'revision': 1, 'items': [{'id': line.pk, 'catalogue_item': self.book.pk, 'item_type': 'goods', 'quantity': 2, 'unit': 'Each', 'notes': ''}]})
        self.assertEqual(response.status_code, 400)
        group.refresh_from_db()
        self.assertEqual(group.status, 'RETURNED')

    def test_approved_academic_group_proceeds_while_other_group_is_returned(self):
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        other = req.approval_groups.get(procurement_class='non_academic')
        self.review(academic.review_tasks.get())
        self.review(other.review_tasks.get(), 'return')
        response = self.decide_group_as(self.academic, academic.pk, {'action': 'approve', 'revision': 1})
        self.assertEqual(response.status_code, 200, response.data)
        req.refresh_from_db()
        self.assertEqual(req.status, 'SUBMITTED')
        self.assertEqual(req.budget_reserved_amount, Decimal('200'))
        child = req.fulfilment_requests.get()
        self.assertEqual(child.status, 'APPROVED')
        self.assertEqual(child.title, 'Mixed classroom and office work (Academic)')
        self.assertEqual(list(child.items.values_list('catalogue_item_id', flat=True)), [self.book.pk])
        self.assertFalse(req.fulfilment_requests.filter(items__catalogue_item=self.service).exists())

    def test_fulfilment_preserves_emergency_context_and_accepts_maximum_title(self):
        req = self.submitted()
        req.title = 'A' * 255
        req.is_emergency = True
        req.emergency_justification = 'Urgent classroom replacement'
        req.save()
        group = req.approval_groups.get(procurement_class='academic')
        self.review(group.review_tasks.get())
        response = self.decide_group_as(self.academic, group.pk, {'action': 'approve', 'revision': 1})
        self.assertEqual(response.status_code, 200, response.data)
        child = req.fulfilment_requests.get()
        self.assertLessEqual(len(child.title), 255)
        self.assertTrue(child.is_emergency)
        self.assertEqual(child.emergency_justification, req.emergency_justification)

    def test_correction_preserves_approved_group_and_rechecks_amount(self):
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        other = req.approval_groups.get(procurement_class='non_academic')
        self.review(academic.review_tasks.get())
        self.decide_group_as(self.academic, academic.pk, {'action': 'approve', 'revision': 1})
        self.review(other.review_tasks.get(), 'return')
        line = other.lines.get()
        data = {'revision': 1, 'items': [{'id': line.pk, 'catalogue_item': self.service.pk, 'item_type': 'services', 'quantity': 3, 'unit': 'Day', 'notes': 'Corrected service'}]}
        response = self.call(self.requester, reverse('catalogue-approval-group', args=[other.pk, 'correct']), data)
        self.assertEqual(response.status_code, 200, response.data)
        academic.refresh_from_db(); other.refresh_from_db(); req.refresh_from_db()
        self.assertEqual(academic.status, 'APPROVED')
        self.assertEqual(other.status, 'REVIEW')
        self.assertEqual(other.reserved_amount, Decimal('150'))
        self.assertEqual(req.budget_reserved_amount, Decimal('350'))
        self.assertEqual(other.lines.get().pk, line.pk)
        self.assertEqual(req.fulfilment_requests.count(), 1)
        self.assertEqual(self.call(self.requester, reverse('catalogue-approval-group', args=[other.pk, 'correct']), data).status_code, 409)

    def reviewer_without_department(self, username, school=None):
        user = get_user_model().objects.create_user(username)
        AuthIdentity.objects.create(user=user, issuer='https://auth.example.test', subject=username,
            can_review_requests=True, grants_checked_at=timezone.now())
        if school:
            DepartmentMembership.objects.create(user=user, school=school)
        return user

    def test_items_without_reviewer_category_get_a_general_review(self):
        self.book.reviewer_category = None
        self.book.save()
        req = self.draft()
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('routing_issues', response.data)
        self.assertFalse(req.approval_groups.exists())

    def test_use_dependent_classification_and_purpose_round_trip(self):
        self.book.procurement_class = ''
        self.book.classification_depends_on_use = True
        self.book.save()
        req = self.draft()
        line = req.items.get(catalogue_item=self.book)
        line.purpose, line.requested_classification = 'Computers for lessons', 'academic'
        line.save()
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        row = next(item for item in response.data['items'] if item['catalogue_item'] == self.book.pk)
        self.assertEqual(row['purpose'], 'Computers for lessons')
        self.assertEqual(row['procurement_class'], 'academic')

    def test_insufficient_budget_rolls_back_all_groups_and_snapshots(self):
        self.budget.amount = 200
        self.budget.save()
        req = self.draft()
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(req.approval_groups.exists())
        self.assertFalse(req.items.exclude(procurement_class='').exists())

    def test_higher_limit_uses_whole_request_not_each_group(self):
        cfo = get_user_model().objects.create_user('catalogue-cfo')
        cfo.groups.add(Group.objects.get_or_create(name='CFO')[0])
        AuthIdentity.objects.create(user=cfo, issuer='https://auth.example.test', subject='cfo', can_approve_requests=True, grants_checked_at=timezone.now())
        level = ApprovalLevel.objects.create(name='CFO', role='CFO', order=5)
        ApprovalRule.objects.create(name='Above 225', min_amount=225, level=level)
        req = self.submitted()
        self.assertEqual(req.catalogue_escalations.count(), 1)
        for group in req.approval_groups.all():
            self.review(group.review_tasks.get())
            self.decide_group_as(self.academic, group.pk, {'action': 'approve', 'revision': 1})
        self.assertFalse(req.fulfilment_requests.exists())
        result = self.call(cfo, reverse('catalogue-escalation-decision', args=[req.catalogue_escalations.get().pk]), {'action': 'approve', 'revision': 1})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(req.fulfilment_requests.count(), 2)
        req.refresh_from_db()
        self.assertEqual(req.status, 'COMPLETED')

    def test_other_school_is_not_a_permitted_destination(self):
        other = School.objects.create(name='Not assigned', code='CAT-OTHER')
        result = self.call(self.requester, reverse('requisition-list'), {'title': 'No access', 'routing_mode': 'catalogue', 'school': other.pk})
        self.assertEqual(result.status_code, 403, result.data)

    def test_legacy_approve_cannot_bypass_group_decisions(self):
        req = self.submitted()
        from .services import approve_requisition
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            approve_requisition(req, reviewer=self.academic)

    def test_catalogue_metadata_changes_do_not_reroute_submitted_lines(self):
        req = self.submitted()
        original = list(req.items.order_by('pk').values_list('reviewer_category_id', 'procurement_class'))
        self.book.procurement_class = 'non_academic'
        self.book.reviewer_category = None
        self.book.save()
        self.assertEqual(list(req.items.order_by('pk').values_list('reviewer_category_id', 'procurement_class')), original)

    def test_budget_holder_amendment_keeps_old_funds_until_independent_finance_approval(self):
        req = self.submitted()
        response = self.call(self.academic, reverse('organisation-budget-detail', args=[self.budget.pk]), {'amount': '1500.00'}, method='patch')
        self.assertEqual(response.status_code, 200, response.data)
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.amount, Decimal('1000'))
        self.assertEqual(self.budget.pending_amount, Decimal('1500'))
        self.assertEqual(self.call(self.academic, reverse('organisation-budget-approve', args=[self.budget.pk])).status_code, 403)
        response = self.call(self.finance, reverse('organisation-budget-approve', args=[self.budget.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.amount, Decimal('1500'))
        self.assertEqual(req.approval_groups.count(), 2)

    def test_budget_amendment_cannot_remove_reserved_funds(self):
        self.submitted()
        self.call(self.academic, reverse('organisation-budget-detail', args=[self.budget.pk]), {'amount': '200.00'}, method='patch')
        response = self.call(self.finance, reverse('organisation-budget-approve', args=[self.budget.pk]))
        self.assertEqual(response.status_code, 400, response.data)
        self.budget.refresh_from_db()
        self.assertEqual(self.budget.amount, Decimal('1000'))

    def test_prior_scoped_legacy_commitments_reduce_new_budget_availability(self):
        old = Requisition.objects.create(requester=self.requester, title='Previous request', school=self.school,
            status='APPROVED', request_type='goods', submitted_at=timezone.now(), budget_reserved_amount=Decimal('800'))
        req = self.draft()
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(req.approval_groups.exists())
        self.assertEqual(old.routing_mode, 'legacy')

    def test_revoked_claimant_can_be_replaced_but_cannot_decide(self):
        req = self.submitted()
        task = req.approval_groups.first().review_tasks.get()
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        self.assertEqual(self.call(self.expert, url).status_code, 200)
        # GreenHill Auth revokes the claimant's Reviewer grant.
        self.expert.auth_identity.can_review_requests = False
        self.expert.auth_identity.save()
        self.assertEqual(self.call(self.expert, reverse('catalogue-review-task', args=[task.pk, 'decision']), {'action':'approve','revision':1}).status_code, 403)
        self.assertEqual(self.call(self.other_expert, url).status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.claimed_by, self.other_expert)

    def test_department_members_with_reviewer_grant_review_its_categories(self):
        from departments.structure import ReviewerCategorySerializer

        reviewers = lambda: ReviewerCategorySerializer(self.category).data['reviewers']
        self.department.reviewer_staff.remove(self.expert)
        # Attached to another school, so the no-department rule does not cover this request.
        DepartmentMembership.objects.create(user=self.expert,
            school=School.objects.create(name='Other school', code='CAT-OTHER'))
        req = self.submitted()
        task = req.approval_groups.first().review_tasks.get()
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        # An inactive membership (e.g. a removed Auth placement) does not count.
        membership = DepartmentMembership.objects.create(user=self.expert, department=self.department,
            assignment_source=DepartmentMembership.AssignmentSource.AUTH, is_active=False)
        self.assertNotIn(self.expert.pk, reviewers())
        self.assertEqual(self.call(self.expert, url).status_code, 403)

        # A department-only placement, no school needed.
        membership.is_active = True
        membership.save()
        self.assertIn(self.expert.pk, reviewers())
        self.assertEqual(self.call(self.expert, url).status_code, 200)

        # Membership without the ability to review is not enough.
        self.expert.auth_identity.can_review_requests = False
        self.expert.auth_identity.save()
        self.assertNotIn(self.expert.pk, reviewers())

    def test_same_department_reviewer_cannot_decide_another_category(self):
        req = self.submitted()
        outsider = Department.objects.create(name='Other reviewing team', code='CAT-OUT')
        outsider.reviewer_staff.add(self.other_expert)
        self.department.reviewer_staff.remove(self.other_expert)
        task = req.approval_groups.first().review_tasks.get()
        self.assertEqual(self.call(self.other_expert, reverse('catalogue-review-task', args=[task.pk, 'claim'])).status_code, 403)

    def test_approver_cannot_approve_before_category_review(self):
        req = self.submitted()
        group = req.approval_groups.get(procurement_class='academic')
        response = self.decide_group_as(self.academic, group.pk, {'action': 'approve', 'revision': 1})
        self.assertIn(response.status_code, [403, 409], response.data)

    def test_organisation_lookup_accepts_school_membership_without_department(self):
        self.client.force_authenticate(self.requester)
        response = self.client.get('/api/requisition-lookups/requester/?workflow=catalogue')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['school'], self.school.pk)
        self.assertEqual(response.data['routing_mode'], 'catalogue')
        self.assertEqual(response.data['department'], '')

    def test_school_only_requester_sees_own_school_catalogue_without_other_school_access(self):
        from catalogue.models import ItemAvailability
        from catalogue.availability import visible_items
        from types import SimpleNamespace
        DepartmentMembership.objects.filter(user=self.requester).update(is_primary=False)
        other = School.objects.create(name='Another school', code='CAT-RESTRICTED')
        ItemAvailability.objects.create(item=self.book, school=self.school)
        ItemAvailability.objects.create(item=self.service, school=other)
        request = SimpleNamespace(user=self.requester, query_params={'for_request': 'true'})
        visible = visible_items(CatalogueItem.objects.all(), request)
        self.assertIn(self.book, visible)
        self.assertNotIn(self.service, visible)

    def test_shop_request_uses_shop_budget_and_its_linked_approvers(self):
        shop = Shop.objects.create(name='Catalogue shop')
        DepartmentMembership.objects.create(user=self.requester, shop=shop)
        DepartmentMembership.objects.create(user=self.admin, shop=shop)
        OrganisationBudget.objects.create(shop=shop, financial_year=self.year, amount=500, approved=True, created_by=self.admin, approved_by=self.finance)
        self.service.procurement_class = 'shop_services'
        self.service.save()
        result = self.call(self.requester, reverse('requisition-list'), {'routing_mode': 'catalogue', 'shop': shop.pk,
            'title': 'Shop service', 'request_type': 'services', 'required_date': (timezone.localdate()+timedelta(days=40)).isoformat(),
            'items': [{'catalogue_item': self.service.pk, 'quantity': 1, 'unit': 'Day', 'notes': 'Fit the shop counter', 'estimated_unit_cost': '50.00'}]})
        self.assertEqual(result.status_code, 201, result.data)
        result = self.call(self.requester, reverse('requisition-submit', args=[result.data['id']]))
        self.assertEqual(result.status_code, 200, result.data)
        group = Requisition.objects.get(pk=result.data['id']).approval_groups.get()
        from .catalogue_workflow import group_approvers
        self.assertEqual(list(group_approvers(group)), [self.admin])
        self.assertIsNone(group.approver)
        self.assertEqual(group.procurement_class, 'shop_services')


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
@override_settings(OIDC_ISSUER='https://auth.example.test')
class ConcurrentCatalogueWorkflowTests(APITransactionTestCase):
    setUp = CatalogueWorkflowTests.setUp
    call = CatalogueWorkflowTests.call
    draft = CatalogueWorkflowTests.draft
    submitted = CatalogueWorkflowTests.submitted

    def race(self, entries):
        barrier = Barrier(len(entries))

        def post(entry):
            user_id, url = entry
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(get_user_model().objects.get(pk=user_id))
                barrier.wait(timeout=30)
                return client.post(url, {}, format='json').status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(entries)) as pool:
            return list(pool.map(post, entries))

    def test_competing_category_claims_across_groups_have_one_winner(self):
        req = self.submitted()
        tasks = [group.review_tasks.get() for group in req.approval_groups.all()]
        statuses = self.race([(user.pk, reverse('catalogue-review-task', args=[task.pk, 'claim']))
            for user, task in zip([self.expert, self.other_expert], tasks)])
        self.assertEqual(sorted(statuses), [200, 409])
        claimants = set(type(tasks[0]).objects.filter(group__requisition=req).values_list('claimed_by_id', flat=True))
        self.assertEqual(len(claimants), 1)
        self.assertNotIn(None, claimants)

    def test_competing_submissions_cannot_overdraw_one_budget(self):
        self.budget.amount = 300
        self.budget.save()
        requests = [self.draft(), self.draft()]
        statuses = self.race([(self.requester.pk, reverse('requisition-submit', args=[req.pk])) for req in requests])
        self.assertEqual(sorted(statuses), [200, 400])
        from django.db.models import Sum
        reserved = self.budget.catalogueapprovalgroup_set.aggregate(total=Sum('reserved_amount'))['total']
        self.assertEqual(reserved, Decimal('250'))
        self.assertEqual(Requisition.objects.filter(pk__in=[req.pk for req in requests], status='DRAFT').count(), 1)
