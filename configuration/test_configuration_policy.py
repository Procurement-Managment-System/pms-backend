from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from departments.models import CostCenter, Department
from .models import BudgetAllocation, BudgetLine, ConfigurationChange, FinancialYear


class ConfigurationApprovalPolicyTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_user(username="rule-admin", is_staff=True)
        self.holder = users.create_user(username="assigned-holder")
        self.holder.groups.add(Group.objects.get_or_create(name="Budget Holder")[0])
        self.other = users.create_user(username="other-admin", is_staff=True)
        self.department = Department.objects.create(name="Science", code="SCI")
        self.centre = CostCenter.objects.create(name="Science centre", code="SCI-CC", department=self.department, owner=self.holder)
        today = timezone.localdate()
        self.year = FinancialYear.objects.create(name="Current year", start_date=today.replace(month=1, day=1), end_date=today.replace(month=12, day=31))
        self.allocation = BudgetAllocation.objects.create(cost_center=self.centre, financial_year=self.year, amount=100)
        self.client.force_authenticate(self.admin)

    def create_change(self, tab, details, **fields):
        return self.client.post("/api/configuration/changes/", {
            "tab": tab, "effective": str(timezone.localdate()),
            "record": {"id": "new-rule", "name": "New rule", "scope": "All schools", "owner": "Budget Holder", "value": "", "details": details, **fields},
        }, format="json")

    def review(self, change_id, user, action):
        self.client.force_authenticate(user)
        return self.client.post(f"/api/configuration/changes/{change_id}/review/", {"action": action}, format="json")

    def test_approval_level_saves_immediately_with_audit_and_no_reviewer(self):
        response = self.create_change("Approval levels", {"order": 1}, owner="Department Head")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(ApprovalLevel.objects.filter(name="New rule", role="Department Head", is_active=True).exists())
        change = ConfigurationChange.objects.get(pk=response.data["id"])
        self.assertEqual(change.status, "Approved")
        self.assertIsNone(change.reviewed_by)
        self.assertFalse(change.required_reviewers.exists())
        self.assertFalse(change.approvals.exists())
        self.assertTrue(AuditLog.objects.filter(actor=self.admin, object_type="approvals.ApprovalLevel", action="create").exists())
        self.assertTrue(AuditLog.objects.filter(actor=self.admin, object_type="configuration.ConfigurationChange", details__contains="saved directly").exists())

    def test_previously_pending_level_can_be_applied_without_self_approval(self):
        change = ConfigurationChange.objects.create(tab="Approval levels", effective=timezone.localdate(), proposed_by=self.admin, reason="", status="Pending review", record={"id": "old-pending", "name": "Previously sent level", "scope": "All schools", "owner": "Finance", "value": "", "details": {"order": 2}})
        change.required_reviewers.add(self.other)
        response = self.review(change.pk, self.admin, "apply")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(ApprovalLevel.objects.filter(name="Previously sent level").exists())
        self.assertEqual(self.review(change.pk, self.admin, "apply").status_code, 400)

    def test_budget_line_goes_only_to_its_cost_centre_holder(self):
        response = self.create_change("Budget lines", {"allocation_id": self.allocation.pk}, budget=25)
        self.assertEqual(response.status_code, 201, response.data)
        change_id = response.data["id"]
        self.assertEqual(response.data["approval_route"], "Budget Holder")
        self.assertFalse(BudgetLine.objects.exists())
        self.assertEqual(self.review(change_id, self.admin, "apply").status_code, 403)
        self.assertEqual(self.review(change_id, self.other, "approve").status_code, 403)
        self.client.force_authenticate(self.holder)
        assigned = self.client.get("/api/configuration/changes/?assigned=true").data["results"]
        self.assertEqual([row["id"] for row in assigned], [str(change_id)])
        self.assertTrue(assigned[0]["can_review"])
        self.assertEqual(self.review(change_id, self.holder, "approve").status_code, 200)
        self.assertEqual(BudgetLine.objects.get().amount, 25)

    def test_new_cost_centre_uses_selected_holder_and_requires_approval(self):
        response = self.create_change("Cost centres", {"department_id": self.department.pk, "owner_id": self.holder.pk})
        self.assertEqual(response.status_code, 201, response.data)
        change = ConfigurationChange.objects.get(pk=response.data["id"])
        self.assertEqual(list(change.required_reviewers.all()), [self.holder])
        self.assertEqual(self.review(change.pk, self.admin, "apply").status_code, 403)
        self.assertEqual(self.review(change.pk, self.holder, "approve").status_code, 200)
        self.assertTrue(CostCenter.objects.filter(name="New rule", owner=self.holder).exists())

    def test_missing_holder_blocks_sending_instead_of_falling_back_to_admin(self):
        self.centre.owner = None
        self.centre.save(update_fields=["owner"])
        response = self.create_change("Budget lines", {"allocation_id": self.allocation.pk}, budget=25)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ConfigurationChange.objects.exists())

    def test_non_admin_cannot_apply_an_old_pending_setting(self):
        change = ConfigurationChange.objects.create(tab="Approval levels", effective=timezone.localdate(), proposed_by=self.admin, reason="", status="Pending review", record={})
        self.assertEqual(self.review(change.pk, self.holder, "apply").status_code, 403)
