from django.contrib.auth import get_user_model
from django.core.management import call_command
from rest_framework import status
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from configuration.models import ProcurementRule, SystemSetting, WorkflowRoute
from notifications.models import Notification

User = get_user_model()


class ProcurementConfigurationAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="clerk", password="pass12345")

    def test_read_requires_authentication(self):
        response = self.client.get("/api/system-settings/")
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_authenticated_non_admin_can_read(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/system-settings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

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
        payload = {
            "key": "procurement.test_flag",
            "label": "Test Flag",
            "value": "true",
            "value_type": "boolean",
            "group": "procurement",
        }
        response = self.client.post("/api/system-settings/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        from audit.models import AuditLog

        self.assertTrue(
            AuditLog.objects.filter(module="configuration", action="create").exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                event="procurement_config_changed", recipient=self.admin
            ).exists()
        )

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

    def test_invalid_boolean_value_rejected(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {
                "key": "procurement.bad",
                "label": "Bad",
                "value": "maybe",
                "value_type": "boolean",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("value", response.data)

    def test_procurement_rule_amount_validation(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/procurement-rules/",
            {
                "name": "Bad Band",
                "code": "BADBAND",
                "procurement_method": "direct",
                "min_amount": "100",
                "max_amount": "10",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("max_amount", response.data)

    def test_overview_requires_admin(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/configuration/overview/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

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

    def test_workflow_route_includes_stages(self):
        call_command("seed_procurement_config", verbosity=0)
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/workflow-routes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data["results"]
        goods = next(r for r in results if r["code"] == "GOODS")
        self.assertEqual(len(goods["stages"]), 3)
        self.assertEqual(goods["stages"][0]["order"], 1)

    def test_delegation_self_rejected(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/delegations/",
            {
                "delegator": self.admin.id,
                "delegate": self.admin.id,
                "start_date": "2026-01-01",
                "end_date": "2026-01-10",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("delegate", response.data)

    def test_notification_mark_read(self):
        notification = Notification.objects.create(
            recipient=self.user,
            event="general",
            title="Hello",
            message="World",
        )
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/notifications/{notification.id}/read/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        notification.refresh_from_db()
        self.assertTrue(notification.is_read)
        self.assertIsNotNone(notification.read_at)

    def test_user_only_sees_own_notifications(self):
        other = User.objects.create_user(username="other", password="pass12345")
        Notification.objects.create(recipient=other, title="Ours", message="secret")
        Notification.objects.create(recipient=self.user, title="Mine", message="hi")

        self.client.force_authenticate(self.user)
        response = self.client.get("/api/notifications/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        titles = [item["title"] for item in response.data["results"]]
        self.assertEqual(titles, ["Mine"])
