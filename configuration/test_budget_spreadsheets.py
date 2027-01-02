import io
from datetime import date, datetime, timezone
from unittest.mock import patch
from decimal import Decimal
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.test import APITestCase

from departments.models import CostCenter, Department, School
from requisitions.models import Requisition
from requisitions.budget import request_budget
from .models import BudgetAllocation, BudgetLine, BudgetSubmission, FinancialYear


def monthly_workbook(cached=True, mismatch=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "Catering"
    rows = [
        ["Proposed budget expenditure"],
        ["Particular", "Unit", "Amount", datetime(2026, 1, 1), datetime(2026, 2, 1)],
        ["Food Purchase", None, None, "=SUM(D4,D7)", "=SUM(E4,E7)"],
        ["Normal days", None, None, "=SUM(D5)*D6", "=SUM(E5)*E6"],
        ["Rice", "Kgs", 10, 10, 10],
        ["Weekly", None, None, 10, 20],
        ["Holidays", None, None, "=SUM(D8)*D9", "=SUM(E8)*E9"],
        ["Rice", "Kgs", 10, 10, 10],
        ["Weekly", None, None, 3, 4],
        ["Utilities", None, None, "=SUM(D11)", "=SUM(E11)"],
        ["Gas", "Kgs", 50, 50, 60],
    ]
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    book.save(output)
    if not cached:
        return SimpleUploadedFile("catering.xlsx", output.getvalue())
    saved = {"D3": 131 if mismatch else 130, "E3": 240, "D4": 100, "E4": 200, "D7": 30, "E7": 40, "D10": 50, "E10": 60}
    namespace = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    final = io.BytesIO()
    with ZipFile(output) as original, ZipFile(final, "w") as result:
        for item in original.infolist():
            body = original.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                root = ET.fromstring(body)
                for cell in root.findall(".//s:c", namespace):
                    if cell.attrib["r"] in saved:
                        cell.find("s:v", namespace).text = str(saved[cell.attrib["r"]])
                body = ET.tostring(root)
            result.writestr(item, body)
    return SimpleUploadedFile("catering.xlsx", final.getvalue())


class MonthlyBudgetImportTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.holder = users.create_user(username="monthly-holder")
        self.finance = users.create_user(username="monthly-finance")
        self.cfo = users.create_user(username="monthly-cfo")
        self.general = users.create_user(username="monthly-requester")
        self.head = users.create_user(username="monthly-head")
        for user, role in [(self.holder, "Budget Holder"), (self.finance, "Finance"), (self.cfo, "Chief Financial Officer"), (self.general, "General User"), (self.head, "Department Head")]:
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        self.department = Department.objects.create(name="Catering", code="CAT", head=self.head)
        self.school = School.objects.create(name="Kibuli", code="KIB", owner=self.head)
        self.department.campus = self.school.name
        self.department.save()
        self.department.campuses.add(self.school)
        self.center = CostCenter.objects.create(name="Kitchen", code="KITCHEN", department=self.department, owner=self.holder)
        self.year = FinancialYear.objects.create(name="2026", start_date="2026-01-01", end_date="2026-12-31")
        self.client.force_authenticate(self.holder)

    def extract(self, **kwargs):
        return self.client.post("/api/budget-submissions/extract/", {"file": monthly_workbook(**kwargs), "cost_center_code": self.center.code}, format="multipart")

    def submit(self, rows, year=None):
        return self.client.post("/api/budget-submissions/", {"title": "Catering budget", "financial_year": (year or self.year).pk, "rows": rows}, format="json")

    def test_nested_totals_and_weekly_rates_are_not_counted_twice(self):
        response = self.extract()
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data["rows"]
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["name"] for r in rows], ["Food Purchase / Normal days", "Food Purchase / Holidays", "Utilities"])
        self.assertEqual(sum(Decimal(row["amount"]) for row in rows), Decimal("480.00"))
        self.assertEqual(rows[0]["source"]["monthly_amounts"], {"2026-01-01": "100", "2026-02-01": "200"})
        self.assertFalse(BudgetSubmission.objects.exists())
        self.assertFalse(BudgetAllocation.objects.exists())

    def test_missing_saved_totals_and_inconsistent_subtotals_fail_clearly(self):
        self.assertEqual(self.extract(cached=False).status_code, 400)
        self.assertEqual(self.extract(mismatch=True).status_code, 400)

    def test_document_accepts_active_cost_centre_owned_by_another_user(self):
        self.center.owner = self.general
        self.center.save(update_fields=["owner"])
        response = self.extract()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["rows"])
        self.assertTrue(all(row["cost_center_code"] == self.center.code for row in response.data["rows"]))
        self.assertFalse(BudgetSubmission.objects.exists())
        self.assertFalse(BudgetAllocation.objects.exists())

    def test_document_rejects_inactive_cost_centre(self):
        self.center.is_active = False
        self.center.save(update_fields=["is_active"])
        self.assertEqual(self.extract().status_code, 400)

    def test_document_months_must_fit_the_selected_year(self):
        rows = self.extract().data["rows"]
        year = FinancialYear.objects.create(name="2027", start_date="2027-01-01", end_date="2027-12-31")
        response = self.submit(rows, year)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(BudgetSubmission.objects.exists())

    def test_finance_then_cfo_publish_the_import_for_department_budget_checks(self):
        rows = self.extract().data["rows"]
        submitted = self.submit(rows)
        self.assertEqual(submitted.status_code, 201, submitted.data)
        change_id = submitted.data["id"]
        self.assertFalse(BudgetAllocation.objects.exists())
        self.client.force_authenticate(self.finance)
        response = self.client.post(f"/api/budget-submissions/{change_id}/review/", {"decision": "approve"})
        self.assertEqual(response.data["status"], "Pending CFO")
        self.assertFalse(BudgetAllocation.objects.exists())
        self.client.force_authenticate(self.cfo)
        response = self.client.post(f"/api/budget-submissions/{change_id}/review/", {"decision": "approve"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(BudgetAllocation.objects.get().amount, Decimal("480.00"))
        self.assertEqual(BudgetLine.objects.count(), 3)
        self.assertEqual(response.data["rows"][0]["source"], rows[0]["source"])
        req = Requisition.objects.create(requester=self.general, department=self.department, title="Kitchen supplies", request_type="goods")
        with patch("requisitions.budget.organisation_today", return_value=date(2026, 1, 15)):
            self.assertEqual(request_budget(req)["allocated"], Decimal("480.00"))
        self.client.force_authenticate(self.head)
        response = self.client.get("/api/requisitions/budget/", {"financial_year": self.year.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["department"]["id"], self.department.pk)

    def test_general_users_cannot_access_budget_documents_or_budget_dashboards(self):
        self.client.force_authenticate(self.general)
        for path in ["/api/budget-submissions/", "/api/budget-submissions/options/", "/api/requisitions/budget/", "/api/finance/budget-dashboard/"]:
            self.assertEqual(self.client.get(path).status_code, 403, path)
        self.assertEqual(self.client.post("/api/budget-submissions/extract/", {"file": monthly_workbook()}, format="multipart").status_code, 403)

    def test_school_budget_can_be_read_before_department_cost_centres_are_assigned(self):
        self.center.owner = None
        self.center.save()
        response = self.client.post("/api/budget-submissions/extract/", {"file": monthly_workbook(), "school": self.school.pk}, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["rows"]), 3)
        self.assertTrue(all(not row["cost_center_code"] for row in response.data["rows"]))
        self.assertEqual(self.submit(response.data["rows"]).status_code, 400)
        self.assertFalse(BudgetAllocation.objects.exists())

    def test_school_budget_rejects_cost_centres_from_another_school(self):
        other = School.objects.create(name="Other school", code="OTHER")
        rows = self.extract().data["rows"]
        response = self.client.post("/api/budget-submissions/", {"title": "Wrong school", "financial_year": self.year.pk, "school": other.pk, "rows": rows}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(BudgetSubmission.objects.exists())

    def test_school_budget_publishes_separate_department_portions_and_heads_see_only_their_own(self):
        other_head = get_user_model().objects.create_user(username="utilities-head")
        other_department = Department.objects.create(name="Utilities", code="UTIL", campus=self.school.name, head=other_head)
        center = CostCenter.objects.create(name="Utilities centre", code="UTIL-CC", department=other_department, owner=self.holder)
        response = self.client.post("/api/budget-submissions/extract/", {"file": monthly_workbook(), "school": self.school.pk}, format="multipart")
        rows = response.data["rows"]
        for index, row in enumerate(rows):
            row["cost_center_code"] = center.code if index == 2 else self.center.code
        response = self.client.post("/api/budget-submissions/", {"title": "Kibuli budget", "financial_year": self.year.pk, "school": self.school.pk, "rows": rows}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["school_name"], "Kibuli")
        review_url = f"/api/budget-submissions/{response.data['id']}/review/"
        for user in [self.finance, self.cfo]:
            self.client.force_authenticate(user)
            response = self.client.post(review_url, {"decision": "approve"})
            self.assertEqual(response.status_code, 200, response.data)
        for user, department, amount in [(self.head, self.department, "370.00"), (other_head, other_department, "110.00")]:
            self.client.force_authenticate(user)
            response = self.client.get("/api/requisitions/budget/", {"financial_year": self.year.pk})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["department"]["id"], department.pk)
            self.assertEqual(Decimal(str(response.data["allocated"])), Decimal(amount))
        # The same imported allocation funds Finance validation and the next approval stage.
        from approvals.models import ApprovalLevel
        from requisitions.models import RequisitionItem, RequisitionReview
        head_level = ApprovalLevel.objects.create(name="Department review", role="Department Head", order=1)
        finance_level = ApprovalLevel.objects.create(name="Finance review", role="Finance", order=2)
        cfo_level = ApprovalLevel.objects.create(name="CFO decision", role="Chief Financial Officer", order=3)
        req = Requisition.objects.create(requester=self.general, school=self.school, department=self.department, title="School purchase", request_type="goods", status="SUBMITTED", submitted_at=datetime(2026, 1, 15, tzinfo=timezone.utc), current_level=finance_level)
        RequisitionItem.objects.create(requisition=req, custom_name="Supplies", quantity=1, estimated_unit_cost="100.00")
        RequisitionReview.objects.create(requisition=req, reviewer=self.head, level=head_level, decision="approved")
        self.client.force_authenticate(self.finance)
        response = self.client.post(f"/api/requisitions/{req.pk}/finance-budget-validation/", {}, format="json")
        self.assertIn(response.status_code, [200, 201], response.data)
        self.assertTrue(response.data["is_sufficient"], response.data)
        response = self.client.post(f"/api/requisitions/{req.pk}/approve/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        req.refresh_from_db()
        self.assertEqual(req.current_level_id, cfo_level.pk)
