"""Tests for configuration API permissions, validation, and seeded workflows."""

from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from .models import (
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    FinancialYear,
    BudgetAllocation,
    ConfigurationChange,
)

User = get_user_model()


class ProcurementConfigurationAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="config-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(
            username="config-clerk", password="pass12345"
        )

    @requires_auth
    def test_read_requires_authentication(self):
        response = self.client.get("/api/system-settings/")
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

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

    def test_invalid_boolean_value_is_rejected(self):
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

    def test_procurement_rule_rejects_invalid_amount_band(self):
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
        goods = next(
            route for route in response.data["results"] if route["code"] == "GOODS"
        )
        self.assertEqual(len(goods["stages"]), 3)
        self.assertEqual(goods["stages"][0]["order"], 1)


class ConfigurationWorkspaceTests(APITestCase):
    def setUp(self):
        from departments.models import Campus, Department, CostCenter
        from django.utils import timezone

        self.admin = User.objects.create_user(
            username="workspace-proposer", is_staff=True
        )
        self.reviewer = User.objects.create_user(
            username="workspace-reviewer", is_staff=True
        )
        self.clerk = User.objects.create_user(username="workspace-clerk")
        self.client.force_authenticate(self.admin)
        self.campus = Campus.objects.create(
            name="Actual campus", code="ACT", owner=self.admin
        )
        self.department = Department.objects.create(
            name="Actual department", code="ACT-D", campus=self.campus.name
        )
        self.centre = CostCenter.objects.create(
            name="Actual centre",
            code="ACT-CC",
            campus=self.campus.name,
            department=self.department,
            owner=self.admin,
        )
        today = timezone.localdate()
        self.today = str(today)
        self.year = FinancialYear.objects.create(
            name=f"FY {today.year}",
            start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31),
        )

    def proposal(self, tab="Schools & departments", record=None):
        return self.client.post(
            "/api/configuration/changes/",
            {
                "tab": tab,
                "record": record
                or {
                    "id": f"campus:{self.campus.pk}",
                    "name": "Renamed campus",
                    "kind": "School",
                    "scope": self.campus.name,
                    "owner": "Administrator",
                    "value": "Main receiving store",
                    "code": self.campus.code,
                    "details": {"owner_id": self.admin.pk},
                },
                "reason": "Keep the campus directory accurate",
                "effective": self.today,
            },
            format="json",
        )

    def submit(self, proposal):
        self.assertEqual(proposal.status_code, 201, proposal.data)
        response = self.client.post(
            f"/api/configuration/changes/{proposal.data['id']}/review/",
            {"action": "submit"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return proposal.data["id"]

    def approve(self, change_id):
        self.client.force_authenticate(self.reviewer)
        return self.client.post(
            f"/api/configuration/changes/{change_id}/review/",
            {"action": "approve"},
            format="json",
        )

    def test_workspace_reads_existing_records_and_no_sample_financial_balances(self):
        response = self.client.get("/api/configuration/workspace/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["schools"][0]["name"], self.campus.name)
        self.assertEqual(response.data["records"]["Cost centres"][0]["budget"], None)
        self.assertEqual(response.data["records"]["Cost centres"][0]["spent"], None)
        self.assertEqual(response.data["records"]["Notifications"], [])

    def test_proposal_is_persistent_but_does_not_mutate_business_record(self):
        response = self.proposal()
        self.assertEqual(response.status_code, 201, response.data)
        self.campus.refresh_from_db()
        self.assertEqual(self.campus.name, "Actual campus")
        self.assertEqual(ConfigurationChange.objects.get().proposed_by, self.admin)
        self.assertEqual(
            self.client.get("/api/configuration/workspace/").data["summary"]["drafts"],
            1,
        )

    def test_independent_approval_applies_existing_model_and_audits(self):
        from audit.models import AuditLog

        change_id = self.submit(self.proposal())
        result = self.approve(change_id)
        self.assertEqual(result.status_code, 200, result.data)
        self.campus.refresh_from_db()
        self.department.refresh_from_db()
        self.centre.refresh_from_db()
        self.assertEqual(self.campus.name, "Renamed campus")
        self.assertEqual(self.department.campus, "Renamed campus")
        self.assertEqual(self.centre.campus, "Renamed campus")
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                object_type="departments.Campus",
                action="update",
            ).exists()
        )

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_self_approval_is_rejected_when_access_is_enforced(self):
        change_id = self.submit(self.proposal())
        result = self.client.post(
            f"/api/configuration/changes/{change_id}/review/",
            {"action": "approve"},
            format="json",
        )
        self.assertEqual(result.status_code, 403)
        self.assertEqual(ConfigurationChange.objects.get().status, "Pending review")

    def test_stale_proposal_cannot_overwrite_another_teams_update(self):
        change_id = self.submit(self.proposal())
        self.campus.address = "Another team's update"
        self.campus.save()
        self.assertEqual(self.approve(change_id).status_code, 400)
        self.campus.refresh_from_db()
        self.assertEqual(self.campus.address, "Another team's update")

    def test_future_proposal_cannot_be_activated_early(self):
        from datetime import timedelta
        from django.utils import timezone

        change_id = self.submit(self.proposal())
        ConfigurationChange.objects.filter(pk=change_id).update(
            effective=timezone.localdate() + timedelta(days=1)
        )
        self.assertEqual(self.approve(change_id).status_code, 400)

    def test_read_only_identity_area_cannot_create_proposals(self):
        response = self.proposal(tab="User references")
        self.assertEqual(response.status_code, 400)

    def test_cost_centre_allocation_is_written_to_the_existing_centre(self):
        result = self.proposal(
            tab="Cost centres",
            record={
                "id": f"costcenter:{self.centre.pk}",
                "name": self.centre.name,
                "scope": self.campus.name,
                "owner": "Administrator",
                "value": self.department.name,
                "code": self.centre.code,
                "budget": "2500000.00",
                "details": {
                    "department_id": self.department.pk,
                    "owner_id": self.admin.pk,
                    "financial_year_id": self.year.pk,
                },
            },
        )
        change_id = self.submit(result)
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            str(BudgetAllocation.objects.get(cost_center=self.centre).amount),
            "2500000.00",
        )

    def test_budget_lines_cannot_exceed_allocation(self):
        allocation = BudgetAllocation.objects.create(
            cost_center=self.centre, financial_year=self.year, amount=100
        )
        result = self.proposal(
            tab="Budget lines",
            record={
                "id": "new-line",
                "name": "Oversized line",
                "scope": self.campus.name,
                "owner": "Finance",
                "value": "Teaching materials",
                "code": "LINE-1",
                "budget": 101,
                "details": {"allocation_id": allocation.pk},
            },
        )
        self.assertEqual(result.status_code, 400, result.data)

    def test_evaluation_weights_and_credentials_are_validated_on_server(self):
        record = {
            "id": "policy",
            "name": "Evaluation",
            "scope": "All schools",
            "owner": "Procurement",
            "value": "Criteria",
            "details": {"weights": [{"name": "Quality", "weight": 90}]},
        }
        self.assertEqual(
            self.proposal(tab="Evaluation criteria", record=record).status_code, 400
        )
        record["details"] = {"password": "must-not-be-stored"}
        self.assertEqual(
            self.proposal(tab="SAGE integration", record=record).status_code, 400
        )

    def test_reject_requires_reason_and_does_not_apply(self):
        change_id = self.submit(self.proposal())
        self.client.force_authenticate(self.reviewer)
        url = f"/api/configuration/changes/{change_id}/review/"
        self.assertEqual(
            self.client.post(url, {"action": "reject"}, format="json").status_code, 400
        )
        response = self.client.post(
            url,
            {"action": "reject", "note": "Correct the receiving location first"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.campus.refresh_from_db()
        self.assertEqual(self.campus.name, "Actual campus")

    def test_simulator_uses_live_rules_and_reports_missing_routes(self):
        ProcurementRule.objects.create(
            name="Live direct rule",
            code="LIVE",
            procurement_method="direct",
            min_amount=0,
            max_amount=None,
        )
        response = self.client.post(
            "/api/configuration/simulate/",
            {"amount": 100, "available": 200},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["blocked"])
        self.assertIn("route", response.data["reason"])

    def test_simulator_uses_actual_approval_stages(self):
        from .models import WorkflowRouteStage

        ProcurementRule.objects.create(
            name="Live direct rule",
            code="LIVE",
            procurement_method="direct",
            min_amount=0,
            max_amount=None,
        )
        route = WorkflowRoute.objects.create(name="Live route", code="LIVE")
        level = ApprovalLevel.objects.create(
            name="Actual Finance", order=1, role="Finance"
        )
        WorkflowRouteStage.objects.create(
            route=route, name="Actual financial review", order=1, approval_level=level
        )
        response = self.client.post(
            "/api/configuration/simulate/",
            {"amount": 100, "available": 200},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["blocked"])
        self.assertIn("Actual financial review", response.data["steps"])

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_temporary_access_uses_the_projects_existing_user_fallback(self):
        self.client.force_authenticate(None)
        response = self.proposal()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(ConfigurationChange.objects.get().proposed_by, self.admin)

    def test_non_admin_is_blocked_when_auth_enforced(self):
        from django.test import override_settings

        self.client.force_authenticate(self.clerk)
        with override_settings(PMS_OPEN_ACCESS=False):
            self.assertEqual(
                self.client.get("/api/configuration/workspace/").status_code, 403
            )
            self.assertEqual(self.proposal().status_code, 403)

    def test_existing_open_access_behavior_is_preserved(self):
        from django.test import override_settings

        self.client.force_authenticate(self.clerk)
        with override_settings(PMS_OPEN_ACCESS=True):
            self.assertEqual(self.proposal().status_code, 201)

    def test_notification_preview_is_persisted_only_when_explicitly_sent(self):
        from notifications.models import Notification

        payload = {
            "subject": "Hello {{recipient}}",
            "body": "Review {reference}",
            "context": {"recipient": "Reviewer", "reference": "PR-1"},
        }
        response = self.client.post(
            "/api/configuration/notification-preview/", payload, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["subject"], "Hello Reviewer")
        self.assertEqual(response.data["body"], "Review PR-1")
        self.assertFalse(
            Notification.objects.filter(related_type="configuration.preview").exists()
        )
        response = self.client.post(
            "/api/configuration/notification-preview/",
            {**payload, "send": True},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            Notification.objects.get(related_type="configuration.preview").recipient,
            self.admin,
        )
        self.assertEqual(
            len(self.client.get("/api/configuration/notification-preview/").data), 1
        )
        self.client.force_authenticate(self.reviewer)
        self.assertEqual(
            self.client.get("/api/configuration/notification-preview/").data, []
        )

    def test_notification_cannot_be_sent_with_unresolved_placeholders(self):
        response = self.client.post(
            "/api/configuration/notification-preview/",
            {"subject": "Test", "body": "Hello {{missing}}", "send": True},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)

    def test_each_native_configuration_area_applies_to_its_existing_model(self):
        from catalogue.models import CatalogueCategory
        from notifications.models import NotificationRule, NotificationTemplate
        from .models import BudgetLine, EscalationRule
        from approvals.models import Delegation

        allocation = BudgetAllocation.objects.create(
            cost_center=self.centre, financial_year=self.year, amount=10000
        )
        level = ApprovalLevel.objects.create(
            name="Existing Finance", order=1, role="Finance"
        )
        base = {
            "id": "new-record",
            "scope": self.campus.name,
            "owner": "Finance",
            "value": "Configuration justification",
            "status": "Active",
        }
        cases = [
            (
                "Schools & departments",
                {
                    "name": "New department",
                    "kind": "Department",
                    "code": "NEW-D",
                    "details": {},
                },
                "departments.Department",
            ),
            (
                "Catalogue & categories",
                {
                    "name": "New goods category",
                    "code": "NEW-CAT",
                    "details": {"type": "goods"},
                },
                CatalogueCategory,
            ),
            (
                "Sourcing thresholds",
                {
                    "name": "New sourcing band",
                    "code": "NEW-BAND",
                    "min": 0,
                    "max": None,
                    "method": "rfq",
                    "quotes": 3,
                },
                ProcurementRule,
            ),
            (
                "Budget lines",
                {
                    "name": "New budget line",
                    "code": "NEW-LINE",
                    "budget": 500,
                    "details": {"allocation_id": allocation.pk, "gl_code": "GL-1"},
                },
                BudgetLine,
            ),
            (
                "Approval levels",
                {
                    "name": "New board level",
                    "owner": "Evaluation Board",
                    "details": {"order": 2},
                },
                ApprovalLevel,
            ),
            (
                "Approval matrix",
                {
                    "name": "New route",
                    "code": "NEW-ROUTE",
                    "details": {
                        "requisition_type": "goods",
                        "stages": [
                            {
                                "name": "Finance review",
                                "order": 1,
                                "approval_level": level.pk,
                                "is_parallel": False,
                                "is_required": True,
                            }
                        ],
                    },
                },
                WorkflowRoute,
            ),
            (
                "Delegation",
                {
                    "name": "Finance absence cover",
                    "details": {
                        "delegator_id": self.admin.pk,
                        "delegate_id": self.reviewer.pk,
                        "start_date": self.today,
                        "end_date": self.today,
                    },
                },
                Delegation,
            ),
            (
                "Escalation",
                {
                    "name": "Finance deadline",
                    "deadline": 12,
                    "details": {"approval_level_id": level.pk},
                },
                EscalationRule,
            ),
            (
                "Notifications",
                {
                    "name": "New approval message",
                    "value": "Review {reference}",
                    "details": {
                        "event": "approval_request",
                        "channel": "in_app",
                        "subject": "Review requested",
                        "body": "Review {reference}",
                    },
                },
                NotificationTemplate,
            ),
            (
                "Budget controls",
                {
                    "name": "Budget protection",
                    "details": {"warning": 75, "blockInsufficient": True},
                },
                SystemSetting,
            ),
            (
                "Qualification",
                {
                    "name": "Qualification policy",
                    "details": {"scorePass": 80, "expiryDays": 14},
                },
                SystemSetting,
            ),
            (
                "Evaluation criteria",
                {
                    "name": "Published criteria",
                    "details": {
                        "weights": [
                            {"name": "Quality", "weight": 60},
                            {"name": "Cost", "weight": 40},
                        ]
                    },
                },
                SystemSetting,
            ),
        ]
        from django.apps import apps

        for tab, data, model in cases:
            with self.subTest(tab=tab):
                model = apps.get_model(model) if isinstance(model, str) else model
                count = model.objects.count()
                self.client.force_authenticate(self.admin)
                change_id = self.submit(self.proposal(tab=tab, record={**base, **data}))
                response = self.approve(change_id)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(model.objects.count(), count + 1)
        template = NotificationTemplate.objects.get(name="New approval message")
        self.client.force_authenticate(self.admin)
        change_id = self.submit(
            self.proposal(
                tab="Notification delivery",
                record={
                    **base,
                    "name": "Notify Finance",
                    "value": "Finance",
                    "details": {
                        "event": "approval_request",
                        "template_id": template.pk,
                    },
                },
            )
        )
        self.assertEqual(self.approve(change_id).status_code, 200)
        self.assertEqual(
            NotificationRule.objects.get(name="Notify Finance").template, template
        )
        workspace = self.client.get("/api/configuration/workspace/").data
        self.assertEqual(
            workspace["records"]["Budget controls"][0]["details"]["warning"], 75
        )

    def test_closed_year_allocations_are_rejected(self):
        self.year.is_closed = True
        self.year.save()
        response = self.proposal(
            tab="Cost centres",
            record={
                "id": f"costcenter:{self.centre.pk}",
                "name": self.centre.name,
                "scope": self.campus.name,
                "owner": "Finance",
                "value": "Budget",
                "code": self.centre.code,
                "budget": 100,
                "details": {
                    "department_id": self.department.pk,
                    "financial_year_id": self.year.pk,
                },
            },
        )
        self.assertEqual(response.status_code, 400, response.data)

    def test_malformed_stage_and_policy_payloads_return_validation_errors(self):
        base = {
            "id": "invalid-json-shape",
            "name": "Invalid configuration",
            "scope": "All schools",
            "owner": "Finance",
            "value": "Control",
            "code": "BAD-JSON",
        }
        cases = [
            ("Approval matrix", {"stages": "not-a-list"}),
            (
                "Approval matrix",
                {"stages": [{"name": "Stage", "order": "bad", "approval_level": None}]},
            ),
            ("Evaluation criteria", {"weights": ["not-an-object"]}),
            ("Budget controls", {"warning": "not-a-number"}),
            ("Qualification", {"requirements": ["not-an-object"]}),
        ]
        for tab, details in cases:
            with self.subTest(tab=tab, details=details):
                response = self.proposal(tab=tab, record={**base, "details": details})
                self.assertEqual(response.status_code, 400, response.data)

    def test_review_editor_body_change_updates_the_native_template(self):
        from notifications.models import NotificationTemplate

        template = NotificationTemplate.objects.create(
            name="Editable message", event="general", body_template="Old body"
        )
        change_id = self.submit(
            self.proposal(
                tab="Notifications",
                record={
                    "id": f"template:{template.pk}",
                    "name": template.name,
                    "scope": "All schools",
                    "owner": "System Administrator",
                    "value": "Updated message body",
                    "details": {
                        "event": "general",
                        "channel": "in_app",
                        "body": "Old body",
                        "subject": "Updated subject",
                    },
                },
            )
        )
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        template.refresh_from_db()
        self.assertEqual(template.body_template, "Updated message body")

    def test_overlapping_financial_years_are_rejected(self):
        response = self.proposal(
            tab="Financial years",
            record={
                "id": "new-year",
                "name": "Overlap",
                "scope": "All schools",
                "owner": "Finance",
                "value": "Year",
                "details": {"start_date": self.today, "end_date": self.today},
            },
        )
        self.assertEqual(response.status_code, 400, response.data)
