from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from configuration.serializers import BudgetLineSerializer
from .procurement_policy import is_payroll


class ProcurementPolicyTests(SimpleTestCase):
    def test_payroll_and_benefits_excluded_without_excluding_staff_purchases(self):
        for label in ('Basic Salaries', 'Staff Allowances', 'NSSF Employer Contribution',
                      'Annual Gratuity', 'Retirement & Terminal Benefits', 'Staff Children Subsidy'):
            self.assertTrue(is_payroll(label), label)
        for label in ('Staff Uniforms', 'Staff Training', 'Medical supplies', 'Catering'):
            self.assertFalse(is_payroll(label), label)

    def test_manual_budget_line_cannot_add_payroll(self):
        with self.assertRaises(ValidationError):
            BudgetLineSerializer().validate_name('Teacher allowances')
