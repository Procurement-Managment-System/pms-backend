from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from departments.models import CostCenter, Department
from .models import BudgetAllocation, FinancialYear


class DefaultDepartmentBudgetCommandTests(TestCase):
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
        self.assertEqual(BudgetAllocation.objects.count(), 1)
