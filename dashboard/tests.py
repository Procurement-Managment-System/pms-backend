from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.test import SimpleTestCase, override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from configuration.models import WorkflowRoute, WorkflowRouteStage
from audit.models import AuditLog
from audit.testing import create_audit_log_at
from core.permissions import IsAdminOrReadOnly, IsSystemAdmin as ConfigurationAccess
from core.testing import requires_auth
from departments.models import Campus, CostCenter, Department
from notifications.models import Notification, NotificationEvent
from requisitions.models import Requisition
from requisitions.services import approve_requisition, submit_requisition

from .permissions import CanViewWorkspace, IsSystemAdmin

User = get_user_model()
URL = "/api/admin/dashboard/summary/"
FRONTEND_URL = "/api/admin/dashboard/"
DEPARTMENT_URL = "/api/department/dashboard/"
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
        self.assertIn({"id": str(role.id), "name": role.name}, response.data["roles"])
        self.assertEqual(response.data["workspaces"], [{"id": "Main Campus", "name": "Main Campus"}])
        self.assertIn("Welcome: Your account is ready.", [row["message"] for row in response.data["notifications"]])

    def test_frontend_directory_is_system_wide_while_activity_is_campus_scoped(self):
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
        self.assertEqual(main_response.data["stats"]["totalUsers"], 5)
        self.assertEqual(main_response.data["stats"]["activeUsers"], 5)
        self.assertEqual(main_response.data["activity"]["total"], 1, main_response.data["activity"])
        self.assertEqual(
            {item["name"] for item in main_response.data["users"]},
            {"dashboard-admin", "main-owner", "main-head", "main-cost-owner", "other-owner"},
        )
        self.assertEqual(other_response.data["stats"]["totalUsers"], 5)
        self.assertEqual(main_response.data["users"], other_response.data["users"])
        self.assertEqual(other_response.data["activity"]["total"], 1)

    def test_directory_preview_tracks_unassigned_users_and_account_changes(self):
        self.make_admin()
        Campus.objects.create(name="Kibuli", code="KIB")
        role = Group.objects.create(name="General User")
        for index in range(6):
            member = User.objects.create_user(username=f"member-{index}", is_active=index != 5)
            member.groups.add(role)
        response = self.client.get(FRONTEND_URL)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["stats"]["totalUsers"], 7)
        self.assertEqual(len(response.data["users"]), 5)
        newest = response.data["users"][0]
        self.assertEqual(newest["name"], "member-5")
        self.assertEqual(newest["role"], "General User")
        self.assertEqual(newest["status"], "Pending")
        User.objects.filter(username="member-5").update(is_active=True, first_name="Anitah")
        response = self.client.get(FRONTEND_URL)
        self.assertEqual(response.data["users"][0]["name"], "Anitah")
        self.assertEqual(response.data["users"][0]["status"], "Active")
        self.assertEqual(response.data["stats"]["activeUsers"], 7)

    def test_recent_admin_activity_shows_changes_with_names_across_campuses(self):
        admin = self.make_admin()
        admin.first_name, admin.last_name = "Angella", "Administrator"
        admin.save(update_fields=["first_name", "last_name"])
        member = User.objects.create_user(username="ordinary-member")
        Campus.objects.create(name="Kibuli", code="KIB")
        change = AuditLog.objects.create(
            actor=admin, action="update", module="configuration", details="Updated approval rule.",
        )
        AuditLog.objects.create(actor=member, action="create", module="requisitions")
        for action in ("view", "login", "logout"):
            AuditLog.objects.create(actor=admin, action=action, module="dashboard")
        response = self.client.get(FRONTEND_URL, {"workspaceId": "Kibuli"})
        self.assertEqual(response.status_code, 200, response.data)
        records = response.data["activity"]["records"]
        self.assertEqual([row["id"] for row in records], [str(change.pk)])
        self.assertEqual(records[0]["performedBy"], "Angella Administrator")
        self.assertEqual(records[0]["details"], "Updated approval rule.")
        self.assertEqual(AuditLog.objects.count(), 5)

    def test_recent_admin_activity_is_limited_and_newest_first(self):
        admin = self.make_admin()
        changes = [AuditLog.objects.create(actor=admin, action="configure", module="configuration")
                   for _ in range(12)]
        response = self.client.get(FRONTEND_URL)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["id"] for row in response.data["activity"]["records"]],
                         [str(row.pk) for row in reversed(changes[-10:])])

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

@override_settings(PMS_OPEN_ACCESS=True)
class DepartmentDashboardTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.head = users.create_user(username="head", password="test-pass")
        self.other = users.create_user(username="other-head")
        self.requester = users.create_user(
            username="requester", first_name="Patricia", last_name="Nsubuga"
        )
        self.admin = users.create_user(username="admin", is_staff=True)
        self.department = Department.objects.create(
            name="IT", code="IT", campus="Kibuli", head=self.head
        )
        self.other_department = Department.objects.create(name="HR", code="HR", head=self.other)
        self.first = ApprovalLevel.objects.create(name="Reviewer", order=1, role="Reviewer")
        self.finance = ApprovalLevel.objects.create(name="Finance", order=2, role="Finance")
        self.client.force_authenticate(self.head)

    def make_request(self, **kwargs):
        data = dict(title="Computers", requester=self.requester, department=self.department)
        data.update(kwargs)
        return Requisition.objects.create(**data)

    def test_anonymous_and_non_head_denied_even_in_open_mode(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(DEPARTMENT_URL).status_code, 403)
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get(DEPARTMENT_URL).status_code, 403)

    def test_head_cannot_select_another_department(self):
        self.assertEqual(self.client.get(DEPARTMENT_URL, {"department": self.other_department.pk}).status_code, 403)

    def test_head_role_needs_a_department_assignment(self):
        self.requester.groups.add(Group.objects.get_or_create(name="Department Head")[0])
        self.client.force_authenticate(self.requester)
        response = self.client.get(DEPARTMENT_URL)
        self.assertEqual(response.status_code, 403)
        self.assertIn("No department is assigned", str(response.data["detail"]))
        self.department.head = self.requester
        self.department.save(update_fields=["head"])
        response = self.client.get(DEPARTMENT_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["department"]["id"], self.department.pk)

    def test_admin_can_select_any_department_and_must_select_one(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(DEPARTMENT_URL).status_code, 400)
        response = self.client.get(DEPARTMENT_URL, {"department": self.other_department.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["department"]["id"], self.other_department.pk)
        self.assertEqual(self.client.get(DEPARTMENT_URL, {"department": 99999}).status_code, 404)

    def test_response_pending_rules_and_scope(self):
        route = WorkflowRoute.objects.create(name="Standard", code="STD")
        WorkflowRouteStage.objects.create(
            route=route, name="Department Head Review", order=1,
            approval_level=self.first,
        )
        pending = self.make_request(
            status="SUBMITTED", current_level=self.first, workflow_route=route,
            request_type=Requisition.RequestType.GOODS,
        )
        self.make_request(status="SUBMITTED", current_level=self.finance)
        self.make_request(status="SUBMITTED", current_level=self.first, requester=self.head)
        self.make_request(status="RETURNED_FOR_REVISION")
        self.make_request()
        self.make_request(department=self.other_department)
        response = self.client.get(DEPARTMENT_URL, {"limit": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total_requests"], 5)
        self.assertEqual(response.data["requests_by_status"]["SUBMITTED"], 3)
        self.assertEqual(response.data["pending_approvals_count"], 1)
        self.assertEqual(response.data["pending_approvals"][0]["id"], pending.pk)
        self.assertEqual(len(response.data["requests"]), 1)
        self.assertEqual(response.data["department"]["campus"], "Kibuli")
        pending_row = response.data["pending_approvals"][0]
        self.assertEqual(pending_row["requester_name"], "Patricia Nsubuga")
        self.assertEqual(pending_row["requester_username"], "requester")
        self.assertEqual(pending_row["status_label"], "Submitted")
        self.assertEqual(pending_row["request_type_label"], "Goods")
        self.assertEqual(pending_row["current_stage"], "Department Head Review")
        self.assertFalse(response.data["budget"]["available"])
        self.assertIsNone(response.data["budget"]["spent"])
        self.assertEqual(response.data["budget"]["department_id"], self.department.pk)
        self.assertEqual(response.data["budget"]["managed_by"], "budget_holder")
        self.assertEqual(response.data["budget"]["status"], "awaiting_budget_holder")

    def test_dashboard_does_not_accept_budget_writes(self):
        for method in (self.client.post, self.client.put, self.client.patch, self.client.delete):
            response = method(DEPARTMENT_URL, {"allocated": "50000.00"}, format="json")
            self.assertEqual(response.status_code, 405)

    def test_admin_budget_summary_uses_selected_department(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(DEPARTMENT_URL, {"department": self.other_department.pk})
        self.assertEqual(response.data["budget"]["department_id"], self.other_department.pk)

    def test_missing_or_inactive_level_and_inactive_head_have_no_pending(self):
        self.make_request(status="SUBMITTED", current_level=self.first)
        self.head.is_active = False
        self.head.save()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(DEPARTMENT_URL, {"department": self.department.pk}).data["pending_approvals_count"], 0)
        self.head.is_active = True
        self.head.save()
        self.client.force_authenticate(self.head)
        self.first.is_active = False
        self.first.save()
        self.assertEqual(self.client.get(DEPARTMENT_URL).data["pending_approvals_count"], 0)
        ApprovalLevel.objects.all().delete()
        self.assertEqual(self.client.get(DEPARTMENT_URL).data["pending_approvals_count"], 0)

    def test_recent_activity_uses_target_scope_and_view_is_audited(self):
        own = self.make_request()
        foreign = self.make_request(department=self.other_department)
        included = AuditLog.objects.create(actor=self.admin, module="requisitions", action="create",
            object_type="requisitions.Requisition", object_id=str(own.pk))
        excluded = AuditLog.objects.create(actor=self.head, module="requisitions", action="create",
            object_type="requisitions.Requisition", object_id=str(foreign.pk))
        response = self.client.get(DEPARTMENT_URL)
        ids = {row["id"] for row in response.data["recent_activity"]}
        self.assertIn(included.pk, ids)
        self.assertNotIn(excluded.pk, ids)
        self.assertTrue(AuditLog.objects.filter(actor=self.head, module="dashboard", action="view",
            object_type="departments.Department", object_id=str(self.department.pk)).exists())

    def test_submission_notifies_head_and_advancement_notifies_finance(self):
        finance_user = get_user_model().objects.create_user(username="finance")
        finance_user.groups.add(Group.objects.create(name="Finance"))
        requisition = self.make_request()
        submit_requisition(requisition)
        self.assertEqual(Notification.objects.filter(recipient=self.head, event=NotificationEvent.APPROVAL_REQUEST).count(), 1)
        self.assertEqual(self.client.get(DEPARTMENT_URL).data["pending_approvals_count"], 1)
        approve_requisition(requisition)
        self.assertEqual(self.client.get(DEPARTMENT_URL).data["pending_approvals_count"], 0)
        self.assertEqual(Notification.objects.filter(recipient=self.head, event=NotificationEvent.APPROVAL_REQUEST).count(), 1)
        self.assertTrue(Notification.objects.filter(recipient=finance_user, event=NotificationEvent.APPROVAL_REQUEST).exists())

    def test_session_authentication_works_with_global_auth_disabled(self):
        self.client.force_authenticate(None)
        self.client.force_login(self.head)
        self.assertEqual(self.client.get(DEPARTMENT_URL).status_code, 200)

    def test_invalid_query_and_denied_access_do_not_record_successful_views(self):
        for params in ({"limit": 0}, {"limit": 101}, {"department": "abc"}):
            self.assertEqual(self.client.get(DEPARTMENT_URL, params).status_code, 400)
        self.client.get(DEPARTMENT_URL, {"department": self.other_department.pk})
        self.assertFalse(AuditLog.objects.filter(module="dashboard").exists())


@override_settings(PMS_OPEN_ACCESS=True)
class FinanceBudgetDashboardTests(APITestCase):
    url = "/api/finance/budget-dashboard/"

    def setUp(self):
        from datetime import date
        from configuration.models import BudgetAllocation, FinancialYear

        self.finance = User.objects.create_user(username="budget-finance", password="test-pass")
        self.finance.groups.add(Group.objects.create(name="Finance"))
        self.client.force_authenticate(self.finance)
        self.year = FinancialYear.objects.create(name="FY 2025/26", start_date=date(2025, 7, 1), end_date=date(2026, 6, 30))
        self.other_year = FinancialYear.objects.create(name="FY 2024/25", start_date=date(2024, 7, 1), end_date=date(2025, 6, 30))
        self.campus = Campus.objects.create(name="Main", code="MAIN")
        self.other_campus = Campus.objects.create(name="West", code="WEST")
        self.department = Department.objects.create(name="Science", code="SCI", campus="Main")
        self.other_department = Department.objects.create(name="Arts", code="ART", campus="West")
        self.center = CostCenter.objects.create(name="Science equipment", code="SCI-CC", department=self.department)
        second = CostCenter.objects.create(name="Science materials", code="SCI-M", department=self.department)
        other = CostCenter.objects.create(name="Arts materials", code="ART-CC", department=self.other_department)
        BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount="1000.00")
        BudgetAllocation.objects.create(cost_center=second, financial_year=self.year, amount="500.00")
        BudgetAllocation.objects.create(cost_center=other, financial_year=self.year, amount="700.00")
        BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.other_year, amount="300.00")

    def request_line(self, request_status, cost="10.00", quantity=2, department=None, submitted="2025-07-01"):
        from datetime import datetime
        from django.utils import timezone
        from catalogue.models import CatalogueItem
        from requisitions.models import RequisitionItem

        requisition = Requisition.objects.create(
            requester=self.finance, department=department or self.department,
            title="Budget request", status=request_status,
            submitted_at=timezone.make_aware(datetime.fromisoformat(submitted)) if submitted else None,
        )
        item = CatalogueItem.objects.create(name="Budget item", type="goods")
        RequisitionItem.objects.create(requisition=requisition, catalogue_item=item, quantity=quantity, estimated_unit_cost=cost)
        return requisition

    def get_data(self, **filters):
        response = self.client.get(self.url, filters)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_multi_school_department_filters_to_the_selected_school(self):
        from configuration.models import BudgetAllocation
        self.department.campuses.add(self.campus, self.other_campus)
        self.center.campus = self.campus.name
        self.center.save(update_fields=['campus'])
        other = CostCenter.objects.create(name='West science', code='WEST-SCI',
            campus=self.other_campus.name, department=self.department)
        BudgetAllocation.objects.create(cost_center=other, financial_year=self.year, amount='250.00')
        data = self.get_data(financial_year=self.year.pk, campus=self.other_campus.pk, department=self.department.pk)
        self.assertEqual(data['summary']['allocated'], '250.00')
        option = next(row for row in data['departments'] if row['id'] == self.department.pk)
        self.assertEqual(set(option['campus_ids']), {self.campus.pk, self.other_campus.pk})
        self.assertIn('excluded from this school filter', data['calculation_basis'])

    def test_totals_share_department_budget_rules_without_double_counting(self):
        from decimal import Decimal
        from requisitions.budget import department_budget

        for request_status in ("SUBMITTED", "APPROVED", "RECEIVED", "DELIVERED", "DISPUTED", "VERIFIED", "DRAFT", "REJECTED", "RETURNED_FOR_REVISION"):
            self.request_line(request_status)
        data = self.get_data(financial_year=self.year.pk, department=self.department.pk)
        self.assertEqual(data["summary"], {"allocated": "1500.00", "committed": "100.00", "spent": "0.00", "remaining": "1400.00"})
        existing = department_budget(self.department, self.year)
        for name in ("allocated", "committed", "spent"):
            self.assertEqual(Decimal(data["summary"][name]), existing[name])
        self.assertEqual(Decimal(data["summary"]["remaining"]), existing["available"])
        self.assertIn("payments", data["calculation_basis"])

    def test_filters_scope_allocations_requests_and_months_together(self):
        self.request_line("APPROVED", cost="12.55", quantity=3)
        self.request_line("VERIFIED", cost="15.00", department=self.other_department)
        self.request_line("VERIFIED", cost="5.00", submitted="2025-06-30")
        data = self.get_data(financial_year=self.year.pk, campus=self.campus.pk)
        self.assertEqual(data["summary"]["committed"], "37.65")
        self.assertEqual(data["summary"]["spent"], "0.00")
        self.assertEqual([row["id"] for row in data["department_budgets"]], [self.department.pk])
        self.assertEqual(len(data["monthly_spend"]), 12)
        self.assertEqual(data["monthly_spend"][0], {"month": "Jul 2025", "committed": "37.65", "spent": "0.00"})
        self.assertEqual(data["monthly_spend"][-1]["month"], "Jun 2026")
        self.assertEqual(next(row for row in data["departments"] if row["id"] == self.department.pk)["campus_id"], self.campus.pk)

    def test_empty_filters_include_all_years_and_keep_months_distinct(self):
        self.request_line("VERIFIED", submitted="2024-07-01")
        self.request_line("VERIFIED", submitted="2025-07-01")
        data = self.get_data()
        self.assertEqual(data["summary"]["allocated"], "2500.00")
        self.assertEqual(data["summary"]["spent"], "0.00")
        self.assertEqual(data["summary"]["committed"], "40.00")
        self.assertEqual([row["month"] for row in data["monthly_spend"]], ["Jul 2024", "Jul 2025"])

    def test_financial_year_boundaries_and_missing_submission_date(self):
        for submitted in ("2025-06-30T20:59:59", "2025-06-30T21:00:00", "2026-06-30T20:59:59", "2026-06-30T21:00:00", None):
            self.request_line("VERIFIED", submitted=submitted)
        self.assertEqual(self.get_data(financial_year=self.year.pk)["summary"]["committed"], "40.00")
        self.assertEqual(self.get_data(financial_year=self.year.pk)["summary"]["spent"], "0.00")

    def test_null_costs_and_pending_requests_do_not_reduce_remaining(self):
        self.request_line("SUBMITTED", cost="1000.00")
        self.request_line("VERIFIED", cost=None)
        data = self.get_data(financial_year=self.year.pk)
        self.assertEqual(data["summary"]["remaining"], "2200.00")

    def test_overspending_is_reported_as_a_negative_balance(self):
        self.request_line("APPROVED", cost="900.00")
        data = self.get_data(financial_year=self.year.pk, department=self.department.pk)
        self.assertEqual(data["summary"]["remaining"], "-300.00")

    def test_department_without_allocation_still_reports_its_commitments(self):
        department = Department.objects.create(name="Unallocated", code="NONE")
        self.request_line("APPROVED", department=department)
        data = self.get_data(financial_year=self.year.pk, department=department.pk)
        self.assertEqual(data["summary"], {"allocated": "0.00", "committed": "20.00", "spent": "0.00", "remaining": "-20.00"})

    def test_invalid_and_unknown_filters_are_rejected(self):
        for key in ("financial_year", "campus", "department"):
            for value in ("bad", "0", "-1"):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.client.get(self.url, {key: value}).status_code, 400)
            self.assertEqual(self.client.get(self.url, {key: 999999}).status_code, 404)
            self.assertEqual(self.client.get(self.url, {key: ""}).status_code, 200)
        self.assertEqual(self.client.get(self.url, {"campus": self.campus.pk, "department": self.other_department.pk}).status_code, 400)

    def test_role_and_authentication_checks_apply_in_open_access_mode(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        user = User.objects.create_user(username="budget-requester")
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        user.is_staff = True
        user.save()
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.finance.is_active = False
        self.finance.save()
        self.client.force_authenticate(self.finance)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_browser_session_authentication_works(self):
        self.client.force_authenticate(None)
        self.assertTrue(self.client.login(username="budget-finance", password="test-pass"))
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_empty_database_returns_zero_totals(self):
        from configuration.models import BudgetAllocation, FinancialYear
        from requisitions.models import RequisitionItem

        RequisitionItem.objects.all().delete()
        BudgetAllocation.objects.all().delete()
        FinancialYear.objects.all().delete()
        data = self.get_data()
        self.assertEqual(data["summary"], {"allocated": "0.00", "committed": "0.00", "spent": "0.00", "remaining": "0.00"})
        self.assertEqual(data["monthly_spend"], [])
        self.assertEqual(data["financial_years"], [])


@override_settings(PMS_OPEN_ACCESS=False)
class DashboardActivityConnectionTests(APITestCase):
    url = '/api/frontend/dashboard/'

    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_user(username='activity-admin', is_staff=True)
        self.owner = users.create_user(username='activity-owner')
        self.other = users.create_user(username='activity-other')
        Campus.objects.create(name='Main', code='ACT-MAIN', owner=self.owner)
        Campus.objects.create(name='Other', code='ACT-OTHER', owner=self.other)
        self.client.force_authenticate(self.admin)

    def log(self, date, actor=None, module='users', status='success'):
        instant = datetime.fromisoformat(date).replace(tzinfo=ZoneInfo('Africa/Kampala'))
        create_audit_log_at(instant, actor=actor or self.owner, module=module, status=status)

    def fetch(self, **filters):
        return self.client.get(self.url, {'from': '2025-12-31', 'to': '2026-01-02', 'workspaceId': 'Main', **filters})

    def test_explicit_historical_range_returns_exact_dates_counts_and_workspace(self):
        self.log('2025-12-30T23:59:59')
        self.log('2025-12-31T00:00:00')
        self.log('2026-01-02T23:59:59')
        self.log('2026-01-03T00:00:00')
        self.log('2026-01-01T12:00:00', actor=self.other)
        response = self.fetch()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['activity']['total'], 2)
        self.assertEqual([(p['date'], p['value']) for p in response.data['activity']['points']], [
            ('2025-12-31', 1), ('2026-01-01', 0), ('2026-01-02', 1),
        ])

    def test_module_and_status_counts_use_all_records_not_recent_feed_limit(self):
        for _ in range(15):
            self.log('2026-01-01T01:00:00', module='configuration')
        self.log('2026-01-01T01:00:00', module='configuration', status='failed')
        self.log('2026-01-01T01:00:00', module='users')
        response = self.fetch(module='configuration', status='success')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['activity']['total'], 15)
        self.assertEqual(response.data['activity']['points'][1]['value'], 15)

    def test_single_day_without_activity_is_a_real_zero(self):
        response = self.fetch(**{'from': '2024-02-29', 'to': '2024-02-29'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['activity']['points'], [{'date': '2024-02-29', 'label': 'Feb 29', 'value': 0}])

    def test_invalid_or_incomplete_ranges_are_rejected(self):
        for query in [
            {'from': '2026-01-02'},
            {'from': 'invalid', 'to': '2026-01-02'},
            {'from': '2026-01-02', 'to': '2025-12-31'},
            {'from': '2024-01-01', 'to': '2026-01-01'},
        ]:
            self.assertEqual(self.client.get(self.url, query).status_code, 400)

    def test_non_admin_cannot_read_admin_activity(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.fetch().status_code, 403)


class WorkspaceAccessTests(SimpleTestCase):
    def setUp(self):
        self.request = SimpleNamespace(user=AnonymousUser(), method="GET")

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_open_access_setting_never_bypasses_permissions(self):
        self.assertFalse(CanViewWorkspace().has_permission(self.request, None))
        self.assertFalse(ConfigurationAccess().has_permission(self.request, None))
        self.assertFalse(IsAdminOrReadOnly().has_permission(self.request, None))
        self.request.method = "POST"
        self.assertFalse(IsAdminOrReadOnly().has_permission(self.request, None))
        self.assertFalse(IsSystemAdmin().has_permission(self.request, None))

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_switch_restores_anonymous_denial(self):
        for permission in (CanViewWorkspace, ConfigurationAccess, IsAdminOrReadOnly):
            self.assertFalse(permission().has_permission(self.request, None))
