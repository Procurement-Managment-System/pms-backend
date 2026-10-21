"""Tests for audit-log access, filtering, and read-only behavior."""
from core.testing import requires_auth


from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from .models import AuditLog

User = get_user_model()


class AuditLogAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="audit-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="audit-user", password="pass12345")
        AuditLog.objects.create(actor=self.admin, module="configuration", action="create", details="created setting")
        AuditLog.objects.create(actor=self.admin, module="departments", action="update", details="changed department")

    @requires_auth
    def test_audit_log_list_requires_system_admin(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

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