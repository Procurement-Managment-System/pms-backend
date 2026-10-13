"""Tests for the administrator dashboard summary endpoint."""

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

User = get_user_model()


class AdminDashboardTests(APITestCase):
    def test_dashboard_requires_admin(self):
        user = User.objects.create_user(username="dashboard-user", password="pass12345")
        self.client.force_authenticate(user)
        response = self.client.get("/admin/dashboard/summary/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_receives_dashboard_sections(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        response = self.client.get("/admin/dashboard/summary/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("stats", response.data)
        self.assertIn("system_activity", response.data)
        self.assertIn("system_configuration", response.data)

    def test_dashboard_user_totals_include_created_users(self):
        User.objects.create_user(username="active-account", password="pass12345")
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        response = self.client.get("/admin/dashboard/summary/")
        self.assertEqual(response.data["stats"]["total_users"], 2)
