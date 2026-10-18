# requires_auth skips a test while DEFAULT_AUTHENTICATION_CLASSES is empty
# (auth is switched off for now). Only access-control tests use it; the
# functional tests use force_authenticate and run regardless.
from core.testing import requires_auth

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from departments.models import Campus, CostCenter, Department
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
PROCUREMENT_SECTIONS = (
    "request_stats",
    "expense_analytics",
    "expense_by_department",
    "monthly_order_overview",
    "top_requesters",
    "most_requested_items",
    "expense_by_category",
    "average_time",
)


class AdminDashboardTests(APITestCase):
    def make_admin(self, username="dashboard-admin"):
        admin = User.objects.create_user(
            username=username, password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        return admin

    @requires_auth
    def test_dashboard_requires_admin(self):
        user = User.objects.create_user(username="dashboard-user", password="pass12345")
        self.client.force_authenticate(user)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @requires_auth
    def test_anonymous_is_rejected(self):
        self.assertIn(self.client.get(URL).status_code, (401, 403))

    @requires_auth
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

    @requires_auth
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

    # ---- Procurement sections (the dashboard design) ----

    def test_admin_receives_procurement_sections(self):
        self.make_admin()
        response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for section in PROCUREMENT_SECTIONS:
            self.assertIn(section, response.data)
            self.assertIn("available", response.data[section])

    def test_frontend_dashboard_skips_procurement_sections(self):
        self.make_admin()
        response = self.client.get(FRONTEND_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for section in PROCUREMENT_SECTIONS:
            self.assertNotIn(section, response.data)

    def test_procurement_sections_are_empty_not_broken_with_no_data(self):
        # If a model label or field name in services.py is wrong, this fails
        # with a FieldError, which tells you exactly which name to fix.
        self.make_admin()
        data = self.client.get(URL).data

        if data["request_stats"]["available"]:
            self.assertEqual(data["request_stats"]["total_expenses"], 0)
            self.assertEqual(data["request_stats"]["approved_requests"], 0)
            self.assertEqual(data["request_stats"]["pending_requests"], 0)
            self.assertEqual(data["request_stats"]["rejected_requests"], 0)
        if data["expense_analytics"]["available"]:
            self.assertEqual(len(data["expense_analytics"]["series"]), 12)
            self.assertTrue(
                all(point["amount"] == 0 for point in data["expense_analytics"]["series"])
            )
        if data["monthly_order_overview"]["available"]:
            self.assertEqual(len(data["monthly_order_overview"]["series"]), 12)
        for section in (
            "expense_by_department",
            "top_requesters",
            "most_requested_items",
            "expense_by_category",
        ):
            if data[section]["available"]:
                self.assertEqual(data[section]["items"], [])

    def test_filters_are_accepted(self):
        self.make_admin()
        response = self.client.get(
            URL,
            {
                "date_from": "2026-01-01",
                "date_to": "2026-12-31",
                "year": 2026,
                "project": 1,
                "department": 1,
                "status": "approved",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for section in PROCUREMENT_SECTIONS:
            self.assertIn(section, response.data)

    def test_year_filter_sets_the_chart_year(self):
        self.make_admin()
        response = self.client.get(URL, {"year": 2025})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["expense_analytics"]["year"], 2025)

    def test_date_range_must_be_in_order(self):
        # The design's filter bar shows From 01-08-2024 / To 29-12-2014.
        self.make_admin()
        response = self.client.get(
            URL, {"date_from": "2024-08-01", "date_to": "2014-12-29"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_bad_filter_values_are_rejected(self):
        self.make_admin()
        for params in (
            {"date_from": "not-a-date"},
            {"year": "abc"},
            {"year": 1900},
            {"project": "x"},
            {"department": "x"},
        ):
            response = self.client.get(URL, params)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, params
            )

    @requires_auth
    def test_non_admin_cannot_use_filters(self):
        user = User.objects.create_user(username="plain", password="pass12345")
        self.client.force_authenticate(user)
        response = self.client.get(URL, {"year": 2026})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unbuilt_procurement_sections_are_flagged_not_broken(self):
        self.make_admin()
        with patch("dashboard.services._get_model", return_value=None):
            response = self.client.get(URL, {"year": 2026})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        for section in PROCUREMENT_SECTIONS:
            self.assertFalse(data[section]["available"], section)
        self.assertEqual(data["expense_analytics"]["series"], [])
        self.assertEqual(data["monthly_order_overview"]["series"], [])
        self.assertEqual(data["monthly_order_overview"]["items_category"], 0)
        for section in (
            "expense_by_department",
            "top_requesters",
            "most_requested_items",
            "expense_by_category",
            "average_time",
        ):
            self.assertEqual(data[section]["items"], [])