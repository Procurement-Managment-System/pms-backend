from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

User = get_user_model()
URL = "/api/admin/dashboard/summary/"

SECTIONS = (
    "stats",
    "system_activity",
    "user_activity",
    "system_configuration",
    "recent_admin_activity",
    "assign_role_url",
)


class AdminDashboardTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="staff", password="pass12345")

    def test_anonymous_is_rejected(self):
        self.assertIn(self.client.get(URL).status_code, (401, 403))

    def test_non_admin_is_forbidden(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_admin_sees_all_sections(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        for section in SECTIONS:
            self.assertIn(section, response.data)
        self.assertEqual(response.data["stats"]["total_users"], 2)
        self.assertEqual(response.data["stats"]["active_users"], 2)
        self.assertEqual(len(response.data["user_activity"]["items"]), 2)

    def test_unbuilt_sections_are_flagged_not_broken(self):
        # Simulate apps that haven't been built yet: every model lookup misses.
        self.client.force_authenticate(self.admin)
        with patch("dashboard.services._get_model", return_value=None):
            response = self.client.get(URL)

        self.assertEqual(response.status_code, 200)
        data = response.data
        self.assertFalse(data["system_activity"]["available"])
        self.assertEqual(data["system_activity"]["total"], 0)
        self.assertEqual(data["system_activity"]["series"], [])
        self.assertFalse(data["recent_admin_activity"]["available"])
        self.assertEqual(data["recent_admin_activity"]["items"], [])
        self.assertIsNone(data["stats"]["configured_roles"])
        self.assertIsNone(data["system_configuration"]["approval_matrix_enabled"])
        self.assertIsNone(data["system_configuration"]["campuses"])