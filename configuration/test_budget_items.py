"""Item budgets preserve scope, period and allocation boundaries."""
from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from rest_framework.exceptions import ValidationError

from catalogue.models import CatalogueCategory, CatalogueItem
from departments.models import CostCenter, Department, School
from .budget_items import item_fields, publish_item, validate_item_rows
from .models import BudgetAllocation, BudgetItem, BudgetLine, FinancialYear
from .budget_item_views import BudgetItemListView


class BudgetItemTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Kibuli", code="KIB")
        cls.department = Department.objects.create(name="Catering", code="CAT", campus="Kibuli")
        cls.center = CostCenter.objects.create(name="Food", code="FOOD", department=cls.department)
        cls.category = CatalogueCategory.objects.create(name="Food", code="CAT-1")
        cls.item = CatalogueItem.objects.create(name="Rice", code="ITM-1", unit="kg", category_record=cls.category)
        cls.item.categories.add(cls.category)
        cls.year = FinancialYear.objects.create(name="2026", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))

    def row(self, **changes):
        row = dict(cost_center=self.center.pk, name="Rice", amount="10000.00", item_code="ITM-1",
                   category_code="CAT-1", school_code="KIB", start_date="2026-01-01", end_date="2026-04-30",
                   unit_cost="1000.00", maximum_quantity="10.000", unit="kg")
        row.update(changes)
        return row

    def test_valid_item_is_published_without_duplicating_catalogue(self):
        row = self.row()
        validate_item_rows([row], self.year, self.school)
        allocation = BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount=10000)
        line = BudgetLine.objects.create(allocation=allocation, name="Rice", code="BL-1", amount=10000)
        publish_item(row, line)
        self.assertEqual(BudgetItem.objects.get().catalogue_item_id, self.item.pk)
        self.assertEqual(CatalogueItem.objects.count(), 1)

    def test_section_funds_are_applied_without_using_other_school_funds(self):
        from datetime import datetime, timezone
        from departments.models import Section
        from requisitions.budget import request_budget, reserve_budget
        from requisitions.models import Requisition, RequisitionItem

        self.center.campus = self.school.name
        self.center.save(update_fields=["campus"])
        section = Section.objects.create(school=self.school, name="Lower primary")
        allocation = BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount=11000)
        for code, amount, section_id, maximum in (
            ("SCHOOL", 10000, None, "10.000"),
            ("SECTION", 1000, section.pk, "1.000"),
        ):
            line = BudgetLine.objects.create(allocation=allocation, name="Rice", code=code, amount=amount)
            publish_item(self.row(amount=str(amount), section_id=section_id, maximum_quantity=maximum), line)

        requester = get_user_model().objects.create_user(username="section-requester")
        request = Requisition.objects.create(
            requester=requester, department=self.department, school=self.school, section=section,
            submitted_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
            status=Requisition.Status.SUBMITTED, title="Rice",
        )
        row = RequisitionItem.objects.create(
            requisition=request, catalogue_item=self.item, quantity=2, unit="kg", estimated_unit_cost=1000,
        )
        self.assertEqual(request_budget(request)["available"], Decimal("1000.00"))
        self.assertTrue(request_budget(request)["exceeds_available"])
        with self.assertRaises(ValidationError):
            reserve_budget(request)

        row.quantity = 1
        row.save(update_fields=["quantity"])
        reserve_budget(request)
        self.assertEqual(request.item_budget_reservations.get().budget_item.section_id, section.pk)

        school_request = Requisition.objects.create(
            requester=requester, department=self.department, school=self.school,
            submitted_at=request.submitted_at, status=Requisition.Status.SUBMITTED, title="School rice",
        )
        RequisitionItem.objects.create(
            requisition=school_request, catalogue_item=self.item, quantity=1, unit="kg", estimated_unit_cost=1000,
        )
        self.assertEqual(request_budget(school_request)["available"], Decimal("10000.00"))
        reserve_budget(school_request)
        self.assertIsNone(school_request.item_budget_reservations.get().budget_item.section_id)

    def test_uploaded_item_limits_publish_only_after_finance_and_cfo_approval(self):
        actors = []
        for username, role in (("holder", "Budget Holder"), ("finance", "Finance"), ("cfo", "Chief Financial Officer")):
            actor = get_user_model().objects.create_user(username=username)
            actor.groups.add(Group.objects.get_or_create(name=role)[0])
            actors.append(actor)
        holder, finance, cfo = actors
        self.center.owner = holder
        self.center.save(update_fields=["owner"])
        row = self.row(cost_center_code=self.center.code)
        client = APIClient()
        client.force_authenticate(holder)
        response = client.post("/api/budget-submissions/", {"title": "Catering budget", "financial_year": self.year.pk,
            "school": self.school.pk, "rows": [row]}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        review_url = f"/api/budget-submissions/{response.data['id']}/review/"
        self.assertFalse(BudgetItem.objects.exists())
        client.force_authenticate(finance)
        response = client.post(review_url, {"decision": "approve"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(BudgetItem.objects.exists())
        client.force_authenticate(cfo)
        response = client.post(review_url, {"decision": "approve"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        budget = BudgetItem.objects.get()
        self.assertEqual((budget.catalogue_item_id, budget.school_id, budget.category_id), (self.item.pk, self.school.pk, self.category.pk))
        self.assertEqual(budget.amount, Decimal("10000.00"))

    def test_batch_validation_does_not_query_each_budget_item(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        CatalogueItem.objects.bulk_create([
            CatalogueItem(name=f"Item {index}", code=f"BATCH-{index}", unit="kg", category_record=self.category)
            for index in range(600)
        ])
        items = list(CatalogueItem.objects.filter(code__startswith="BATCH-"))
        CatalogueItem.categories.through.objects.bulk_create([
            CatalogueItem.categories.through(catalogueitem_id=item.pk, cataloguecategory_id=self.category.pk)
            for item in items
        ])
        rows = [self.row(item_code=item.code) for item in items]
        with CaptureQueriesContext(connection) as queries:
            validate_item_rows(rows, self.year, self.school)
        self.assertLess(len(queries), 25, f"Batch validation used {len(queries)} queries")

    def test_large_budget_is_published_after_both_approvals(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        for username, role in (("batch-holder", "Budget Holder"), ("batch-finance", "Finance"), ("batch-cfo", "Chief Financial Officer")):
            actor = get_user_model().objects.create_user(username=username)
            actor.groups.add(Group.objects.get_or_create(name=role)[0])
        holder = get_user_model().objects.get(username="batch-holder")
        finance = get_user_model().objects.get(username="batch-finance")
        cfo = get_user_model().objects.get(username="batch-cfo")
        CatalogueItem.objects.bulk_create([CatalogueItem(name=f"Item {index}", code=f"PUB-{index}", unit="kg", category_record=self.category) for index in range(120)])
        catalogue = list(CatalogueItem.objects.filter(code__startswith="PUB-"))
        CatalogueItem.categories.through.objects.bulk_create([CatalogueItem.categories.through(catalogueitem_id=item.pk, cataloguecategory_id=self.category.pk) for item in catalogue])
        rows = [self.row(cost_center_code=self.center.code, item_code=item.code, code=f"LINE-{index}") for index, item in enumerate(catalogue)]
        client = APIClient()
        client.force_authenticate(holder)
        response = client.post("/api/budget-submissions/", {"title": "Large budget", "financial_year": self.year.pk, "school": self.school.pk, "rows": rows}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        url = f"/api/budget-submissions/{response.data['id']}/review/"
        client.force_authenticate(finance)
        self.assertEqual(client.post(url, {"decision": "approve"}, format="json").status_code, 200)
        client.force_authenticate(cfo)
        with CaptureQueriesContext(connection) as queries:
            result = client.post(url, {"decision": "approve"}, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["status"], "Approved")
        self.assertEqual(BudgetItem.objects.count(), len(rows))
        self.assertLess(len(queries), 100, f"Approval used {len(queries)} queries")

    def test_wrong_school_rejected(self):
        School.objects.create(name="Buwaate", code="BUW")
        with self.assertRaises(ValidationError):
            validate_item_rows([self.row(school_code="BUW")], self.year)

    def test_dates_must_fit_financial_year(self):
        with self.assertRaises(ValidationError):
            validate_item_rows([self.row(end_date="2027-01-01")], self.year)

    def test_price_quantity_total_reconciles(self):
        with self.assertRaises(ValidationError):
            validate_item_rows([self.row(amount="9999.00")], self.year)

    def test_overlapping_item_periods_rejected(self):
        with self.assertRaises(ValidationError):
            validate_item_rows([self.row(), self.row(start_date="2026-04-01")], self.year)

    def test_disjoint_terms_allowed(self):
        validate_item_rows([self.row(), self.row(start_date="2026-05-01", end_date="2026-08-31")], self.year)

    def test_partial_item_columns_rejected(self):
        with self.assertRaises(ValidationError):
            item_fields({"item_code": "ITM-1"})
        self.assertEqual(item_fields({"name": "Food", "amount": "10000"}), {})

    def test_unapproved_catalogue_item_cannot_be_added_to_a_budget(self):
        self.item.review_status = "Pending review"
        self.item.save(update_fields=["review_status"])
        with self.assertRaises(ValidationError):
            item_fields(self.row())

    def test_excel_item_budget_reads_native_dates_and_numeric_cells(self):
        from datetime import datetime
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .budget_documents import extract
        holder = get_user_model().objects.create_user(username="excel-holder")
        holder.groups.add(Group.objects.get_or_create(name="Budget Holder")[0])
        self.center.owner = holder
        self.center.save(update_fields=["owner"])
        workbook = Workbook()
        workbook.active.append(["Cost centre code", "Budget line", "Amount", "Item code", "Category code", "School code",
            "Start date", "End date", "Unit of measure", "Unit cost (UGX)", "Max quantity"])
        workbook.active.append(["FOOD", "Rice", 10000, "ITM-1", "CAT-1", "KIB", datetime(2026, 1, 1),
            datetime(2026, 4, 30), "kg", 1000, 10])
        output = BytesIO()
        workbook.save(output)
        workbook.close()
        rows = extract(holder, SimpleUploadedFile("budget.xlsx", output.getvalue()), school=self.school)
        self.assertEqual(rows[0]["start_date"], "2026-01-01")
        self.assertEqual(rows[0]["end_date"], "2026-04-30")
        self.assertEqual(rows[0]["unit_cost"], "1000.00")
        self.assertEqual(rows[0]["maximum_quantity"], "10.000")

    def test_unit_matches_catalogue(self):
        with self.assertRaises(ValidationError):
            item_fields(self.row(unit="box"))
        self.assertEqual(item_fields(self.row())["maximum_quantity"], str(Decimal("10.000")))

    def test_payroll_excluded(self):
        self.item.name = "Basic salaries"
        self.item.save(update_fields=["name"])
        with self.assertRaises(ValidationError):
            validate_item_rows([self.row()], self.year)

    def test_general_user_cannot_read_budget(self):
        user = get_user_model().objects.create_user(username="requester")
        request = APIRequestFactory().get("/api/budget-items/")
        force_authenticate(request, user=user)
        self.assertEqual(BudgetItemListView.as_view()(request).status_code, 403)

    def test_holder_only_sees_owned_centres(self):
        user = get_user_model().objects.create_user(username="holder")
        user.groups.add(Group.objects.create(name="Budget Holder"))
        allocation = BudgetAllocation.objects.create(cost_center=self.center, financial_year=self.year, amount=10000)
        line = BudgetLine.objects.create(allocation=allocation, name="Rice", code="BL-1", amount=10000)
        publish_item(self.row(), line)
        def read():
            request = APIRequestFactory().get("/api/budget-items/")
            force_authenticate(request, user=user)
            return BudgetItemListView.as_view()(request)
        self.assertEqual(read().data["count"], 0)
        self.center.owner = user
        self.center.save(update_fields=["owner"])
        # A Budget Holder sees items of the schools they head.
        self.assertEqual(read().data["count"], 0)
        School.objects.filter(pk=self.school.pk).update(owner=user)
        response = read()
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["item_code"], "ITM-1")
        self.center.is_active = False
        self.center.save(update_fields=["is_active"])
        self.assertEqual(read().data["count"], 0)
