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

from shared_auth.authorization import REQUEST_CLASS_PERMISSIONS, REVIEW_PERMISSION, APPROVE_PERMISSION

# Reviewers and approvers in these tests act on every class of request unless a
# test narrows them (see CatalogueRequestClassTests).
ALL_REVIEW_CLASSES = [code for (duty, _), code in REQUEST_CLASS_PERMISSIONS.items() if duty == REVIEW_PERMISSION]
ALL_APPROVE_CLASSES = [code for (duty, _), code in REQUEST_CLASS_PERMISSIONS.items() if duty == APPROVE_PERMISSION]


@override_settings(OIDC_ISSUER='https://auth.example.test', CATALOGUE_FINANCE_STEP=False)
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
                can_approve_requests=user in [self.academic, self.admin], grants_checked_at=timezone.now(),
                permission_codes=(ALL_REVIEW_CLASSES if user in [self.requester, self.expert, self.other_expert] else ALL_APPROVE_CLASSES))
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
            category=goods.name, category_record=goods)
        self.service = CatalogueItem.objects.create(name='Office installation', code='CAT-I2', unit='Day', type='services',
            category=services.name, category_record=services)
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
                {'catalogue_item': self.book.pk, 'requested_classification': 'academic', 'item_type': 'goods', 'quantity': 2, 'unit': 'Each', 'notes': '16GB memory'},
                {'catalogue_item': self.service.pk, 'requested_classification': 'non_academic', 'item_type': 'services', 'quantity': 1, 'unit': 'Day', 'notes': 'Install in the reception office'},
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

    def test_sso_higher_stages_require_their_own_fresh_role_permissions(self):
        from types import SimpleNamespace
        from shared_auth.grants import (FINANCE_PERMISSION, FINANCE_REVIEW_PERMISSION, PROCUREMENT_OFFICER_PERMISSION,
                                        REQUEST_PERMISSION)
        from .catalogue_workflow_api import higher_candidates, higher_actor
        from .catalogue_workflow import validate_escalation_candidates
        users = get_user_model().objects
        proc = users.create_user('catalogue-uat-procurement')
        proc.groups.add(Group.objects.get_or_create(name='Procurement Officer')[0])
        stale = users.create_user('catalogue-uat-stale-finance')
        stale.groups.add(Group.objects.get_or_create(name='Finance')[0])
        wrong = users.create_user('catalogue-uat-wrong-role')
        wrong.groups.add(Group.objects.get_or_create(name='Head of Department')[0])
        # A stage is decided by its role's duty permission; finance access alone is not enough.
        for actor, perm, checked in [(self.finance, FINANCE_REVIEW_PERMISSION, timezone.now()), (proc, PROCUREMENT_OFFICER_PERMISSION, timezone.now()), (stale, FINANCE_REVIEW_PERMISSION, timezone.now()-timedelta(days=2)), (wrong, FINANCE_PERMISSION, timezone.now())]:
            AuthIdentity.objects.create(user=actor, issuer='https://auth.example.test', subject=actor.username, permission_codes=[REQUEST_PERMISSION, perm], grants_checked_at=checked)
        fin = ApprovalLevel.objects.create(name='Finance', role='Finance', order=3)
        sourcing = ApprovalLevel.objects.create(name='Procurement', role='Procurement Officer', order=4)
        with override_settings(PMS_SSO_ENABLED=True):
            self.assertEqual(set(higher_candidates(fin).values_list('pk',flat=True)), {self.finance.pk})
            self.assertEqual(set(higher_candidates(sourcing).values_list('pk',flat=True)), {proc.pk})
            self.assertFalse(higher_actor(fin, stale))
            self.assertFalse(higher_actor(fin, wrong))
            self.assertFalse(higher_actor(fin, self.academic))
            validate_escalation_candidates(SimpleNamespace(requester_id=self.requester.pk), {fin.pk:1,sourcing.pk:1})
            from rest_framework.exceptions import ValidationError
            with self.assertRaises(ValidationError):
                validate_escalation_candidates(SimpleNamespace(requester_id=self.finance.pk), {fin.pk:1})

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

    def test_missing_higher_approver_warns_but_does_not_block(self):
        level = ApprovalLevel.objects.create(name='CFO', role='CFO', order=5)
        ApprovalRule.objects.create(name='Above 225', min_amount=225, level=level)
        req = self.draft()
        preview = self.call(self.requester, reverse('catalogue-routing-preview', args=[req.pk]), method='get')
        self.assertTrue(preview.data['ready'], preview.data)
        self.assertIn('higher approval role', str(preview.data['warnings']))
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        # The CFO stage waits for someone to hold the role.
        self.assertTrue(req.catalogue_escalations.filter(level=level).exists())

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
            'revision': 1, 'items': [{'id': line.pk, 'catalogue_item': self.book.pk, 'requested_classification': 'academic', 'item_type': 'goods', 'quantity': 2, 'unit': 'Each', 'notes': ''}]})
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

    def test_queue_exposes_request_type_and_emergency_only_to_visible_users(self):
        req = self.submitted()
        req.is_emergency = True
        req.save(update_fields=['is_emergency'])
        for actor in (self.requester, self.expert):
            self.client.force_authenticate(actor)
            row = next(row for row in self.client.get(reverse('catalogue-workflow-queue')).data['results'] if row['id'] == req.pk)
            self.assertTrue(row['is_emergency'])
            self.assertEqual(row['request_type'], 'mixed')
        outsider = get_user_model().objects.create_user('unrelated-queue-user')
        self.client.force_authenticate(outsider)
        self.assertNotIn(req.pk, [row['id'] for row in self.client.get(reverse('catalogue-workflow-queue')).data['results']])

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
        data = {'revision': 1, 'items': [{'id': line.pk, 'catalogue_item': self.service.pk, 'requested_classification': 'non_academic', 'item_type': 'services', 'quantity': 3, 'unit': 'Day', 'notes': 'Corrected service'}]}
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
            can_review_requests=True, grants_checked_at=timezone.now(), permission_codes=ALL_REVIEW_CLASSES)
        if school:
            DepartmentMembership.objects.create(user=user, school=school)
        return user

    def test_every_item_gets_the_general_review_of_its_school(self):
        # Reviewers attached to another school do not cover this request,
        # whatever the items' reviewer categories say.
        other_school = School.objects.create(name='Other school', code='CAT-OTHER')
        for user in (self.expert, self.other_expert):
            DepartmentMembership.objects.create(user=user, school=other_school)
        reviewer = self.reviewer_without_department('school-reviewer', self.school)
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        task = academic.review_tasks.get()
        self.assertIsNone(task.reviewer_category)
        self.assertEqual(academic.status, 'REVIEW')
        self.assertEqual(req.items.get(catalogue_item=self.book).review_task, task)
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        self.assertEqual(self.call(self.expert, url).status_code, 403)
        self.assertEqual(self.call(reviewer, url).status_code, 200)
        decided = self.call(reviewer, reverse('catalogue-review-task', args=[task.pk, 'decision']),
            {'action': 'approve', 'revision': task.revision})
        self.assertEqual(decided.status_code, 200, decided.data)
        academic.refresh_from_db()
        self.assertEqual(academic.status, 'PENDING')

    def test_items_not_in_the_catalogue_are_reviewed_and_approved_like_any_other(self):
        response = self.call(self.requester, reverse('requisition-list'), {
            'routing_mode': 'catalogue', 'school': self.school.pk, 'title': 'Projector and stand',
            'request_type': 'goods', 'is_non_catalogue': True,
            'required_date': (timezone.localdate() + timedelta(days=40)).isoformat(),
            'items': [
                {'catalogue_item': self.book.pk, 'requested_classification': 'academic', 'item_type': 'goods', 'quantity': 1, 'unit': 'Each', 'notes': '16GB'},
                {'catalogue_item': None, 'custom_name': 'Projector stand', 'custom_details': 'Adjustable, 1.5 m',
                 'item_type': 'goods', 'requested_classification': 'non_academic', 'quantity': 2, 'unit': 'Each',
                 'estimated_unit_cost': '75.00'},
            ]})
        self.assertEqual(response.status_code, 201, response.data)
        req = Requisition.objects.get(pk=response.data['id'])
        submitted = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(submitted.status_code, 200, submitted.data)
        group = req.approval_groups.get(procurement_class='non_academic')
        task = group.review_tasks.get()
        self.assertIsNone(task.reviewer_category)  # general review
        self.assertEqual(group.reserved_amount, Decimal('150.00'))
        self.review(task)
        response = self.decide_group_as(self.academic, group.pk, {'action': 'approve', 'revision': group.revision})
        self.assertEqual(response.status_code, 200, response.data)
        child = req.fulfilment_requests.get(fulfilment_group=group)
        line = child.items.get()
        self.assertEqual((line.catalogue_item, line.custom_name, line.custom_details), (None, 'Projector stand', 'Adjustable, 1.5 m'))

    def test_item_not_in_the_catalogue_needs_its_use(self):
        response = self.call(self.requester, reverse('requisition-list'), {
            'routing_mode': 'catalogue', 'school': self.school.pk, 'title': 'Stand', 'request_type': 'goods',
            'required_date': (timezone.localdate() + timedelta(days=40)).isoformat(),
            'items': [{'catalogue_item': None, 'custom_name': 'Projector stand', 'custom_details': 'Adjustable',
                       'item_type': 'goods', 'quantity': 1, 'unit': 'Each'}]})
        self.assertEqual(response.status_code, 201, response.data)
        submitted = self.call(self.requester, reverse('requisition-submit', args=[response.data['id']]))
        self.assertEqual(submitted.status_code, 400, submitted.data)
        self.assertIn('academic or non-academic', str(submitted.data))

    def test_missing_reviewers_warn_but_do_not_block_submission(self):
        other_school = School.objects.create(name='Other school', code='CAT-OTHER')
        for user in (self.expert, self.other_expert):
            DepartmentMembership.objects.create(user=user, school=other_school)
        req = self.draft()
        # The requester is the school's only reviewer: said once, as a warning.
        preview = self.call(self.requester, reverse('catalogue-routing-preview', args=[req.pk]), method='get').data
        self.assertTrue(preview['ready'], preview)
        text = str(preview['warnings'])
        self.assertEqual(text.count('You are the only reviewer of academic requests for Catalogue school'), 1, text)
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(req.approval_groups.exists())
        # A reviewer attached to no school takes the waiting review.
        anywhere = self.reviewer_without_department('late-reviewer')
        task = req.approval_groups.get(procurement_class='academic').review_tasks.get()
        self.assertEqual(self.call(anywhere, reverse('catalogue-review-task', args=[task.pk, 'claim'])).status_code, 200)

    def test_missing_approvers_warn_but_do_not_block_submission(self):
        DepartmentMembership.objects.filter(user__in=[self.academic, self.admin]).delete()
        self.school.owner = None
        self.school.save()
        for approver in (self.academic, self.admin):
            DepartmentMembership.objects.create(user=approver, school=School.objects.create(
                name=f'Elsewhere {approver.pk}', code=f'CAT-E{approver.pk}'))
        req = self.draft()
        preview = self.call(self.requester, reverse('catalogue-routing-preview', args=[req.pk]), method='get').data
        self.assertTrue(preview['ready'], preview)
        self.assertIn('No approver of academic requests other than you', str(preview['warnings']))
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)

    def test_reviewer_dashboard_lists_pending_reviews_and_view_only_requests(self):
        req = self.submitted()
        self.client.force_authenticate(self.expert)
        data = self.client.get('/api/reviewer/dashboard/?limit=5').data
        self.assertEqual(data['total_requests'], 1)
        self.assertEqual([row['id'] for row in data['pending_approvals']], [req.pk])
        # The requester's own request is never in their review scope.
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get('/api/reviewer/dashboard/').data['total_requests'], 0)

    def test_older_review_history_leaves_out_catalogue_decisions(self):
        req = self.submitted()
        history = '/api/requisitions/review/history/?page_size=100'
        self.client.force_authenticate(self.expert)
        self.assertEqual(self.client.get(history).data['count'], 0)
        self.review(req.approval_groups.get(procurement_class='academic').review_tasks.get())
        # Catalogue decisions belong to the catalogue history, not the older department list.
        self.client.force_authenticate(self.expert)
        self.assertEqual(self.client.get(history).data['count'], 0)
        rows = self.client.get(reverse('catalogue-decision-history')).data['results']
        self.assertEqual([row['requisition'] for row in rows], [req.pk])

    def test_reviewers_of_the_school_can_view_requests_that_skipped_review(self):
        # Requests submitted before review became mandatory have lines with no
        # review task, already at the approver.
        req = self.submitted()
        for group in req.approval_groups.all():
            group.lines.update(review_task=None)
            group.review_tasks.all().delete()
            group.status = 'PENDING'
            group.save()
        other_school = School.objects.create(name='Other school', code='CAT-OTHER')
        DepartmentMembership.objects.create(user=self.expert, school=other_school)
        own = self.reviewer_without_department('late-reviewer')
        DepartmentMembership.objects.create(user=own, school=self.school)
        self.client.force_authenticate(own)
        data = self.client.get('/api/reviewer/dashboard/').data
        self.assertEqual([row['id'] for row in data['requests']], [req.pk])
        self.assertEqual(data['pending_approvals_count'], 0)
        self.assertEqual(self.client.get(reverse('catalogue-workflow-queue')).data['count'], 1)
        # A reviewer attached only to another school does not see it.
        self.client.force_authenticate(self.expert)
        self.assertEqual(self.client.get('/api/reviewer/dashboard/').data['total_requests'], 0)

    def test_reviewer_attached_to_no_school_or_shop_reviews_for_all_of_them(self):
        # The department reviewers work at another school; this reviewer belongs nowhere.
        other_school = School.objects.create(name='Other school', code='CAT-OTHER')
        for user in (self.expert, self.other_expert):
            DepartmentMembership.objects.create(user=user, school=other_school)
        anywhere = self.reviewer_without_department('anywhere-reviewer')
        req = self.submitted()
        for group in req.approval_groups.all():
            task = group.review_tasks.get()  # the IT review and the general review
            response = self.call(anywhere, reverse('catalogue-review-task', args=[task.pk, 'claim']))
            self.assertEqual(response.status_code, 200, (task.reviewer_category, response.data))

    def test_approver_attached_to_no_school_or_shop_approves_for_all_of_them(self):
        anywhere = get_user_model().objects.create_user('anywhere-approver')
        AuthIdentity.objects.create(user=anywhere, issuer='https://auth.example.test', subject='anywhere-approver',
            can_approve_requests=True, grants_checked_at=timezone.now(), permission_codes=ALL_APPROVE_CLASSES)
        elsewhere = get_user_model().objects.create_user('elsewhere-approver')
        AuthIdentity.objects.create(user=elsewhere, issuer='https://auth.example.test', subject='elsewhere-approver',
            can_approve_requests=True, grants_checked_at=timezone.now(), permission_codes=ALL_APPROVE_CLASSES)
        DepartmentMembership.objects.create(user=elsewhere, school=School.objects.create(name='Other school', code='CAT-OTHER'))
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        self.review(academic.review_tasks.get())
        claim = reverse('catalogue-approval-group', args=[academic.pk, 'claim'])
        self.assertEqual(self.call(elsewhere, claim).status_code, 403)
        self.assertEqual(self.call(anywhere, claim).status_code, 200)
        response = self.call(anywhere, reverse('catalogue-approval-group', args=[academic.pk, 'decision']),
            {'action': 'approve', 'revision': academic.revision})
        self.assertEqual(response.status_code, 200, response.data)

    def test_reviewer_and_approver_attached_to_a_shop_cannot_act_for_a_school(self):
        shop = Shop.objects.create(name='Uniform shop')
        shop_reviewer = self.reviewer_without_department('shop-reviewer')
        DepartmentMembership.objects.create(user=shop_reviewer, shop=shop)
        shop_approver = get_user_model().objects.create_user('shop-approver')
        AuthIdentity.objects.create(user=shop_approver, issuer='https://auth.example.test', subject='shop-approver',
            can_approve_requests=True, grants_checked_at=timezone.now(), permission_codes=ALL_APPROVE_CLASSES)
        DepartmentMembership.objects.create(user=shop_approver, shop=shop)
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        task = academic.review_tasks.get()
        self.assertEqual(self.call(shop_reviewer, reverse('catalogue-review-task', args=[task.pk, 'claim'])).status_code, 403)
        self.review(task)
        claim = reverse('catalogue-approval-group', args=[academic.pk, 'claim'])
        self.assertEqual(self.call(shop_approver, claim).status_code, 403)

    def test_reviewer_without_department_reviews_categories_only_for_their_schools(self):
        req = self.submitted()
        task = req.approval_groups.get(procurement_class='academic').review_tasks.get()
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        elsewhere = self.reviewer_without_department('elsewhere',
            School.objects.create(name='Other school', code='CAT-OTHER'))
        self.assertEqual(self.call(elsewhere, url).status_code, 403)
        own_school = self.reviewer_without_department('own-school', self.school)
        self.assertEqual(self.call(own_school, url).status_code, 200)

    def test_school_wide_reviewer_covers_its_departments_despite_departments_elsewhere(self):
        # A Deputy Head placed at the school without a department, who also
        # sits in a department at another school.
        req = self.submitted()
        task = req.approval_groups.get(procurement_class='academic').review_tasks.get()
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        other_school = School.objects.create(name='Other school', code='CAT-OTHER')
        elsewhere = Department.objects.create(name='Elsewhere team', code='CAT-ELSE')
        deputy = self.reviewer_without_department('deputy', self.school)
        DepartmentMembership.objects.create(user=deputy, school=other_school, department=elsewhere)
        self.assertEqual(self.call(deputy, url).status_code, 200)

    def test_request_department_limits_reviewers_not_placed_at_the_school(self):
        DepartmentMembership.objects.create(user=self.requester, school=self.school, department=self.department)
        response = self.call(self.requester, reverse('requisition-list'), {
            'routing_mode': 'catalogue', 'school': self.school.pk, 'classification': 'non_academic',
            'department': self.department.pk, 'title': 'Office installation', 'request_type': 'services',
            'required_date': (timezone.localdate() + timedelta(days=40)).isoformat(),
            'items': [{'catalogue_item': self.service.pk, 'requested_classification': 'non_academic', 'item_type': 'services', 'quantity': 1, 'unit': 'Day',
                       'notes': 'Install in the reception office'}]})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.call(self.requester, reverse('requisition-submit', args=[response.data['id']])).status_code, 200)
        task = Requisition.objects.get(pk=response.data['id']).approval_groups.get().review_tasks.get()
        self.assertEqual(task.department, self.department)
        url = reverse('catalogue-review-task', args=[task.pk, 'claim'])
        elsewhere = Department.objects.create(name='Elsewhere team', code='CAT-ELSE')
        outsider = self.reviewer_without_department('dept-only')
        DepartmentMembership.objects.create(user=outsider, department=elsewhere)
        self.assertEqual(self.call(outsider, url).status_code, 403)
        member = self.reviewer_without_department('dept-member')
        DepartmentMembership.objects.create(user=member, department=self.department)
        self.assertEqual(self.call(member, url).status_code, 200)

    def test_inactive_reviewing_department_does_not_block_submission(self):
        self.department.is_active = False
        self.department.save()
        req = self.draft()
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)

    def test_request_classification_routes_every_line_to_one_approver(self):
        req = self.draft()
        req.classification = 'non_academic'
        req.save(update_fields=['classification'])
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        # The learning device is academic in the catalogue; the request's class wins.
        self.assertEqual(list(req.approval_groups.values_list('procurement_class', flat=True)), ['non_academic'])
        self.assertEqual(set(req.items.values_list('procurement_class', flat=True)), {'non_academic'})

    def test_request_classification_is_saved(self):
        response = self.call(self.requester, reverse('requisition-list'), {
            'routing_mode': 'catalogue', 'school': self.school.pk, 'classification': 'academic',
            'title': 'Lesson devices', 'request_type': 'goods', 'items': []})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['classification'], 'academic')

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

    def test_request_submits_and_is_approved_without_a_school_budget(self):
        # No approved budget (and so no estimating prices) for the school.
        self.budget.delete()
        req = self.submitted()
        groups = list(req.approval_groups.all())
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(group.budget is None for group in groups))
        # Lines without an estimate count as zero rather than blocking.
        self.assertFalse(req.items.exclude(estimated_unit_cost=None).exists())
        academic = req.approval_groups.get(procurement_class='academic')
        self.review(academic.review_tasks.get())
        response = self.decide_group_as(self.academic, academic.pk, {'action': 'approve', 'revision': academic.revision})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(req.fulfilment_requests.get().status, 'APPROVED')

    def test_lines_take_the_catalogue_item_price(self):
        self.budget.delete()  # no school budget prices: the item's own price applies
        self.book.unit_price = Decimal('120.00')
        self.book.save()
        req = self.submitted()
        line = req.items.get(catalogue_item=self.book)
        self.assertEqual(line.estimated_unit_cost, Decimal('120.00'))
        self.assertIsNone(req.items.get(catalogue_item=self.service).estimated_unit_cost)  # no price anywhere
        # UAT 22 Dec: reviewers check specifications only and get no prices.
        self.client.force_authenticate(self.expert)
        row = next(entry for entry in self.client.get(reverse('catalogue-workflow-queue')).data['results'] if entry['id'] == req.pk)
        self.assertIsNone(row['total'])
        detail = self.client.get(reverse('requisition-detail', args=[req.pk])).data
        self.assertTrue(detail['prices_hidden'])
        self.assertTrue(all(item['estimated_unit_cost'] is None for item in detail['items']))
        # The requester still sees their own request's amounts.
        self.client.force_authenticate(self.requester)
        detail = self.client.get(reverse('requisition-detail', args=[req.pk])).data
        prices = {item['catalogue_item']: item['estimated_unit_cost'] for item in detail['items']}
        self.assertEqual(prices[self.book.pk], '120.00')
        self.assertIsNone(prices[self.service.pk])

    def test_entered_estimate_must_be_positive(self):
        req = self.draft()
        req.items.filter(catalogue_item=self.book).update(estimated_unit_cost=0)
        response = self.call(self.requester, reverse('requisition-submit', args=[req.pk]))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('An estimated price must be more than zero.', str(response.data))

    def test_higher_limit_uses_whole_request_not_each_group(self):
        cfo = get_user_model().objects.create_user('catalogue-cfo')
        cfo.groups.add(Group.objects.get_or_create(name='CFO')[0])
        AuthIdentity.objects.create(user=cfo, issuer='https://auth.example.test', subject='cfo', can_approve_requests=True,
            permission_codes=['pms.cfo.approve'], grants_checked_at=timezone.now())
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
        original = list(req.items.order_by('pk').values_list('procurement_class', flat=True))
        self.book.procurement_class = 'non_academic'
        self.book.save()
        self.assertEqual(list(req.items.order_by('pk').values_list('procurement_class', flat=True)), original)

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

    def test_department_members_with_reviewer_grant_are_listed_for_its_categories(self):
        from departments.structure import ReviewerCategorySerializer

        reviewers = lambda: ReviewerCategorySerializer(self.category).data['reviewers']
        self.department.reviewer_staff.remove(self.expert)
        # An inactive membership (e.g. a removed Auth placement) does not count.
        membership = DepartmentMembership.objects.create(user=self.expert, department=self.department,
            assignment_source=DepartmentMembership.AssignmentSource.AUTH, is_active=False)
        self.assertNotIn(self.expert.pk, reviewers())
        membership.is_active = True
        membership.save()
        self.assertIn(self.expert.pk, reviewers())
        # Membership without the ability to review is not enough.
        self.expert.auth_identity.can_review_requests = False
        self.expert.auth_identity.save()
        self.assertNotIn(self.expert.pk, reviewers())

    def test_approver_must_claim_and_only_the_claimant_decides(self):
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        self.review(academic.review_tasks.get())
        claim = reverse('catalogue-approval-group', args=[academic.pk, 'claim'])
        decision = reverse('catalogue-approval-group', args=[academic.pk, 'decision'])
        approve = {'action': 'approve', 'revision': academic.revision}
        # Deciding without a claim is refused.
        self.assertEqual(self.call(self.academic, decision, approve).status_code, 403)
        response = self.call(self.academic, claim)
        self.assertEqual(response.status_code, 200, response.data)
        group = next(row for row in response.data['groups'] if row['id'] == academic.pk)
        self.assertEqual((group['can_decide'], group['can_claim'], group['claimed_by']), (True, False, self.academic.pk))
        # The other approver sees who has it and can neither claim nor decide.
        self.client.force_authenticate(self.admin)
        other = next(row for row in self.client.get(reverse('catalogue-workflow-queue')).data['results'][0]['groups']
                     if row['id'] == academic.pk)
        self.assertEqual((other['can_claim'], other['can_decide'], other['claimed_by_name']), (False, False, 'academic-approver'))
        self.assertEqual(self.call(self.admin, claim).status_code, 409)
        self.assertEqual(self.call(self.admin, decision, approve).status_code, 403)
        # The requester can never claim.
        self.assertEqual(self.call(self.requester, claim).status_code, 403)
        self.assertEqual(self.call(self.academic, decision, approve).status_code, 200)
        # The approver's table shows who asked, for where, and the value.
        self.client.force_authenticate(self.academic)
        row = self.client.get(reverse('catalogue-workflow-queue')).data['results'][0]
        self.assertEqual((row['requester_name'], row['destination'], row['total']),
                         ('catalogue-requester', 'Catalogue school', '250.00'))

    def test_approver_reads_the_cost_against_the_budget_available(self):
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        self.review(academic.review_tasks.get())
        self.client.force_authenticate(self.academic)
        row = next(r for r in self.client.get(reverse('catalogue-workflow-queue')).data['results'] if r['id'] == req.pk)
        self.assertEqual(row['total'], '250.00')
        self.assertEqual((row['budget']['amount'], row['budget']['available']), ('1000.00', '750.00'))
        self.assertIn('Catalogue school', row['budget']['name'])
        # Reviewers get neither the cost nor the budget.
        self.client.force_authenticate(self.expert)
        row = next(r for r in self.client.get(reverse('catalogue-workflow-queue')).data['results'] if r['id'] == req.pk)
        self.assertIsNone(row['budget'])

    def test_decision_history_lists_own_reviews_and_approvals(self):
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        self.review(academic.review_tasks.get())
        self.decide_group_as(self.academic, academic.pk, {'action': 'approve', 'revision': academic.revision})
        url = reverse('catalogue-decision-history')
        self.client.force_authenticate(self.academic)
        rows = self.client.get(url).data['results']
        self.assertEqual([(row['requisition'], row['decision'], row['stage']) for row in rows],
                         [(req.pk, 'approved', 'approval')])
        self.client.force_authenticate(self.expert)
        rows = self.client.get(url).data['results']
        self.assertEqual([(row['decision'], row['stage'], row['detail']) for row in rows], [('approved', 'review', 'General review')])
        self.assertEqual(self.client.get(f'{url}?decision=rejected').data['count'], 0)
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get(url).data['count'], 0)

    def test_claim_passes_on_when_the_claimant_is_no_longer_an_approver(self):
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        self.review(academic.review_tasks.get())
        claim = reverse('catalogue-approval-group', args=[academic.pk, 'claim'])
        self.assertEqual(self.call(self.academic, claim).status_code, 200)
        self.academic.auth_identity.can_approve_requests = False
        self.academic.auth_identity.save()
        self.assertEqual(self.call(self.admin, claim).status_code, 200)
        academic.refresh_from_db()
        self.assertEqual(academic.claimed_by, self.admin)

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
        self.assertEqual(response.data['departments'], [])

    def non_academic_draft(self, **fields):
        return self.call(self.requester, reverse('requisition-list'), {
            'routing_mode': 'catalogue', 'school': self.school.pk, 'classification': 'non_academic',
            'title': 'Office installation', 'request_type': 'services',
            'required_date': (timezone.localdate() + timedelta(days=40)).isoformat(),
            'items': [{'catalogue_item': self.service.pk, 'requested_classification': 'non_academic', 'item_type': 'services', 'quantity': 1, 'unit': 'Day',
                       'notes': 'Install in the reception office'}], **fields})

    def test_lookup_lists_the_requesters_departments_at_each_school(self):
        finance = Department.objects.create(name='Finance office', code='CAT-FIN')
        elsewhere = School.objects.create(name='Other school', code='CAT-OTHER')
        DepartmentMembership.objects.create(user=self.requester, school=self.school, department=self.department)
        DepartmentMembership.objects.create(user=self.requester, department=finance)
        DepartmentMembership.objects.create(user=self.requester, school=elsewhere,
            department=Department.objects.create(name='Other school office', code='CAT-OTH'))
        self.client.force_authenticate(self.requester)
        response = self.client.get('/api/requisition-lookups/requester/?workflow=catalogue')
        self.assertEqual(response.status_code, 200, response.data)
        school = next(entry for entry in response.data['assignments'] if entry['school'] == self.school.pk and not entry['section'])
        self.assertEqual(school['departments'], [
            {'id': self.department.pk, 'name': 'Digital Transformation'},
            {'id': finance.pk, 'name': 'Finance office'},
        ])

    def test_non_academic_school_request_keeps_the_chosen_department(self):
        DepartmentMembership.objects.create(user=self.requester, school=self.school, department=self.department)
        response = self.non_academic_draft(department=self.department.pk)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['department'], self.department.pk)
        self.assertEqual(response.data['department_name'], 'Digital Transformation')

    def staff(self, username, *, approve=False, **membership):
        user = get_user_model().objects.create_user(username)
        AuthIdentity.objects.create(user=user, issuer='https://auth.example.test', subject=username,
            can_review_requests=not approve, can_approve_requests=approve, grants_checked_at=timezone.now(),
            permission_codes=ALL_APPROVE_CLASSES if approve else ALL_REVIEW_CLASSES)
        if membership:
            DepartmentMembership.objects.create(user=user, **membership)
        return user

    def test_request_department_decides_its_reviewers_but_not_its_approvers(self):
        from . import catalogue_workflow as workflow
        office = Department.objects.create(name='Estates office', code='CAT-EST')
        DepartmentMembership.objects.create(user=self.requester, school=self.school, department=office)
        req = Requisition.objects.get(pk=self.non_academic_draft(department=office.pk).data['id'])
        self.assertEqual(self.call(self.requester, reverse('requisition-submit', args=[req.pk])).status_code, 200)
        group = req.approval_groups.get()
        task = group.review_tasks.get()
        self.assertEqual(task.department, office)
        self.assertEqual(req.items.get().reviewer_department, office)

        in_office = self.staff('office-reviewer', school=self.school, department=office)
        other_department = self.staff('it-reviewer', school=self.school, department=self.department)
        whole_school = self.staff('deputy-reviewer', school=self.school)
        head = self.staff('office-head', school=self.school, department=self.department)
        office.head = head
        office.save()
        reviewers = set(workflow.eligible_reviewers(task).values_list('pk', flat=True))
        self.assertTrue({in_office.pk, whole_school.pk, head.pk} <= reviewers)
        self.assertNotIn(other_department.pk, reviewers)

        office_head = self.staff('office-approver', approve=True, school=self.school, department=office)
        it_head = self.staff('it-approver', approve=True, school=self.school, department=self.department)
        unattached = self.staff('central-approver', approve=True)
        # The Head of Admin approves for every department, wherever they are placed.
        approvers = set(workflow.group_approvers(group).values_list('pk', flat=True))
        self.assertTrue({office_head.pk, it_head.pk, unattached.pk, self.academic.pk, self.admin.pk} <= approvers)

    def test_request_without_department_keeps_every_school_reviewer_and_approver(self):
        from . import catalogue_workflow as workflow
        req = Requisition.objects.get(pk=self.non_academic_draft().data['id'])
        self.assertEqual(self.call(self.requester, reverse('requisition-submit', args=[req.pk])).status_code, 200)
        group = req.approval_groups.get()
        it_reviewer = self.staff('it-reviewer', school=self.school, department=self.department)
        it_head = self.staff('it-approver', approve=True, school=self.school, department=self.department)
        self.assertTrue(workflow.eligible_reviewers(group.review_tasks.get()).filter(pk=it_reviewer.pk).exists())
        self.assertTrue(workflow.group_approvers(group).filter(pk=it_head.pk).exists())

    def test_department_must_be_one_of_the_requesters(self):
        response = self.non_academic_draft(department=self.department.pk)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('department', response.data)

    def test_academic_request_takes_no_department(self):
        DepartmentMembership.objects.create(user=self.requester, school=self.school, department=self.department)
        response = self.non_academic_draft(department=self.department.pk, classification='academic')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('department', response.data)
        response = self.non_academic_draft(department=self.department.pk)
        self.assertEqual(response.status_code, 201, response.data)
        changed = self.call(self.requester, reverse('requisition-detail', args=[response.data['id']]),
                            {'classification': 'academic'}, method='patch')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertIsNone(changed.data['department'])

    def test_shop_request_uses_shop_budget_and_its_linked_approvers(self):
        shop = Shop.objects.create(name='Catalogue shop')
        DepartmentMembership.objects.create(user=self.requester, shop=shop)
        DepartmentMembership.objects.create(user=self.admin, shop=shop)
        OrganisationBudget.objects.create(shop=shop, financial_year=self.year, amount=500, approved=True, created_by=self.admin, approved_by=self.finance)
        self.service.procurement_class = 'shop_services'
        self.service.save()
        result = self.call(self.requester, reverse('requisition-list'), {'routing_mode': 'catalogue', 'shop': shop.pk,
            'classification': 'academic', 'title': 'Shop service', 'request_type': 'services', 'required_date': (timezone.localdate()+timedelta(days=40)).isoformat(),
            'items': [{'catalogue_item': self.service.pk, 'requested_classification': 'non_academic', 'quantity': 1, 'unit': 'Day', 'notes': 'Fit the shop counter', 'estimated_unit_cost': '50.00'}]})
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['classification'], '')  # shops carry no academic class
        result = self.call(self.requester, reverse('requisition-submit', args=[result.data['id']]))
        self.assertEqual(result.status_code, 200, result.data)
        group = Requisition.objects.get(pk=result.data['id']).approval_groups.get()
        from .catalogue_workflow import group_approvers
        self.assertEqual(list(group_approvers(group)), [self.admin])
        self.assertIsNone(group.approver)
        self.assertEqual(group.procurement_class, 'shop_services')


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
@override_settings(OIDC_ISSUER='https://auth.example.test', CATALOGUE_FINANCE_STEP=False)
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


@override_settings(OIDC_ISSUER='https://auth.example.test')
class CatalogueRequestClassTests(APITestCase):
    """Reviewers and approvers act only on their classes of request: academic,
    non-academic or shop (``pms.requisition.review.*`` / ``.approve.*``)."""

    setUp = CatalogueWorkflowTests.setUp
    call = CatalogueWorkflowTests.call
    draft = CatalogueWorkflowTests.draft
    submitted = CatalogueWorkflowTests.submitted

    def person(self, username, *codes, review=False, approve=False, school=None, shop=None):
        user = get_user_model().objects.create_user(username)
        AuthIdentity.objects.create(user=user, issuer='https://auth.example.test', subject=username,
            can_review_requests=review, can_approve_requests=approve, permission_codes=list(codes),
            grants_checked_at=timezone.now())
        if school or shop:
            DepartmentMembership.objects.create(user=user, school=school, shop=shop)
        return user

    def general_tasks(self):
        req = self.submitted()
        return (req.approval_groups.get(procurement_class='academic').review_tasks.get(),
                req.approval_groups.get(procurement_class='non_academic').review_tasks.get())

    def test_role_defaults_follow_the_organogram(self):
        from shared_auth import authorization as a
        defaults = a.role_permissions()
        expected = {
            a.DEPUTY_HEAD_TEACHER: {a.REVIEW_ACADEMIC_PERMISSION, a.REVIEW_NON_ACADEMIC_PERMISSION},
            a.HEAD_OF_DEPARTMENT: {a.REVIEW_NON_ACADEMIC_PERMISSION},
            a.OPERATIONS_MANAGER: {a.REVIEW_SHOP_PERMISSION},
            a.HEAD_OF_SCHOOL: {a.APPROVE_ACADEMIC_PERMISSION, a.APPROVE_NON_ACADEMIC_PERMISSION},
            a.HEAD_OF_ADMIN: {a.APPROVE_NON_ACADEMIC_PERMISSION},
            a.RECTOR: {a.APPROVE_ACADEMIC_PERMISSION, a.APPROVE_NON_ACADEMIC_PERMISSION},
            a.GENERAL_MANAGER: {a.APPROVE_SHOP_PERMISSION},
        }
        class_codes = set(a.REQUEST_CLASS_PERMISSIONS.values())
        for role in a.ROLES:
            self.assertEqual(defaults[role] & class_codes, expected.get(role, set()), role)
        # Auth derives each code from the permission's name; every one maps back.
        aliases = a.auth_code_aliases()
        for code in class_codes:
            self.assertEqual(aliases[a._snake(a.auth_name(code))], code)

    def test_general_reviews_go_to_reviewers_of_that_class(self):
        from . import catalogue_workflow as workflow
        from shared_auth.authorization import REVIEW_ACADEMIC_PERMISSION, REVIEW_NON_ACADEMIC_PERMISSION
        deputy = self.person('deputy', REVIEW_ACADEMIC_PERMISSION, REVIEW_NON_ACADEMIC_PERMISSION,
                             review=True, school=self.school)
        hod = self.person('hod', REVIEW_NON_ACADEMIC_PERMISSION, review=True, school=self.school)
        bare = self.person('bare-reviewer', review=True, school=self.school)
        academic, non_academic = self.general_tasks()
        self.assertTrue(workflow.eligible_reviewers(academic).filter(pk=deputy.pk).exists())
        self.assertFalse(workflow.eligible_reviewers(academic).filter(pk=hod.pk).exists())
        self.assertTrue(workflow.eligible_reviewers(non_academic).filter(pk=hod.pk).exists())
        # The review grant alone, without a class, reviews nothing.
        for task in (academic, non_academic):
            self.assertFalse(workflow.eligible_reviewers(task).filter(pk=bare.pk).exists())
        refused = self.call(hod, reverse('catalogue-review-task', args=[academic.pk, 'claim']))
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.call(hod, reverse('catalogue-review-task', args=[non_academic.pk, 'claim'])).status_code, 200)

    def test_department_reviewers_review_only_their_classes(self):
        from . import catalogue_workflow as workflow
        from shared_auth.authorization import REVIEW_NON_ACADEMIC_PERMISSION
        it_hod = self.person('it-hod', REVIEW_NON_ACADEMIC_PERMISSION, review=True, school=self.school)
        self.department.reviewer_staff.add(it_hod)
        req = self.submitted()
        task = req.approval_groups.get(procurement_class='academic').review_tasks.get()
        self.assertIsNone(task.reviewer_category)
        self.assertIsNone(task.department)
        # Department staff still review only their classes: a non-academic reviewer cannot review academic items.
        self.assertFalse(workflow.eligible_reviewers(task).filter(pk=it_hod.pk).exists())

    def test_approvers_decide_only_their_classes(self):
        from . import catalogue_workflow as workflow
        from shared_auth import authorization as a
        # Linked to no school or shop: they approve everywhere, for their classes only.
        rector = self.person('rector', a.APPROVE_ACADEMIC_PERMISSION, a.APPROVE_NON_ACADEMIC_PERMISSION, approve=True)
        head_of_admin = self.person('head-of-admin', a.APPROVE_NON_ACADEMIC_PERMISSION, approve=True)
        gm = self.person('gm', a.APPROVE_SHOP_PERMISSION, approve=True)
        head_of_school = self.person('head-of-school', a.APPROVE_ACADEMIC_PERMISSION, a.APPROVE_NON_ACADEMIC_PERMISSION,
                                     approve=True, school=self.school)
        req = self.submitted()
        academic = req.approval_groups.get(procurement_class='academic')
        non_academic = req.approval_groups.get(procurement_class='non_academic')
        approvers = lambda group: set(workflow.group_approvers(group).values_list('pk', flat=True))
        self.assertTrue({rector.pk, head_of_school.pk} <= approvers(academic))
        self.assertNotIn(head_of_admin.pk, approvers(academic))
        self.assertTrue({rector.pk, head_of_admin.pk, head_of_school.pk} <= approvers(non_academic))
        self.assertFalse({gm.pk} & (approvers(academic) | approvers(non_academic)))

    def test_shop_requests_go_to_shop_reviewers_and_approvers(self):
        from shared_auth import authorization as a
        from shared_auth.grants import requisition_approvers, reviewed_shop_ids, shop_reviewers
        shop = Shop.objects.create(name='Class shop')
        ops = self.person('ops-manager', a.REVIEW_SHOP_PERMISSION, review=True, shop=shop)
        deputy = self.person('shop-deputy', a.REVIEW_ACADEMIC_PERMISSION, a.REVIEW_NON_ACADEMIC_PERMISSION,
                             review=True, shop=shop)
        gm = self.person('shop-gm', a.APPROVE_SHOP_PERMISSION, approve=True)
        rector = self.person('shop-rector', a.APPROVE_ACADEMIC_PERMISSION, a.APPROVE_NON_ACADEMIC_PERMISSION, approve=True)
        self.assertEqual(list(shop_reviewers(shop)), [ops])
        self.assertEqual(reviewed_shop_ids(ops), [shop.pk])
        self.assertEqual(reviewed_shop_ids(deputy), [])
        approvers = requisition_approvers(shop=shop, classifications=['shop_services'])
        self.assertIn(gm, approvers)
        self.assertNotIn(rector, approvers)


@override_settings(OIDC_ISSUER='https://auth.example.test')
class CatalogueFinanceStepTests(APITestCase):
    """UAT 22 Dec: Reviewer -> Approver -> Finance -> Procurement by default."""

    setUp = CatalogueWorkflowTests.setUp
    call = CatalogueWorkflowTests.call
    draft = CatalogueWorkflowTests.draft
    submitted = CatalogueWorkflowTests.submitted
    decide_group_as = CatalogueWorkflowTests.decide_group_as
    review = CatalogueWorkflowTests.review

    def school_approved(self):
        req = self.submitted()
        for group, approver in ((req.approval_groups.get(procurement_class='academic'), self.academic),
                                (req.approval_groups.get(procurement_class='non_academic'), self.admin)):
            for task in group.review_tasks.all():
                self.review(task)
            group.refresh_from_db()
            response = self.decide_group_as(approver, group.pk, {'action': 'approve', 'revision': group.revision})
            self.assertEqual(response.status_code, 200, response.data)
        req.refresh_from_db()
        return req

    def test_school_approval_hands_the_request_to_finance_then_procurement(self):
        from notifications.models import Notification
        procurement = get_user_model().objects.create_user('catalogue-procurement')
        procurement.groups.add(Group.objects.get_or_create(name='Procurement Officer')[0])
        req = self.school_approved()
        self.assertEqual(req.status, 'SUBMITTED')
        self.assertFalse(req.fulfilment_requests.exists())
        escalation = req.catalogue_escalations.get()
        self.assertEqual(escalation.level.role, 'Finance')

        self.client.force_authenticate(self.finance)
        row = next(r for r in self.client.get(reverse('catalogue-workflow-queue')).data['results'] if r['id'] == req.pk)
        self.assertTrue(row['higher_approvals'][0]['can_decide'])

        with self.captureOnCommitCallbacks(execute=True):
            decided = self.call(self.finance, reverse('catalogue-escalation-decision', args=[escalation.pk]),
                {'action': 'approve', 'reason': '', 'revision': req.catalogue_revision})
        self.assertEqual(decided.status_code, 200, decided.data)
        req.refresh_from_db()
        self.assertEqual(req.status, 'COMPLETED')
        self.assertEqual(req.fulfilment_requests.count(), 2)
        self.assertEqual(Notification.objects.filter(recipient=procurement, title='Approved request ready for sourcing').count(), 2)

    def test_an_existing_finance_level_is_reused_and_can_be_switched_off(self):
        level = ApprovalLevel.objects.create(name='Finance check', role='Finance officer', order=2)
        req = self.school_approved()
        self.assertEqual(req.catalogue_escalations.get().level, level)
        level.is_active = False
        level.save()
        other = self.school_approved()
        self.assertFalse(other.catalogue_escalations.exists())
        self.assertEqual(other.status, 'COMPLETED')


@override_settings(OIDC_ISSUER='https://auth.example.test')
class CatalogueHolderTests(APITestCase):
    """UAT 22 Dec: show who holds the request ("Finance – Martha") and the next action."""

    setUp = CatalogueWorkflowTests.setUp
    call = CatalogueWorkflowTests.call
    draft = CatalogueWorkflowTests.draft
    submitted = CatalogueWorkflowTests.submitted
    decide_group_as = CatalogueWorkflowTests.decide_group_as
    review = CatalogueWorkflowTests.review
    school_approved = CatalogueFinanceStepTests.school_approved

    def holder(self, req):
        self.client.force_authenticate(self.requester)
        return self.client.get(reverse('requisition-detail', args=[req.pk])).data['current_holder']

    def test_holder_follows_the_request_from_review_to_procurement(self):
        from notifications.models import Notification
        self.finance.first_name, self.finance.last_name = 'Martha', 'Finance'
        self.finance.save()
        procurement = get_user_model().objects.create_user('catalogue-buyer', first_name='Paul')
        procurement.groups.add(Group.objects.get_or_create(name='Procurement Officer')[0])
        req = self.submitted()
        holder = self.holder(req)
        self.assertEqual(holder['stage'], 'Review')
        self.assertIn('catalogue-expert', [person['name'] for person in holder['people']])

        req = self.school_approved()
        holder = self.holder(req)
        self.assertEqual((holder['stage'], holder['label']), ('Finance budget check', 'Finance – Martha Finance'))
        self.assertIn('budget', holder['next_action'])

        escalation = req.catalogue_escalations.get()
        with self.captureOnCommitCallbacks(execute=True):
            self.call(self.finance, reverse('catalogue-escalation-decision', args=[escalation.pk]),
                {'action': 'approve', 'reason': '', 'revision': req.catalogue_revision})
        holder = self.holder(req)
        self.assertEqual((holder['stage'], holder['label']), ('Sourcing', 'Procurement Officer – Paul'))
        self.assertTrue(Notification.objects.filter(recipient=self.requester, title='Request approved').exists())

    def stages(self, req):
        self.client.force_authenticate(self.requester)
        stages = self.client.get(reverse('requisition-tracking', args=[req.pk])).data['approval_stages']
        return [(stage['name'], stage['state']) for stage in stages]

    def test_progress_follows_the_catalogue_workflow_to_finance_then_procurement(self):
        procurement = get_user_model().objects.create_user('catalogue-buyer-2')
        procurement.groups.add(Group.objects.get_or_create(name='Procurement Officer')[0])
        req = self.submitted()
        self.assertEqual(self.stages(req), [('Review', 'current'), ('Approval', 'upcoming'),
                                            ('Finance budget check', 'upcoming'), ('Procurement', 'upcoming')])

        req = self.school_approved()
        self.assertEqual(self.stages(req), [('Review', 'completed'), ('Approval', 'completed'),
                                            ('Finance budget check', 'current'), ('Procurement', 'upcoming')])

        escalation = req.catalogue_escalations.get()
        with self.captureOnCommitCallbacks(execute=True):
            self.call(self.finance, reverse('catalogue-escalation-decision', args=[escalation.pk]),
                {'action': 'approve', 'reason': '', 'revision': req.catalogue_revision})
        self.assertEqual(self.stages(req), [('Review', 'completed'), ('Approval', 'completed'),
                                            ('Finance budget check', 'completed'), ('Procurement', 'current')])


@override_settings(OIDC_ISSUER='https://auth.example.test', PMS_SSO_ENABLED=True)
class RequestAnyPlacePermissionTests(APITestCase):
    """Head of Admin, Rector, Finance and the CFO request for any school; the GM and Operations Manager for any shop."""

    def setUp(self):
        from shared_auth.grants import REQUEST_ALL_SCHOOLS_PERMISSION, REQUEST_ALL_SHOPS_PERMISSION, REQUEST_PERMISSION
        users = get_user_model().objects
        self.linked = School.objects.create(name='Linked school', code='ANY-LINKED')
        self.other = School.objects.create(name='Other school', code='ANY-OTHER')
        self.shop = Shop.objects.create(name='Any shop')
        self.people = {}
        for name, codes in [('plain', []), ('schools', [REQUEST_ALL_SCHOOLS_PERMISSION]), ('shops', [REQUEST_ALL_SHOPS_PERMISSION])]:
            user = users.create_user(f'any-{name}')
            AuthIdentity.objects.create(user=user, issuer='https://auth.example.test', subject=user.username,
                                        grants_checked_at=timezone.now(), permission_codes=[REQUEST_PERMISSION, *codes])
            DepartmentMembership.objects.create(user=user, school=self.linked, is_primary=True)
            self.people[name] = user

    def destinations(self, user):
        self.client.force_authenticate(user)
        response = self.client.get('/api/requisition-lookups/requester/?workflow=catalogue')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_default_roles(self):
        from shared_auth.authorization import role_permissions
        granted = role_permissions()
        self.assertEqual({role for role, codes in granted.items() if 'pms.request.all_schools' in codes},
                         {'Head of Admin', 'Rector', 'Finance', 'Chief Financial Officer'})
        self.assertEqual({role for role, codes in granted.items() if 'pms.request.all_shops' in codes},
                         {'General Manager', 'Operations Manager'})

    def test_all_schools_lists_and_allows_every_school_but_no_other_shop(self):
        from .catalogue_workflow import destination_allowed
        data = self.destinations(self.people['schools'])
        self.assertEqual(data['school'], self.linked.pk, 'the linked school stays the default')
        schools = {row['school'] for row in data['assignments'] if row['school']}
        self.assertEqual(schools, {self.linked.pk, self.other.pk})
        self.assertFalse(any(row['shop'] for row in data['assignments']))
        self.assertTrue(destination_allowed(self.people['schools'], school=self.other))
        self.assertFalse(destination_allowed(self.people['schools'], shop=self.shop))

    def test_all_shops_lists_and_allows_every_shop_but_no_other_school(self):
        from .catalogue_workflow import destination_allowed
        data = self.destinations(self.people['shops'])
        self.assertIn(self.shop.pk, {row['shop'] for row in data['assignments']})
        self.assertNotIn(self.other.pk, {row['school'] for row in data['assignments']})
        self.assertTrue(destination_allowed(self.people['shops'], shop=self.shop))
        self.assertFalse(destination_allowed(self.people['shops'], school=self.other))

    def test_without_the_permission_only_linked_places(self):
        from .catalogue_workflow import destination_allowed
        data = self.destinations(self.people['plain'])
        self.assertEqual({row['school'] for row in data['assignments']}, {self.linked.pk})
        self.assertFalse(destination_allowed(self.people['plain'], school=self.other))
        self.assertFalse(destination_allowed(self.people['plain'], shop=self.shop))
