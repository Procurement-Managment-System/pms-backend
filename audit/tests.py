"""Tests for audit-log access, filtering, and read-only behavior."""
from core.testing import requires_auth


from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from .models import AuditLog

User = get_user_model()


def _make_user(username, staff=False, procurement_group=False):
    user = User.objects.create_user(username=username, password="pass12345", is_staff=staff)
    if procurement_group:
        from django.contrib.auth.models import Group

        group, _ = Group.objects.get_or_create(name="Procurement Officer")
        user.groups.add(group)
    return user


class AuditLogAPITests(APITestCase):
    def setUp(self):
        self.admin = _make_user("audit-admin", staff=True)
        self.user = _make_user("audit-user")
        self.procurement_officer = _make_user("procurement-officer", procurement_group=True)
        AuditLog.objects.create(actor=self.admin, module="configuration", action="create", details="created setting")
        AuditLog.objects.create(actor=self.admin, module="departments", action="update", details="changed department")
        AuditLog.objects.create(actor=self.admin, module="requisitions", action="approve", details="approved requisition")
        AuditLog.objects.create(actor=self.admin, module="suppliers", action="create", details="created supplier")

    @requires_auth
    def test_procurement_access_required_for_audit_logs(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @requires_auth
    def test_procurement_officer_can_list_procurement_audit_logs(self):
        self.client.force_authenticate(self.procurement_officer)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in response.data["results"]}
        self.assertTrue(modules)
        self.assertTrue(modules <= {"requisitions", "suppliers", "deliveries", "reports"})

    @requires_auth
    def test_procurement_officer_does_not_see_non_procurement_modules(self):
        self.client.force_authenticate(self.procurement_officer)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in response.data["results"]}
        self.assertNotIn("configuration", modules)
        self.assertNotIn("departments", modules)

    @requires_auth
    def test_admin_sees_all_audit_modules(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in response.data["results"]}
        self.assertIn("configuration", modules)
        self.assertIn("departments", modules)
        self.assertIn("requisitions", modules)

    def test_admin_can_filter_audit_logs_by_module(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/audit-logs/?module=configuration")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["module"], "configuration")

    def test_audit_logs_are_read_only(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post("/api/audit-logs/", {"module": "fake"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)