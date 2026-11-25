"""API tests for report permissions, generation, filters, and file exports."""
from core.testing import requires_auth

import csv
import io
import json
from datetime import timedelta
from decimal import Decimal

from requisitions.models import FinanceBudgetValidation
from .services import build_report_summary

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from catalogue.models import CatalogueItem
from configuration.models import BudgetAllocation, BudgetLine, FinancialYear
from configuration.services import organisation_today
from departments.models import CostCenter, Department
from requisitions.models import Requisition, RequisitionItem

from .models import ReportRun

User = get_user_model()


class ReportsAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="reports-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="reports-user", password="pass12345")

    @requires_auth
    def test_report_catalog_requires_login(self):
        response = self.client.get("/api/reports/types/")
        self.assertIn(response.status_code, (401, 403))

    def test_admin_can_list_report_types_and_supported_formats(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/reports/types/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("system_activity", [item["report_type"] for item in response.data])
        self.assertIn("csv", response.data[0]["export_formats"])
        self.assertIn("json", response.data[0]["export_formats"])

    def test_admin_can_generate_report_snapshot_and_audit_it(self):
        Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/reports/",
            {"report_type": "departments"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["record_count"], 1)
        self.assertEqual(response.data["results"][0]["code"], "FIN")
        self.assertTrue(ReportRun.objects.filter(pk=response.data["id"]).exists())
        self.assertTrue(AuditLog.objects.filter(module="reports", object_id=str(response.data["id"])).exists())

    def test_invalid_report_or_date_range_is_rejected(self):
        self.client.force_authenticate(self.admin)
        invalid_type = self.client.post(
            "/api/reports/", {"report_type": "unknown"}, format="json"
        )
        self.assertEqual(invalid_type.status_code, status.HTTP_400_BAD_REQUEST)
        invalid_dates = self.client.post(
            "/api/reports/",
            {"report_type": "departments", "date_from": "2026-10-10", "date_to": "2026-10-01"},
            format="json",
        )
        self.assertEqual(invalid_dates.status_code, status.HTTP_400_BAD_REQUEST)

    def test_date_filters_are_saved_with_the_report(self):
        Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/reports/",
            {"report_type": "departments", "date_from": "2000-01-01", "date_to": "2999-12-31"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["filters"]["date_from"], "2000-01-01")
        self.assertEqual(response.data["record_count"], 1)

    def test_procurement_activity_report_is_listed_in_catalog(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/reports/types/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_type = {item["report_type"]: item for item in response.data}
        self.assertIn("procurement_activity", by_type)
        self.assertEqual(by_type["procurement_activity"]["audience"], "administrator")
        self.assertIn("module", by_type["procurement_activity"]["filters"])
        self.assertIn("action", by_type["procurement_activity"]["filters"])

    def test_admin_can_generate_procurement_activity_report(self):
        from audit.models import AuditLog

        AuditLog.objects.create(
            actor=self.admin, module="requisitions", action="approve", details="approved requisition"
        )
        AuditLog.objects.create(
            actor=self.admin, module="configuration", action="create", details="non-procurement"
        )
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/reports/", {"report_type": "procurement_activity"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        modules = {row["module"] for row in response.data["results"]}
        self.assertIn("requisitions", modules)
        self.assertNotIn("configuration", modules)
        self.assertTrue(AuditLog.objects.filter(module="reports").exists())

    def test_procurement_activity_report_can_filter_by_module_and_action(self):
        from audit.models import AuditLog

        AuditLog.objects.create(
            actor=self.admin, module="suppliers", action="create", details="created supplier"
        )
        AuditLog.objects.create(
            actor=self.admin, module="deliveries", action="update", details="updated delivery"
        )
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/reports/",
            {
                "report_type": "procurement_activity",
                "module": "suppliers",
                "action": "create",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["record_count"], 1)
        self.assertEqual(response.data["results"][0]["module"], "suppliers")
        self.assertEqual(response.data["results"][0]["action"], "create")

    def test_non_procurement_module_is_rejected_for_procurement_activity(self):
        from audit.models import AuditLog

        AuditLog.objects.create(
            actor=self.admin, module="configuration", action="create", details="non-procurement"
        )
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/reports/",
            {"report_type": "procurement_activity", "module": "configuration"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["record_count"], 0)

    def test_admin_can_export_generated_snapshot_as_csv_and_json(self):
        Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        generated = self.client.post(
            "/api/reports/", {"report_type": "departments"}, format="json"
        )
        report_id = generated.data["id"]

        csv_response = self.client.get(f"/api/reports/{report_id}/export/?export_format=csv")
        self.assertEqual(csv_response.status_code, status.HTTP_200_OK)
        self.assertIn("attachment; filename=", csv_response["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(csv_response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["code"], "FIN")

        json_response = self.client.get(f"/api/reports/{report_id}/export/?export_format=json")
        self.assertEqual(json_response.status_code, status.HTTP_200_OK)
        self.assertEqual(json.loads(json_response.content)["results"][0]["code"], "FIN")

    def test_unsupported_export_format_returns_validation_error(self):
        self.client.force_authenticate(self.admin)
        report = ReportRun.objects.create(
            report_type="departments", title="Departments", generated_by=self.admin
        )
        self.assertTrue(ReportRun.objects.filter(pk=report.pk).exists())
        response = self.client.get(f"/api/reports/{report.pk}/export/?export_format=pdf")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)

    def test_report_history_is_paginated_and_admin_only(self):
        self.client.force_authenticate(self.admin)
        ReportRun.objects.create(report_type="departments", title="Departments", generated_by=self.admin)
        response = self.client.get("/api/reports/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

    def test_a_signed_in_user_who_is_not_an_administrator_cannot_generate_a_system_report(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            "/api/reports/", {"report_type": "departments"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ReportRun.objects.exists())

    def test_a_signed_in_user_who_is_not_an_administrator_cannot_open_a_system_report(self):
        report = ReportRun.objects.create(
            report_type="departments", title="Departments", generated_by=self.admin
        )
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(f"/api/reports/{report.pk}/").status_code, 404)
        self.assertEqual(
            self.client.get(f"/api/reports/{report.pk}/export/?export_format=csv").status_code,
            404,
        )
        self.assertEqual(self.client.get("/api/reports/").data["count"], 0)


class AuditorReportsAPITests(APITestCase):
    def setUp(self):
        from django.contrib.auth.models import Group
        self.auditor = User.objects.create_user(username="report-auditor", password="pass12345")
        group, _ = Group.objects.get_or_create(name="Internal Auditor")
        self.auditor.groups.add(group)
        self.client.force_authenticate(self.auditor)

    @requires_auth
    def test_auditor_can_generate_list_and_export_audit_report(self):
        listed = self.client.get("/api/reports/types/")
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        available = {item["report_type"] for item in listed.data}
        self.assertTrue({"auditor_summary", "auditor_exceptions", "auditor_findings", "auditor_approvals", "auditor_trail"} <= available)
        self.assertNotIn("system_configuration", available)

        generated = self.client.post("/api/reports/", {"report_type": "auditor_summary"}, format="json")
        self.assertEqual(generated.status_code, status.HTTP_201_CREATED, generated.data)
        self.assertTrue(AuditLog.objects.filter(module="reports", object_id=str(generated.data["id"])).exists())
        listed_runs = self.client.get("/api/reports/")
        self.assertEqual(listed_runs.data["count"], 1)
        exported = self.client.get(f"/api/reports/{generated.data['id']}/export/?export_format=json")
        self.assertEqual(exported.status_code, status.HTTP_200_OK)

    @requires_auth
    def test_auditor_cannot_generate_non_auditor_system_report(self):
        denied = self.client.post("/api/reports/", {"report_type": "system_configuration"}, format="json")
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN)


class DepartmentReportsAPITests(APITestCase):
    """DH-010: a Department Head generates and downloads department reports."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username="reports-admin", password="pass12345", is_staff=True
        )
        self.head = User.objects.create_user(username="science-head", password="pass12345")
        self.other_head = User.objects.create_user(username="maths-head", password="pass12345")
        self.requester = User.objects.create_user(username="requester", password="pass12345")
        self.department = Department.objects.create(name="Science", code="SCI", head=self.head)
        self.other_department = Department.objects.create(
            name="Mathematics", code="MAT", head=self.other_head
        )
        self.item = CatalogueItem.objects.create(
            name="Office chair", type=CatalogueItem.ItemType.GOODS
        )
        self.client.force_authenticate(self.head)

    def make_request(
        self,
        title="Chairs",
        department=None,
        request_status=Requisition.Status.SUBMITTED,
        quantity=2,
        cost="10.00",
        **extra,
    ):
        submitted_at = extra.pop("submitted_at", None)
        if submitted_at is None and request_status != Requisition.Status.DRAFT:
            submitted_at = timezone.now()
        requisition = Requisition.objects.create(
            requester=self.requester,
            department=department or self.department,
            title=title,
            request_type=Requisition.RequestType.GOODS,
            status=request_status,
            submitted_at=submitted_at,
            **extra,
        )
        RequisitionItem.objects.create(
            requisition=requisition,
            catalogue_item=self.item,
            quantity=quantity,
            estimated_unit_cost=None if cost is None else Decimal(cost),
        )
        return requisition
    
    
    def test_finance_budget_validation_summary_aggregates_all_records(self):
        requisition = self.make_request()

        FinanceBudgetValidation.objects.create(
            requisition=requisition,
            submission_at=timezone.now(),
            requested_amount=Decimal("100.00"),
            available_amount=Decimal("150.00"),
            is_sufficient=True,
            message="Sufficient budget",
        )
        FinanceBudgetValidation.objects.create(
            requisition=requisition,
            submission_at=timezone.now(),
            requested_amount=Decimal("200.00"),
            available_amount=Decimal("150.00"),
            is_sufficient=False,
            message="Insufficient budget",
        )

        summary = build_report_summary(
            "finance_budget_validations",
            {},
        )

        self.assertEqual(summary["total_validations"], 2)
        self.assertEqual(summary["sufficient"], 1)
        self.assertEqual(summary["insufficient"], 1)
        self.assertEqual(Decimal(summary["requested_amount"]), Decimal("300.00"))
        self.assertEqual(Decimal(summary["available_amount"]), Decimal("300.00"))

    def generate(self, report_type="department_requests", **filters):
        return self.client.post(
            "/api/reports/", {"report_type": report_type, **filters}, format="json"
        )

    def rows(self, response):
        return response.data["results"]

    # ------------------------------------------------------------ catalog
    def test_catalog_lists_the_department_reports_for_department_heads(self):
        response = self.client.get("/api/reports/types/")
        self.assertEqual(response.status_code, 200)
        by_type = {item["report_type"]: item for item in response.data}
        for report_type in (
            "department_requests",
            "department_spending",
            "department_procurement",
        ):
            self.assertEqual(by_type[report_type]["audience"], "department_head")
            self.assertEqual(by_type[report_type]["export_formats"], ["csv", "json"])
        self.assertEqual(by_type["system_activity"]["audience"], "administrator")

    # ------------------------------------------------- AC 1: requests report
    def test_head_generates_a_report_of_their_departments_requests(self):
        mine = self.make_request(title="Science chairs")
        self.make_request(title="Maths chairs", department=self.other_department)

        response = self.generate()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["record_count"], 1)
        row = self.rows(response)[0]
        self.assertEqual(row["id"], mine.pk)
        self.assertEqual(row["title"], "Science chairs")
        self.assertEqual(row["requester"], "requester")
        self.assertEqual(row["status"], "Submitted")
        self.assertEqual(Decimal(row["estimated_total"]), Decimal("20.00"))
        self.assertEqual(row["item_count"], 1)
        self.assertEqual(response.data["title"], "Department requests - Science")
        self.assertEqual(response.data["filters"]["department"], self.department.pk)
        self.assertEqual(response.data["filters"]["department_name"], "Science")
        self.assertIn("estimated_total", response.data["columns"])

    def test_the_report_shows_the_stage_and_the_reason(self):
        from approvals.models import ApprovalLevel

        level = ApprovalLevel.objects.create(name="Department Head", order=1, role="Approver")
        self.make_request(title="Waiting", current_level=level)
        self.make_request(
            title="Turned down",
            request_status=Requisition.Status.REJECTED,
            rejection_reason="No funding code.",
        )
        self.make_request(
            title="Sent back",
            request_status=Requisition.Status.RETURNED_FOR_REVISION,
            return_reason="Correct the quantities.",
        )

        rows = {row["title"]: row for row in self.rows(self.generate())}
        self.assertEqual(rows["Waiting"]["current_stage"], "Department Head")
        self.assertIsNone(rows["Turned down"]["current_stage"])
        self.assertEqual(rows["Turned down"]["reason"], "No funding code.")
        self.assertEqual(rows["Turned down"]["status"], "Rejected")
        self.assertEqual(rows["Sent back"]["reason"], "Correct the quantities.")

    def test_the_total_adds_up_every_item(self):
        requisition = self.make_request()
        RequisitionItem.objects.create(
            requisition=requisition,
            catalogue_item=self.item,
            quantity=3,
            estimated_unit_cost=Decimal("5.50"),
        )
        row = self.rows(self.generate())[0]
        self.assertEqual(Decimal(row["estimated_total"]), Decimal("36.50"))
        self.assertEqual(row["item_count"], 2)

    def test_the_status_filter_narrows_the_report(self):
        self.make_request(title="Approved one", request_status=Requisition.Status.APPROVED)
        self.make_request(title="Submitted one")
        response = self.generate(status="APPROVED")
        self.assertEqual([r["title"] for r in self.rows(response)], ["Approved one"])
        self.assertEqual(response.data["filters"]["status"], "APPROVED")

    def test_an_unknown_status_is_rejected(self):
        self.assertEqual(self.generate(status="NOPE").status_code, 400)

    def test_the_date_filters_narrow_the_report(self):
        self.make_request(title="Today")
        today = organisation_today()

        inside = self.generate(date_from=str(today - timedelta(days=1)))
        self.assertEqual([r["title"] for r in self.rows(inside)], ["Today"])
        self.assertEqual(
            inside.data["filters"]["date_from"], str(today - timedelta(days=1))
        )

        future = self.generate(date_from=str(today + timedelta(days=5)))
        self.assertEqual(future.status_code, 201)
        self.assertEqual(future.data["record_count"], 0)

        past = self.generate(date_to=str(today - timedelta(days=1)))
        self.assertEqual(past.data["record_count"], 0)

    def test_a_department_without_requests_gives_an_empty_report(self):
        response = self.generate()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["record_count"], 0)
        self.assertEqual(self.rows(response), [])
        self.assertFalse(response.data["is_truncated"])

    def test_generating_a_report_is_audited(self):
        response = self.generate()
        audit = AuditLog.objects.get(module="reports", object_id=str(response.data["id"]))
        self.assertIn("Department requests - Science", audit.details)

    def test_the_report_is_saved_for_the_head_who_generated_it(self):
        response = self.generate()
        report = ReportRun.objects.get(pk=response.data["id"])
        self.assertEqual(report.generated_by, self.head)
        self.assertEqual(response.data["generated_by"]["username"], "science-head")

    # ---------------------------------------------- the other department reports
    def test_the_spending_report_shows_the_budget_and_what_was_used(self):
        today = organisation_today()
        year = FinancialYear.objects.create(
            name="FY current",
            start_date=today - timedelta(days=100),
            end_date=today + timedelta(days=200),
        )
        center = CostCenter.objects.create(
            name="Labs", code="CC-LAB", department=self.department
        )
        allocation = BudgetAllocation.objects.create(
            cost_center=center, financial_year=year, amount=Decimal("1000.00")
        )
        BudgetLine.objects.create(
            allocation=allocation,
            name="Equipment",
            code="EQ",
            gl_code="5100",
            amount=Decimal("1000.00"),
        )
        self.make_request(request_status=Requisition.Status.APPROVED, quantity=2, cost="100.00")
        paid_request = self.make_request(request_status=Requisition.Status.VERIFIED, quantity=1, cost="50.00")
        from requisitions.models import RequisitionPayment
        from django.contrib.auth.models import Group
        finance = User.objects.create_user(username="spending-finance")
        finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        RequisitionPayment.objects.create(requisition=paid_request, supplier_name="Supplier", amount="50.00",
            payment_date=today, payment_method="bank_transfer", transaction_reference="REPORT-PAY-1",
            evidence="payments/report.pdf", evidence_original_name="report.pdf", evidence_sha256="a" * 64,
            confirmed_by=finance)
        self.make_request(request_status=Requisition.Status.SUBMITTED, quantity=1, cost="100.00")

        response = self.generate("department_spending")
        self.assertEqual(response.status_code, 201, response.data)
        summary = {
            row["name"]: row for row in self.rows(response) if row["record_type"] == "summary"
        }
        self.assertEqual(Decimal(summary["Allocated"]["amount"]), Decimal("1000.00"))
        self.assertEqual(Decimal(summary["Pending"]["amount"]), Decimal("100.00"))
        self.assertEqual(Decimal(summary["Committed"]["amount"]), Decimal("200.00"))
        self.assertEqual(Decimal(summary["Spent"]["amount"]), Decimal("50.00"))
        self.assertEqual(Decimal(summary["Available"]["amount"]), Decimal("750.00"))
        self.assertEqual(Decimal(summary["Utilization (%)"]["amount"]), Decimal("25.00"))
        self.assertEqual(summary["Allocated"]["financial_year"], "FY current")

        details = [row for row in self.rows(response) if row["record_type"] != "summary"]
        self.assertEqual(
            [(r["record_type"], r["name"], r["code"], r["gl_code"]) for r in details],
            [
                ("cost_center", "Labs", "CC-LAB", ""),
                ("budget_line", "Equipment", "EQ", "5100"),
            ],
        )

    def test_the_spending_report_can_use_another_financial_year(self):
        today = organisation_today()
        FinancialYear.objects.create(
            name="FY current",
            start_date=today - timedelta(days=100),
            end_date=today + timedelta(days=200),
        )
        past = FinancialYear.objects.create(
            name="FY past",
            start_date=today - timedelta(days=465),
            end_date=today - timedelta(days=101),
        )
        response = self.generate("department_spending", financial_year=past.pk)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.rows(response)[0]["financial_year"], "FY past")

    def test_the_spending_report_rejects_an_unknown_financial_year(self):
        response = self.generate("department_spending", financial_year=99999)
        self.assertEqual(response.status_code, 400)
        self.assertIn("financial_year", response.data)

    def test_the_spending_report_without_a_budget_shows_zeros(self):
        response = self.generate("department_spending")
        self.assertEqual(response.status_code, 201)
        summary = {row["name"]: row for row in self.rows(response)}
        self.assertEqual(Decimal(summary["Allocated"]["amount"]), Decimal("0"))
        self.assertEqual(Decimal(summary["Available"]["amount"]), Decimal("0"))
        self.assertIsNone(summary["Utilization (%)"]["amount"])

    def test_the_procurement_report_lists_each_item(self):
        self.make_request(title="Submitted chairs", quantity=3, cost="10.00")
        self.make_request(title="Still a draft", request_status=Requisition.Status.DRAFT)
        self.make_request(title="Other department", department=self.other_department)

        response = self.generate("department_procurement")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["record_count"], 1)
        row = self.rows(response)[0]
        self.assertEqual(row["title"], "Submitted chairs")
        self.assertEqual(row["item"], "Office chair")
        self.assertEqual(row["item_type"], "Goods")
        self.assertEqual(row["quantity"], 3)
        self.assertEqual(Decimal(row["estimated_unit_cost"]), Decimal("10.00"))
        self.assertEqual(Decimal(row["line_total"]), Decimal("30.00"))
        self.assertEqual(row["status"], "Submitted")

    def test_the_procurement_report_has_no_total_for_an_item_without_a_cost(self):
        self.make_request(cost=None)
        row = self.rows(self.generate("department_procurement"))[0]
        self.assertIsNone(row["estimated_unit_cost"])
        self.assertIsNone(row["line_total"])

    def test_the_procurement_report_can_be_filtered_by_status(self):
        self.make_request(title="Approved one", request_status=Requisition.Status.APPROVED)
        self.make_request(title="Submitted one")
        response = self.generate("department_procurement", status="APPROVED")
        self.assertEqual([r["title"] for r in self.rows(response)], ["Approved one"])

    def test_the_procurement_report_lists_non_catalogue_items(self):
        requisition = self.make_request(title="Markers", quantity=1, cost="1.00")
        requisition.items.all().delete()
        RequisitionItem.objects.create(
            requisition=requisition,
            custom_name="Whiteboard markers",
            unit="box",
            quantity=4,
            estimated_unit_cost=Decimal("12.50"),
        )
        response = self.generate("department_procurement")
        self.assertEqual(response.status_code, 201, response.data)
        row = self.rows(response)[0]
        self.assertEqual(row["item"], "Whiteboard markers")
        self.assertEqual(row["item_type"], "Goods")
        self.assertEqual(Decimal(row["line_total"]), Decimal("50.00"))

    # ------------------------------------------------------------ filters
    def test_department_filters_are_rejected_for_system_reports(self):
        self.client.force_authenticate(self.admin)
        for field, value in (("status", "APPROVED"), ("financial_year", 1), ("department", 1)):
            response = self.generate("departments", **{field: value})
            self.assertEqual(response.status_code, 400, field)

    def test_the_financial_year_filter_is_only_for_the_spending_report(self):
        self.assertEqual(self.generate("department_requests", financial_year=1).status_code, 400)

    def test_the_status_filter_is_not_for_the_spending_report(self):
        self.assertEqual(self.generate("department_spending", status="APPROVED").status_code, 400)

    def test_system_activity_filters_are_rejected_for_department_reports(self):
        self.assertEqual(self.generate("department_requests", module="requisitions").status_code, 400)

    # ------------------------------------------------------- who gets what
    def test_a_user_who_is_not_a_head_cannot_generate_a_department_report(self):
        self.client.force_authenticate(self.requester)
        response = self.generate()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ReportRun.objects.exists())

    def test_a_head_cannot_generate_a_report_for_another_department(self):
        self.make_request(title="Maths chairs", department=self.other_department)
        response = self.generate(department=self.other_department.pk)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["title"], "Department requests - Science")
        self.assertEqual(response.data["record_count"], 0)

    def test_a_head_cannot_generate_a_system_report(self):
        response = self.generate("departments")
        self.assertEqual(response.status_code, 403)

    def test_an_administrator_must_choose_the_department(self):
        self.client.force_authenticate(self.admin)
        response = self.generate()
        self.assertEqual(response.status_code, 400)
        self.assertIn("department", response.data)

    def test_an_administrator_can_generate_a_report_for_any_department(self):
        self.make_request(title="Maths chairs", department=self.other_department)
        self.client.force_authenticate(self.admin)
        response = self.generate(department=self.other_department.pk)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["title"], "Department requests - Mathematics")
        self.assertEqual([r["title"] for r in self.rows(response)], ["Maths chairs"])

    def test_an_unknown_department_is_not_found_for_an_administrator(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.generate(department=99999).status_code, 404)

    # ----------------------------------------------- AC 2: download the report
    def test_head_downloads_the_report_as_csv_and_json(self):
        self.make_request(title="Science chairs")
        report_id = self.generate().data["id"]

        csv_response = self.client.get(f"/api/reports/{report_id}/export/?export_format=csv")
        self.assertEqual(csv_response.status_code, 200)
        self.assertIn("attachment; filename=", csv_response["Content-Disposition"])
        self.assertIn("department-requests-science", csv_response["Content-Disposition"])
        rows = list(csv.DictReader(io.StringIO(csv_response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["title"], "Science chairs")
        self.assertEqual(Decimal(rows[0]["estimated_total"]), Decimal("20.00"))

        json_response = self.client.get(f"/api/reports/{report_id}/export/?export_format=json")
        self.assertEqual(json_response.status_code, 200)
        payload = json.loads(json_response.content)
        self.assertEqual(payload["results"][0]["title"], "Science chairs")
        self.assertEqual(payload["generated_by"], "science-head")

    def test_the_spending_report_can_be_downloaded(self):
        report_id = self.generate("department_spending").data["id"]
        response = self.client.get(f"/api/reports/{report_id}/export/?export_format=csv")
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["name"], "Allocated")

    def test_a_download_is_audited(self):
        report_id = self.generate().data["id"]
        self.client.get(f"/api/reports/{report_id}/export/?export_format=csv")
        self.assertTrue(
            AuditLog.objects.filter(
                module="reports",
                object_id=str(report_id),
                details__icontains="Exported generated report as CSV",
            ).exists()
        )

    def test_an_unsupported_download_format_is_rejected(self):
        report_id = self.generate().data["id"]
        response = self.client.get(f"/api/reports/{report_id}/export/?export_format=pdf")
        self.assertEqual(response.status_code, 400)

    def test_the_download_matches_what_was_generated(self):
        requisition = self.make_request(title="Science chairs")
        report_id = self.generate().data["id"]
        requisition.title = "Renamed afterwards"
        requisition.save()
        response = self.client.get(f"/api/reports/{report_id}/export/?export_format=json")
        self.assertEqual(json.loads(response.content)["results"][0]["title"], "Science chairs")

    # ------------------------------------------------------------ privacy
    def test_another_head_cannot_open_or_download_the_report(self):
        report_id = self.generate().data["id"]
        self.client.force_authenticate(self.other_head)
        self.assertEqual(self.client.get(f"/api/reports/{report_id}/").status_code, 404)
        self.assertEqual(
            self.client.get(f"/api/reports/{report_id}/export/?export_format=csv").status_code,
            404,
        )
        self.assertEqual(self.client.get("/api/reports/").data["count"], 0)

    def test_the_head_lists_only_their_own_reports(self):
        mine = self.generate().data["id"]
        self.client.force_authenticate(self.other_head)
        theirs = self.generate().data["id"]

        self.client.force_authenticate(self.head)
        response = self.client.get("/api/reports/")
        self.assertEqual([r["id"] for r in response.data["results"]], [mine])
        self.assertNotIn(theirs, [r["id"] for r in response.data["results"]])

    def test_the_head_does_not_see_system_reports(self):
        ReportRun.objects.create(
            report_type="departments", title="Departments", generated_by=self.admin
        )
        mine = self.generate().data["id"]
        response = self.client.get("/api/reports/")
        self.assertEqual([r["id"] for r in response.data["results"]], [mine])

    def test_an_administrator_sees_every_report(self):
        mine = self.generate().data["id"]
        system = ReportRun.objects.create(
            report_type="departments", title="Departments", generated_by=self.admin
        )
        self.client.force_authenticate(self.admin)
        ids = [r["id"] for r in self.client.get("/api/reports/").data["results"]]
        self.assertEqual(set(ids), {mine, system.pk})
        self.assertEqual(self.client.get(f"/api/reports/{mine}/").status_code, 200)
        export = self.client.get(f"/api/reports/{mine}/export/?export_format=csv")
        self.assertEqual(export.status_code, 200)

    def test_generating_a_report_changes_nothing_else(self):
        requisition = self.make_request()
        self.generate()
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertEqual(Requisition.objects.count(), 1)
