from datetime import timedelta
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel, Delegation
from approvals.routing import covered_reviewers
from audit.models import AuditLog
from catalogue.models import CatalogueSubmission
from configuration.models import BudgetAllocation, EscalationRule, FinancialYear, WorkflowRoute, WorkflowRouteStage, ConfigurationChange
from configuration.services import organisation_today
from departments.models import CostCenter, Department, School
from notifications.models import Notification, NotificationEvent
from notifications.services import process_finance_notifications
from requisitions.models import Requisition, RequisitionItem
from requisitions.services import get_approvers, approval_level_for_user, alert_approvers

User = get_user_model()


class RuntimeRoutingTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='routing-admin', is_staff=True)
        self.requester = User.objects.create_user(username='requester')
        self.head = User.objects.create_user(username='head')
        self.cover = User.objects.create_user(username='cover')
        self.cfo = User.objects.create_user(username='cfo')
        self.cfo.groups.add(Group.objects.get_or_create(name='CFO')[0])
        self.school = School.objects.create(name='Kibuli', code='KIB', owner=self.head)
        self.department = Department.objects.create(name='Science', code='SCI', campus='Kibuli', head=self.head)
        self.department.campuses.add(self.school)
        # Department Head approval checks the department budget, so give it one.
        today = organisation_today()
        year = FinancialYear.objects.create(name='Routing year', start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31))
        centre = CostCenter.objects.create(name='Science budget', code='SCI-ROUTING', department=self.department)
        BudgetAllocation.objects.create(cost_center=centre, financial_year=year, amount='1000.00')
        self.level = ApprovalLevel.objects.create(name='Department review', role='Department Head', order=1)
        self.next_level = ApprovalLevel.objects.create(name='Finance review', role='Finance', order=2)
        self.route = WorkflowRoute.objects.create(name='Normal', code='WF-1')
        WorkflowRouteStage.objects.create(route=self.route, approval_level=self.level, order=1, name='Department')
        WorkflowRouteStage.objects.create(route=self.route, approval_level=self.next_level, order=2, name='Finance')
        self.req = Requisition.objects.create(title='Chalk', requester=self.requester, department=self.department,
            request_type='goods', status='SUBMITTED', workflow_route=self.route,
            current_level=self.level, submitted_at=timezone.now() - timedelta(hours=3))
        RequisitionItem.objects.create(requisition=self.req, custom_name='Chalk', quantity=1, unit='box', estimated_unit_cost=10)
        self.client.force_authenticate(self.admin)

    def delegate(self, **kwargs):
        today = organisation_today()
        values = dict(delegator=self.head, delegate=self.cover, scope='Kibuli',
            start_date=today, end_date=today + timedelta(days=2), is_active=True)
        values.update(kwargs)
        return Delegation.objects.create(**values)

    def test_offline_approver_still_receives_request_and_notification(self):
        self.assertIsNone(self.head.last_login)
        self.assertEqual(get_approvers(self.level, self.req), [self.head])
        alert_approvers(self.level, self.req)
        self.assertTrue(Notification.objects.filter(recipient=self.head, related_id=str(self.req.pk)).exists())

    def test_delegation_replaces_original_and_delegate_can_use_queue_and_approve(self):
        rule = self.delegate()
        alert_approvers(self.level, self.req)
        self.assertEqual(get_approvers(self.level, self.req), [self.cover])
        self.assertIsNone(approval_level_for_user(self.head, self.req))
        self.client.force_authenticate(self.cover)
        queue = self.client.get('/api/requisitions/review/')
        self.assertEqual(queue.status_code, 200, queue.data)
        self.assertIn(self.req.pk, [item['id'] for item in queue.data['results']])
        self.assertEqual(self.client.get(f'/api/requisitions/review/{self.req.pk}/').status_code, 200)
        approved = self.client.post(f'/api/requisitions/{self.req.pk}/approve/', {})
        self.assertEqual(approved.status_code, 200, approved.data)
        self.req.refresh_from_db()
        self.assertEqual(self.req.current_level, self.next_level)
        self.assertTrue(AuditLog.objects.filter(actor=self.cover, details__contains=f'delegation {rule.pk}').exists())
        self.assertFalse(self.cover.groups.exists())

    def test_expired_future_disabled_and_wrong_school_rules_do_not_apply(self):
        today = organisation_today()
        for changes in ({'end_date': today - timedelta(days=1)}, {'start_date': today + timedelta(days=1)},
                        {'is_active': False}, {'scope': 'Other school'}):
            rule = self.delegate(**changes)
            self.assertEqual(get_approvers(self.level, self.req), [self.head])
            rule.delete()
        rule = self.delegate()
        self.cover.is_active = False; self.cover.save()
        self.assertEqual(get_approvers(self.level, self.req), [self.head])

    def test_requester_cannot_gain_approval_through_delegation(self):
        self.delegate(delegate=self.requester)
        self.assertIsNone(approval_level_for_user(self.requester, self.req))
        self.assertEqual(get_approvers(self.level, self.req), [self.head])

    def test_school_configuration_queue_and_approval_follow_cover(self):
        self.delegate()
        result = self.client.post('/api/configuration/changes/', {'tab': 'Schools & departments',
            'effective': str(organisation_today()), 'record': {'id': 'new-dept', 'name': 'Catering',
            'kind': 'Department', 'scope': 'Kibuli', 'owner': 'Unassigned', 'value': '', 'details': {'campus_ids': [self.school.pk]}}}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        change_id = result.data['id']
        self.client.force_authenticate(self.head)
        self.assertEqual(self.client.post(f'/api/configuration/changes/{change_id}/review/', {'action': 'approve'}).status_code, 403)
        self.client.force_authenticate(self.cover)
        queue = self.client.get('/api/configuration/changes/?assigned=true')
        self.assertIn(change_id, [item['id'] for item in queue.data['results']])
        result = self.client.post(f'/api/configuration/changes/{change_id}/review/', {'action': 'approve'})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(Department.objects.filter(name='Catering').exists())
        self.assertEqual(ConfigurationChange.objects.get(pk=change_id).reviewed_by, self.cover)

    def test_catalogue_finance_cover_requires_finance_role(self):
        self.head.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.delegate(scope='All schools')
        item = CatalogueSubmission.objects.create(submitted_by=self.admin, rows=[])
        self.client.force_authenticate(self.cover)
        queue = self.client.get('/api/catalogue/submissions/')
        self.assertEqual(queue.status_code, 200, queue.data)
        self.assertNotIn(item.pk, [row['id'] for row in queue.data['results']])
        result = self.client.post(f'/api/catalogue/submissions/{item.pk}/review/', {'decision': 'reject', 'note': 'Needs details'}, format='json')
        self.assertEqual(result.status_code, 403, result.data)
        self.client.force_authenticate(self.head)
        self.assertEqual(self.client.post(f'/api/catalogue/submissions/{item.pk}/review/', {'decision':'reject','note':'Needs details'}).status_code, 200)

    def test_overdue_rules_notify_selected_role_for_non_finance_stage_once(self):
        rule = EscalationRule.objects.create(name='Department deadline', approval_level=self.level,
            route=self.route, scope='Kibuli', transfer_approval=False, escalate_after_hours=1, escalate_to_role='CFO', notify_delegator=False)
        process_finance_notifications()
        query = Notification.objects.filter(recipient=self.cfo, event=NotificationEvent.APPROVAL_OVERDUE, related_id=str(self.req.pk))
        self.assertEqual(query.count(), 1)
        process_finance_notifications()
        self.assertEqual(query.count(), 1)
        self.assertEqual(get_approvers(self.level, self.req), [self.head])
        self.assertFalse(Notification.objects.filter(recipient=self.head, event=NotificationEvent.APPROVAL_OVERDUE).exists())

    def test_explicit_transfer_changes_authority_but_preserves_stage_and_limits(self):
        rule = EscalationRule.objects.create(name='Transfer deadline', approval_level=self.level,
            route=self.route, scope='Kibuli', transfer_approval=True, escalate_after_hours=1, escalate_to_role='CFO')
        self.assertEqual(get_approvers(self.level, self.req), [self.cfo])
        self.assertIsNone(approval_level_for_user(self.head, self.req))
        self.client.force_authenticate(self.cfo)
        queue = self.client.get('/api/requisitions/review/')
        self.assertIn(self.req.pk, [item['id'] for item in queue.data['results']])
        self.level.approval_limit = 5; self.level.save()
        self.assertEqual(self.client.post(f'/api/requisitions/{self.req.pk}/approve/', {}).status_code, 403)
        self.level.approval_limit = 50; self.level.save()
        result = self.client.post(f'/api/requisitions/{self.req.pk}/approve/', {})
        self.assertEqual(result.status_code, 200, result.data)
        self.req.refresh_from_db()
        self.assertEqual(self.req.current_level, self.next_level)

    def test_disabled_and_other_school_escalations_do_not_transfer(self):
        rule = EscalationRule.objects.create(name='Transfer', scope='Other school', transfer_approval=True,
            escalate_after_hours=1, escalate_to_role='CFO')
        self.assertEqual(get_approvers(self.level, self.req), [self.head])
        rule.scope='Kibuli'; rule.is_active=False; rule.save()
        self.assertEqual(get_approvers(self.level, self.req), [self.head])

    def test_admin_saved_delegation_is_immediately_used_and_overlap_rejected(self):
        today = organisation_today()
        payload = {'delegator': self.head.pk, 'delegate': self.cover.pk, 'scope': 'Kibuli',
            'start_date': str(today), 'end_date': str(today + timedelta(days=1))}
        result = self.client.post('/api/delegations/', payload, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(get_approvers(self.level, self.req), [self.cover])
        self.assertEqual(self.client.post('/api/delegations/', payload, format='json').status_code, 400)
