from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings

from departments.models import CostCenter, Department
from .models import BudgetAllocation, BudgetLine, FinancialYear


class DefaultDepartmentBudgetCommandTests(TestCase):
    @override_settings(
        DEFAULT_DEPARTMENT_BUDGETS_ENABLED=True,
        DEFAULT_DEPARTMENT_BUDGET_AMOUNT=Decimal("1000000.00"),
    )
    def test_command_creates_idempotent_starter_allocations(self):
        year = FinancialYear.objects.create(
            name="Current year",
            start_date=date.today().replace(month=1, day=1),
            end_date=date.today().replace(month=12, day=31),
        )
        department = Department.objects.create(name="Teaching", code="TEACH", campus="Kibuli")

        call_command("seed_default_department_budgets", stdout=StringIO())
        call_command("seed_default_department_budgets", stdout=StringIO())

        centre = CostCenter.objects.get(department=department)
        allocation = BudgetAllocation.objects.get(cost_center=centre, financial_year=year)
        self.assertEqual(allocation.amount, Decimal("1000000.00"))
        line = BudgetLine.objects.get(allocation=allocation)
        self.assertEqual(line.name, "General procurement budget")
        self.assertEqual(line.amount, Decimal("1000000.00"))
        self.assertGreater(line.amount, Decimal("0.00"))
        self.assertEqual(BudgetAllocation.objects.count(), 1)

    @override_settings(
        DEFAULT_DEPARTMENT_BUDGETS_ENABLED=True,
        DEFAULT_DEPARTMENT_BUDGET_AMOUNT=Decimal("1000000.00"),
    )
    def test_new_department_gets_preview_allocation(self):
        year = FinancialYear.objects.create(
            name="Current year",
            start_date=date.today().replace(month=1, day=1),
            end_date=date.today().replace(month=12, day=31),
        )
        department = Department.objects.create(
            name="New department", code="NEW", campus="Kibuli",
        )

        centre = CostCenter.objects.get(department=department)
        allocation = BudgetAllocation.objects.get(
            cost_center=centre, financial_year=year,
        )
        self.assertEqual(allocation.amount, Decimal("1000000.00"))

    @override_settings(DEFAULT_DEPARTMENT_BUDGETS_ENABLED=False)
    def test_disabled_preview_leaves_departments_untouched(self):
        Department.objects.create(name="No preview", code="NO-PREVIEW", campus="Kibuli")

        call_command("seed_default_department_budgets", stdout=StringIO())

        self.assertFalse(CostCenter.objects.exists())
        self.assertFalse(BudgetAllocation.objects.exists())
