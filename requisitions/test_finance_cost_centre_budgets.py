"""P6: Finance cost-centre budgets and budget financial years."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from catalogue.models import CatalogueCategory, CatalogueItem
from configuration.models import BudgetAllocation, BudgetItem, BudgetLine, FinancialYear
from departments.models import CostCenter, Department, School
from suppliers.models import Supplier, SupplierAccount

from .budget_ledger import allocate_payment
from .models import ItemBudgetReservation, Requisition, RequisitionItem, RequisitionPayment

User = get_user_model()
YEARS_URL = "/api/finance/budget-financial-years/"
BUDGETS_URL = "/api/finance/cost-centre-budgets/"


def user_in(name, *groups):
    user = User.objects.create_user(username=name)
    for group in groups:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


class P6FinanceBudgetTests(APITestCase):
    def setUp(self):
        self.finance = user_in("p6-finance", "Finance")
        self.requester = user_in("p6-requester")
        self.school = School.objects.create(name="P6 Kibuli", code="P6K")
        self.department = Department.objects.create(name="P6 Catering", code="P6C", campus="P6 Kibuli")
        self.other_department = Department.objects.create(name="P6 Arts", code="P6A")
        self.year = FinancialYear.objects.create(name="P6 FY 2026", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        self.empty_year = FinancialYear.objects.create(name="P6 FY 2027", start_date=date(2027, 1, 1), end_date=date(2027, 12, 31))
        self.food = CostCenter.objects.create(name="Food", code="P6-FOOD", department=self.department)
        self.paint = CostCenter.objects.create(name="Paint", code="P6-PAINT", department=self.other_department)
        CostCenter.objects.create(name="Closed", code="P6-CLOSED", department=self.department, is_active=False)
        allocation = BudgetAllocation.objects.create(cost_center=self.food, financial_year=self.year, amount=Decimal("1000.00"))
        BudgetAllocation.objects.create(cost_center=self.paint, financial_year=self.year, amount=Decimal("500.00"))
        line = BudgetLine.objects.create(allocation=allocation, code="P6-BL", name="Rice", amount=Decimal("1000.00"))
        category = CatalogueCategory.objects.create(name="P6 Food", code="P6-CAT")
        self.item = CatalogueItem.objects.create(name="P6 Rice", code="P6-ITM", unit="kg", category_record=category)
        self.budget = BudgetItem.objects.create(
            line=line, school=self.school, catalogue_item=self.item, category=category, start_date=self.year.start_date,
            end_date=self.year.end_date, unit="kg", unit_cost=10, maximum_quantity=100, amount=Decimal("1000.00"),
        )
        self.client.force_authenticate(self.finance)

    def request_with_hold(self, status, amount, *, released=False):
        submitted = timezone.now()
        request = Requisition.objects.create(
            requester=self.requester, department=self.department, school=self.school, title="Rice",
            request_type="goods", status=status, submitted_at=submitted,
        )
        row = RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=10,
                                             estimated_unit_cost=Decimal(amount) / 10)
        ItemBudgetReservation.objects.create(
            requisition=request, requisition_item=row, budget_item=self.budget, submission_at=submitted,
            amount=Decimal(amount), quantity=10, released_at=timezone.now() if released else None,
        )
        return request

    def pay(self, request, amount):
        payment = RequisitionPayment.objects.create(
            requisition=request, supplier_name="P6 Supplier", amount=Decimal(amount), payment_date=date(2026, 6, 1),
            payment_method="bank_transfer", transaction_reference=f"P6-{request.pk}", evidence="payments/p6.pdf",
            evidence_original_name="p6.pdf", evidence_sha256="b" * 64, confirmed_by=self.finance,
        )
        allocate_payment(payment, list(request.items.all()))

    def rows(self, year):
        response = self.client.get(BUDGETS_URL, {"financial_year": year.pk})
        self.assertEqual(response.status_code, 200, response.data)
        return {row["code"]: row for row in response.data}

    def test_p6_figures_follow_the_documented_rules(self):
        approved = self.request_with_hold(Requisition.Status.APPROVED, "300.00")
        self.pay(approved, "100.00")
        self.request_with_hold(Requisition.Status.SUBMITTED, "50.00")  # Not yet committed.
        self.request_with_hold(Requisition.Status.APPROVED, "70.00", released=True)  # Released hold.
        rows = self.rows(self.year)
        self.assertEqual(set(rows), {"P6-FOOD", "P6-PAINT"})
        self.assertEqual(rows["P6-FOOD"], {
            "id": self.food.pk, "code": "P6-FOOD", "name": "Food", "department": self.department.pk,
            "department_name": "P6 Catering", "allocated": "1000.00", "committed": "200.00", "spent": "100.00",
            "available": "700.00",
        })
        self.assertEqual((rows["P6-PAINT"]["allocated"], rows["P6-PAINT"]["committed"], rows["P6-PAINT"]["spent"],
                          rows["P6-PAINT"]["available"]), ("500.00", "0.00", "0.00", "500.00"))

    def test_p6_ordered_and_received_requests_stay_committed(self):
        for status in (Requisition.Status.RECEIVED, Requisition.Status.DELIVERED):
            self.request_with_hold(status, "120.00")
        self.assertEqual(self.rows(self.year)["P6-FOOD"]["committed"], "240.00")

    def test_p6_empty_year_returns_zeros(self):
        self.request_with_hold(Requisition.Status.APPROVED, "300.00")
        for row in self.rows(self.empty_year).values():
            self.assertEqual((row["allocated"], row["committed"], row["spent"], row["available"]),
                             ("0.00", "0.00", "0.00", "0.00"))

    def test_p6_missing_year_and_validation(self):
        self.assertEqual(self.client.get(BUDGETS_URL, {"financial_year": 999999}).status_code, 404)
        self.assertEqual(self.client.get(BUDGETS_URL).status_code, 400)
        self.assertEqual(self.client.get(BUDGETS_URL, {"financial_year": "this-year"}).status_code, 400)

    def test_p6_query_count_is_fixed_for_5_and_50_cost_centres(self):
        def count():
            with CaptureQueriesContext(connection) as context:
                self.assertEqual(self.client.get(BUDGETS_URL, {"financial_year": self.year.pk}).status_code, 200)
            return len(context.captured_queries)

        for index in range(3):
            CostCenter.objects.create(name=f"Extra {index}", code=f"P6-X{index}", department=self.department)
        count()
        small = count()
        for index in range(3, 48):
            centre = CostCenter.objects.create(name=f"Extra {index}", code=f"P6-X{index}", department=self.department)
            BudgetAllocation.objects.create(cost_center=centre, financial_year=self.year, amount=Decimal("10.00"))
        self.assertEqual(count(), small)

    def test_p6_financial_years_mark_the_current_kampala_year(self):
        before_midnight = datetime(2026, 12, 31, 20, 30, tzinfo=UTC)  # 23:30 in Kampala.
        after_midnight = datetime(2026, 12, 31, 21, 30, tzinfo=UTC)  # 00:30 on 1 January in Kampala.
        for instant, current in ((before_midnight, "P6 FY 2026"), (after_midnight, "P6 FY 2027")):
            with self.subTest(instant=instant), patch("django.utils.timezone.now", return_value=instant):
                response = self.client.get(YEARS_URL)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row["name"] for row in response.data if row["is_current"]], [current])
        row = next(row for row in response.data if row["name"] == "P6 FY 2026")
        self.assertEqual(row, {"id": self.year.pk, "name": "P6 FY 2026", "start": "2026-01-01", "end": "2026-12-31",
                               "is_current": False})

    def test_p6_other_roles_are_denied(self):
        supplier = Supplier.objects.create(name="P6 Supplier Ltd", email="p6@example.test", status="ACTIVE")
        supplier_user = user_in("p6-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier_user, supplier=supplier)
        for user in (supplier_user, user_in("p6-store", "Store Manager"), user_in("p6-plain"),
                     user_in("p6-procurement", "Procurement Officer")):
            for url in (YEARS_URL, f"{BUDGETS_URL}?financial_year={self.year.pk}"):
                with self.subTest(user=user.username, url=url):
                    self.client.force_authenticate(user)
                    self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(YEARS_URL).status_code, (401, 403))
