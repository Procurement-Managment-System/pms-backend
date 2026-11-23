from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from approvals.models import ApprovalLevel
from catalogue.models import CatalogueItem
from configuration.models import SystemSetting, WorkflowRoute, WorkflowRouteStage
from departments.models import Department
from requisitions.models import Requisition, RequisitionItem
from requisitions.services import apply_emergency_deadline_policy, resolve_workflow_route


class AdministratorRoutingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='routing-cfo')
        self.user.groups.add(Group.objects.create(name='Chief Financial Officer'))
        self.department = Department.objects.create(name='Finance', code='FIN-ROUTE')
        self.request = Requisition(requester=self.user, department=self.department, title='Request', request_type='goods')
        self.default = WorkflowRoute.objects.create(name='Standard', code='STD-ROUTE', requisition_type='any', selection_priority=100)

    def test_priority_selects_requester_specific_route(self):
        chosen = WorkflowRoute.objects.create(name='CFO', code='CFO-ROUTE', requester_role='Chief Financial Officer', requester_department=self.department, requisition_type='goods', selection_priority=5)
        self.assertEqual(resolve_workflow_route(self.request), chosen)
        self.user.groups.clear()
        self.assertEqual(resolve_workflow_route(self.request), self.default)

    def test_equal_priority_overlaps_are_blocked(self):
        WorkflowRoute.objects.create(name='Duplicate', code='DUP-ROUTE', requisition_type='any', selection_priority=100)
        with self.assertRaises(ValidationError):
            resolve_workflow_route(self.request)

    def test_cfo_submission_uses_its_configured_route(self):
        head = ApprovalLevel.objects.create(name='Head review', role='Department Head', order=1)
        finance = ApprovalLevel.objects.create(name='Finance review', role='Finance', order=2)
        WorkflowRouteStage.objects.create(route=self.default, name='Head', order=1, approval_level=head)
        route = WorkflowRoute.objects.create(name='CFO request', code='CFO-SUBMIT', requester_role='Chief Financial Officer', requester_department=self.department, requisition_type='goods', selection_priority=5)
        WorkflowRouteStage.objects.create(route=route, name='Finance', order=1, approval_level=finance)
        finance_user = get_user_model().objects.create_user(username='route-finance')
        finance_user.groups.add(Group.objects.create(name='Finance'))
        item = CatalogueItem.objects.create(name='Routing item', type='goods')
        self.request.save()
        RequisitionItem.objects.create(requisition=self.request, catalogue_item=item, quantity=1, estimated_unit_cost='10.00')
        client = APIClient()
        client.force_authenticate(self.user)
        result = client.post(f'/api/requisitions/{self.request.pk}/submit/', format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['workflow_route'], route.pk)
        self.assertEqual(result.data['current_level'], finance.pk)

    def test_calendar_threshold_classifies_and_checks_dates(self):
        SystemSetting.objects.create(key='emergency_deadline_days', label='Emergency days', value='5', value_type='integer')
        today = date(2026, 11, 23)
        with patch('configuration.services.organisation_today', return_value=today):
            self.request.required_date = today + timedelta(days=5)
            apply_emergency_deadline_policy(self.request)
            self.assertTrue(self.request.is_emergency)
            self.request.is_emergency = False
            self.request.required_date = today + timedelta(days=6)
            apply_emergency_deadline_policy(self.request)
            self.assertFalse(self.request.is_emergency)
            self.request.is_emergency = True
            with self.assertRaises(ValidationError):
                apply_emergency_deadline_policy(self.request)
            self.request.required_date = None
            with self.assertRaises(ValidationError):
                apply_emergency_deadline_policy(self.request)

    def test_route_in_use_keeps_stages_but_selection_priority_can_change(self):
        level = ApprovalLevel.objects.create(name='Finance review', order=2, role='Finance')
        stage = WorkflowRouteStage.objects.create(route=self.default, name='Finance', order=1, approval_level=level)
        self.request.status = Requisition.Status.SUBMITTED
        self.request.workflow_route = self.default
        self.request.current_level = level
        self.request.save()
        admin = get_user_model().objects.create_user(username='routing-admin', is_staff=True)
        client = APIClient()
        client.force_authenticate(admin)
        change = client.patch(f'/api/workflow-route-stages/{stage.pk}/', {'name': 'Changed'}, format='json')
        self.assertEqual(change.status_code, 400)
        self.assertEqual(client.delete(f'/api/workflow-route-stages/{stage.pk}/').status_code, 400)
        priority = client.patch(f'/api/workflow-routes/{self.default.pk}/', {'selection_priority': 90}, format='json')
        self.assertEqual(priority.status_code, 200, priority.data)
        stage.refresh_from_db()
        self.assertEqual(stage.name, 'Finance')
