from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from configuration.models import BudgetAllocation, BudgetSubmission, FinancialYear
from departments.models import CostCenter, Department, School
from requisitions.models import OrganisationBudget
from requisitions.school_budget_bridge import sync_school_budget


class ApprovedSchoolBudgetBridgeTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.holder = users.create_user("budget-bridge-holder")
        self.cfo = users.create_user("budget-bridge-cfo")
        today = timezone.localdate()
        self.year = FinancialYear.objects.create(
            name="Bridge FY", start_date=today - timedelta(days=30), end_date=today + timedelta(days=330),
        )
        self.school = School.objects.create(name="Bridge School", code="BRIDGE-SCHOOL", owner=self.holder)
        department = Department.objects.create(name="Bridge Department", code="BRIDGE-DEPT")
        department.campuses.add(self.school)
        self.center = CostCenter.objects.create(
            name="Bridge Cost Centre", code="BRIDGE-CC", department=department, campus=self.school.name,
        )
        self.submission = BudgetSubmission.objects.create(
            title="Approved school budget", financial_year=self.year, school=self.school,
            submitted_by=self.holder,
            rows=[{"cost_center": self.center.pk, "amount": "2500.00"}],
            status="Approved",
            decisions=[{"user_id": self.cfo.pk, "stage": "Pending CFO", "decision": "approve"}],
        )
        BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount="2500.00")

    def test_preview_then_apply_mirrors_approved_school_total_without_changing_allocation(self):
        preview = sync_school_budget(self.school.pk, self.year.pk)
        self.assertEqual(preview["status"], "ready")
        self.assertEqual(preview["amount"], Decimal("2500.00"))
        self.assertFalse(OrganisationBudget.objects.exists())

        result = sync_school_budget(self.school.pk, self.year.pk, apply=True)
        budget = OrganisationBudget.objects.get(pk=result["budget_id"])
        self.assertEqual(result["status"], "created")
        self.assertEqual(budget.amount, Decimal("2500.00"))
        self.assertTrue(budget.approved)
        self.assertEqual(budget.created_by, self.holder)
        self.assertEqual(budget.approved_by, self.cfo)
        self.assertEqual(BudgetAllocation.objects.get(cost_center=self.center, financial_year=self.year).amount, Decimal("2500.00"))

    def test_mismatched_allocations_are_not_mirrored(self):
        BudgetAllocation.objects.filter(cost_center=self.center, financial_year=self.year).update(amount="2400.00")

        result = sync_school_budget(self.school.pk, self.year.pk, apply=True)

        self.assertEqual(result["status"], "allocations_do_not_match_approved_submissions")
        self.assertFalse(OrganisationBudget.objects.exists())

    def test_existing_pool_is_never_overwritten(self):
        existing = OrganisationBudget.objects.create(
            school=self.school, financial_year=self.year, amount="1000.00",
            approved=False, created_by=self.holder,
        )

        result = sync_school_budget(self.school.pk, self.year.pk, apply=True)

        self.assertEqual(result, {"status": "exists_pending", "budget_id": existing.pk})
        existing.refresh_from_db()
        self.assertEqual(existing.amount, Decimal("1000.00"))

    def test_pending_school_submission_prevents_partial_pool_creation(self):
        BudgetSubmission.objects.create(
            title="Another pending school budget", financial_year=self.year, school=self.school,
            submitted_by=self.holder, rows=[{"cost_center": self.center.pk, "amount": "500.00"}],
            status="Pending Finance",
        )

        result = sync_school_budget(self.school.pk, self.year.pk, apply=True)

        self.assertEqual(result["status"], "school_submission_still_pending")
        self.assertFalse(OrganisationBudget.objects.exists())
