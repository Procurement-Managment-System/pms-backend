from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from rest_framework import status
from rest_framework.test import APITestCase

from departments.models import Department
from departments.models import Campus, CostCenter
from audit.models import AuditLog
from notifications.models import Notification

User = get_user_model()
URL = "/api/admin/dashboard/summary/"
FRONTEND_URL = "/api/admin/dashboard/"
SECTIONS = (
    "stats",
    "system_activity",
    "user_activity",
    "system_configuration",
    "recent_admin_activity",
    "assign_role_url",
)


class AdminDashboardTests(APITestCase):
    def test_dashboard_requires_admin(self):
        user = User.objects.create_user(username="dashboard-user", password="pass12345")
        self.client.force_authenticate(user)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_is_rejected(self):
        self.assertIn(self.client.get(URL).status_code, (401, 403))

    def test_non_admin_is_forbidden(self):
        user = User.objects.create_user(username="staff", password="pass12345")
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(URL).status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_receives_dashboard_sections_and_user_totals(self):
        User.objects.create_user(username="active-account", password="pass12345")
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for section in SECTIONS:
            self.assertIn(section, response.data)
        self.assertEqual(response.data["stats"]["total_users"], 2)
        self.assertEqual(response.data["stats"]["active_users"], 2)
        self.assertEqual(len(response.data["user_activity"]["items"]), 2)

    def test_unbuilt_sections_are_flagged_not_broken(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        with patch("dashboard.services._get_model", return_value=None):
            response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        self.assertFalse(data["system_activity"]["available"])
        self.assertEqual(data["system_activity"]["total"], 0)
        self.assertEqual(data["system_activity"]["series"], [])
        self.assertFalse(data["recent_admin_activity"]["available"])
        self.assertEqual(data["recent_admin_activity"]["items"], [])
        self.assertIsNone(data["stats"]["configured_roles"])
        self.assertIsNone(data["system_configuration"]["approval_matrix_enabled"])
        self.assertIsNone(data["system_configuration"]["campuses"])

    def test_frontend_dashboard_contract_and_days_parameter(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)

        response = self.client.get(FRONTEND_URL, {"days": 7})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            set(response.data),
            {
                "stats", "users", "roles", "activity", "configuration",
                "notifications", "workspaces", "currentWorkspaceId", "profile",
            },
        )
        self.assertEqual(len(response.data["activity"]["points"]), 7)
        self.assertEqual(response.data["stats"]["totalUsers"], 1)
        self.assertEqual(response.data["profile"]["name"], "dashboard-admin")

    def test_frontend_dashboard_rejects_invalid_days(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)

        response = self.client.get(FRONTEND_URL, {"days": "many"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_frontend_dashboard_returns_roles_notifications_and_campuses(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        role = Group.objects.create(name="Procurement Officer")
        Department.objects.create(name="Finance", code="FIN", campus="Main Campus")
        Notification.objects.create(
            recipient=admin, title="Welcome", message="Your account is ready."
        )
        self.client.force_authenticate(admin)

        response = self.client.get(FRONTEND_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["roles"], [{"id": str(role.id), "name": role.name}])
        self.assertEqual(response.data["workspaces"], [{"id": "Main Campus", "name": "Main Campus"}])
        self.assertIn("Welcome: Your account is ready.", [row["message"] for row in response.data["notifications"]])

    def test_frontend_dashboard_scopes_users_and_activity_to_selected_campus(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        main_owner = User.objects.create_user(username="main-owner", password="pass12345")
        department_head = User.objects.create_user(username="main-head", password="pass12345")
        cost_center_owner = User.objects.create_user(username="main-cost-owner", password="pass12345")
        other_owner = User.objects.create_user(username="other-owner", password="pass12345")
        Campus.objects.create(name="Main Campus", code="GH-CEN-0001", owner=main_owner)
        Campus.objects.create(name="Other Campus", code="GH-CEN-0002", owner=other_owner)
        department = Department.objects.create(
            name="Finance", code="FIN", campus="Main Campus", head=department_head
        )
        CostCenter.objects.create(
            name="Finance Operations", code="CC-001", department=department,
            campus="Main Campus", owner=cost_center_owner,
        )
        AuditLog.objects.create(actor=main_owner, action=AuditLog.Action.LOGIN, module="users")
        AuditLog.objects.create(actor=other_owner, action=AuditLog.Action.LOGIN, module="users")
        self.client.force_authenticate(admin)

        main_response = self.client.get(FRONTEND_URL, {"days": 7, "workspaceId": "Main Campus"})
        other_response = self.client.get(FRONTEND_URL, {"days": 7, "workspaceId": "Other Campus"})

        self.assertEqual(main_response.status_code, status.HTTP_200_OK, main_response.data)
        self.assertEqual(main_response.data["stats"]["totalUsers"], 3)
        self.assertEqual(main_response.data["stats"]["activeUsers"], 3)
        self.assertEqual(main_response.data["activity"]["total"], 1, main_response.data["activity"])
        self.assertEqual(
            {item["name"] for item in main_response.data["users"]},
            {"main-owner", "main-head", "main-cost-owner"},
        )
        self.assertEqual(other_response.data["stats"]["totalUsers"], 1)
        self.assertEqual(other_response.data["activity"]["total"], 1)

    def test_admin_can_assign_existing_group_as_user_role(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        target = User.objects.create_user(username="target", password="pass12345")
        role = Group.objects.create(name="Finance Officer")
        self.client.force_authenticate(admin)

        response = self.client.patch(
            f"/admin/users/{target.id}/role",
            {"roleId": str(role.id), "workspaceId": "Main Campus"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, {"success": True})
        self.assertEqual(list(target.groups.all()), [role])

    def test_non_admin_cannot_assign_role(self):
        admin = User.objects.create_user(username="ordinary-user", password="pass12345")
        target = User.objects.create_user(username="target", password="pass12345")
        role = Group.objects.create(name="Finance Officer")
        self.client.force_authenticate(admin)

        response = self.client.patch(
            f"/admin/users/{target.id}/role",
            {"roleId": str(role.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
