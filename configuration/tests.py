"""Tests for configuration API permissions, validation, and seeded workflows."""
from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.core.management import call_command
from rest_framework import status
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from .models import ProcurementRule, SystemSetting, WorkflowRoute

User = get_user_model()


class ProcurementConfigurationAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="config-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="config-clerk", password="pass12345")

    @requires_auth
    def test_read_requires_authentication(self):
        response = self.client.get("/api/system-settings/")
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_authenticated_non_admin_can_read(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/system-settings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @requires_auth
    def test_non_admin_cannot_write(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            "/api/procurement-rules/",
            {"name": "X", "code": "X", "procurement_method": "direct"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_creates_setting_and_records_audit_and_notification(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {
                "key": "procurement.test_flag",
                "label": "Test Flag",
                "value": "true",
                "value_type": "boolean",
                "group": "procurement",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        from audit.models import AuditLog
        from notifications.models import Notification

        self.assertTrue(AuditLog.objects.filter(module="configuration", action="create").exists())
        self.assertTrue(Notification.objects.filter(
            event="procurement_config_changed", recipient=self.admin
        ).exists())

    def test_update_creates_change_diff(self):
        self.client.force_authenticate(self.admin)
        setting = SystemSetting.objects.create(
            key="procurement.foo", label="Foo", value="1", value_type="integer"
        )
        response = self.client.patch(
            f"/api/system-settings/{setting.id}/", {"value": "2"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        from audit.models import AuditLog

        log = AuditLog.objects.filter(
            module="configuration", action="update", object_id=str(setting.id)
        ).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.changes["value"]["from"], "1")
        self.assertEqual(log.changes["value"]["to"], "2")

    def test_invalid_boolean_value_is_rejected(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {"key": "procurement.bad", "label": "Bad", "value": "maybe", "value_type": "boolean"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("value", response.data)

    def test_procurement_rule_rejects_invalid_amount_band(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/procurement-rules/",
            {
                "name": "Bad Band", "code": "BADBAND",
                "procurement_method": "direct", "min_amount": "100", "max_amount": "10",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("max_amount", response.data)

    @requires_auth
    def test_overview_requires_admin(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(
            self.client.get("/api/configuration/overview/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/configuration/overview/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("counts", response.data)
        self.assertIn("settings", response.data)

    def test_seed_command_is_idempotent(self):
        call_command("seed_procurement_config", verbosity=0)
        call_command("seed_procurement_config", verbosity=0)
        self.assertEqual(ApprovalLevel.objects.count(), 5)
        self.assertEqual(ProcurementRule.objects.count(), 4)
        self.assertEqual(SystemSetting.objects.count(), 11)
        self.assertEqual(WorkflowRoute.objects.count(), 3)

    def test_workflow_route_contains_ordered_stages(self):
        call_command("seed_procurement_config", verbosity=0)
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/workflow-routes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        goods = next(route for route in response.data["results"] if route["code"] == "GOODS")
        self.assertEqual(len(goods["stages"]), 3)
        self.assertEqual(goods["stages"][0]["order"], 1)