import csv
from datetime import datetime, time, timedelta, timezone

from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from catalogue.models import CatalogueItem
from configuration.services import ORGANISATION_TIME_ZONE, organisation_today
from departments.models import Department
from reports.models import ReportRun, ReportType
from suppliers.models import SupplierAccount

from .models import StockIssue, StockIssueLine, StockItem
from .test_intake import User, create_role_user
from .test_verification import setup_receiving


class ConsumptionReportTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, _ = setup_receiving()
        self.admin = User.objects.create_user(username="consumption-admin", is_staff=True)
        self.department = Department.objects.create(name="Workshop", code="WORK")
        self.other_department = Department.objects.create(name="Laboratory", code="LAB")
        self.catalogue = CatalogueItem.objects.create(name="Gloves", code="C-GLOVE")
        self.item = StockItem.objects.create(catalogue_item=self.catalogue, item_name="Gloves", unit="box")
        self.other_item = StockItem.objects.create(item_name="Pencils", unit="each")
        self.today = organisation_today()
        self.midnight = datetime.combine(self.today, time.min, ORGANISATION_TIME_ZONE).astimezone(timezone.utc)
        self.url = reverse("stores-consumption-report")
        self.client.force_authenticate(self.manager)

    def issued(self, department, item, quantity, cost, when):
        issue = StockIssue.objects.create(
            number=f"ISS-test-{StockIssue.objects.count() + 1}", department=department,
            issued_by=self.manager, issued_at=when,
        )
        StockIssueLine.objects.create(
            issue=issue, stock_item=item, quantity=quantity, unit_cost=cost, line_value=quantity * cost,
        )

    def test_str_07_groups_by_department_and_item_with_kampala_date_and_item_filters(self):
        self.issued(self.department, self.item, 2, 10, self.midnight + timedelta(minutes=1))
        at_2230_utc = self.midnight + timedelta(minutes=90)
        self.assertEqual(at_2230_utc.time(), time(22, 30))
        self.issued(self.other_department, self.item, 1, 10, at_2230_utc)
        self.issued(self.other_department, self.other_item, 4, 1, at_2230_utc)
        self.issued(self.department, self.item, 8, 10, self.midnight - timedelta(minutes=1))
        dates = {"date_from": self.today, "date_to": self.today}
        report = self.client.get(self.url, dates)
        self.assertEqual(report.status_code, 200, report.data)
        self.assertEqual(report.data["total"], {"quantity": 7, "value": "34.00"})
        self.assertEqual([(row["department"], row["quantity"], row["value"]) for row in report.data["by_department"]],
                         [("Workshop", 2, "20.00"), ("Laboratory", 5, "14.00")])
        self.assertEqual([(row["item_name"], row["unit"], row["quantity"], row["value"]) for row in report.data["by_item"]],
                         [("Gloves", "box", 3, "30.00"), ("Pencils", "each", 4, "4.00")])
        for filters, total in (
            ({"department": self.department.pk}, {"quantity": 2, "value": "20.00"}),
            ({"catalogue_item": self.catalogue.pk}, {"quantity": 3, "value": "30.00"}),
            ({"stock_item": self.other_item.pk}, {"quantity": 4, "value": "4.00"}),
        ):
            response = self.client.get(self.url, {**dates, **filters})
            self.assertEqual(response.data["total"], total)

    def test_str_07_defaults_to_last_30_business_days_and_empty_is_zero(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["period"], {
            "date_from": (self.today - timedelta(days=29)).isoformat(), "date_to": self.today.isoformat(),
        })
        self.assertEqual(response.data["total"], {"quantity": 0, "value": "0.00"})
        self.assertEqual((response.data["by_department"], response.data["by_item"]), ([], []))
        run = ReportRun.objects.get(pk=response.data["id"])
        self.assertEqual((run.report_type, run.generated_by), (ReportType.CONSUMPTION, self.manager))
        self.assertTrue(AuditLog.objects.filter(module="reports", object_type="reports.ReportRun",
                                                object_id=str(run.pk), actor=self.manager).exists())

    def test_str_07_reversed_dates_and_invalid_format_do_not_persist_runs(self):
        invalid = {"date_from": self.today, "date_to": self.today - timedelta(days=1)}
        self.assertEqual(self.client.get(self.url, invalid).status_code, 400)
        self.assertEqual(self.client.get(self.url, {"format": "xml"}).status_code, 400)
        self.client.force_authenticate(self.admin)
        posted = self.client.post(reverse("report-list-create"), {
            "report_type": ReportType.CONSUMPTION, **invalid,
        }, format="json")
        self.assertEqual(posted.status_code, 400)
        self.assertFalse(ReportRun.objects.exists())

    def test_str_07_both_report_surfaces_share_csv_and_json_exports(self):
        self.issued(self.department, self.item, 2, 10, self.midnight)
        self.client.force_authenticate(self.admin)
        self.assertIn(ReportType.CONSUMPTION, [row["report_type"] for row in self.client.get(reverse("report-types")).data])
        result = self.client.post(reverse("report-list-create"), {"report_type": ReportType.CONSUMPTION})
        self.assertEqual(result.status_code, 201, result.data)
        generic_export = reverse("report-export", args=[result.data["id"]])
        exports = {kind: self.client.get(generic_export, {"export_format": kind}) for kind in ("csv", "json")}
        self.client.force_authenticate(self.manager)
        for kind, original in exports.items():
            with self.subTest(kind=kind):
                exported = self.client.get(self.url, {"format": kind})
                self.assertEqual(original.status_code, 200)
                self.assertEqual(exported.status_code, 200, exported.content)
                self.assertIn(f".{kind}", exported["Content-Disposition"])
                if kind == "csv":
                    rows = list(csv.DictReader(exported.content.decode("utf-8-sig").splitlines()))
                    self.assertEqual(rows[0]["value"], "20.00")
                    self.assertEqual(exported.content, original.content)
                else:
                    self.assertEqual(exported.json()["summary"], original.json()["summary"])
                    self.assertEqual(exported.json()["summary"]["total"]["value"], "20.00")

    def test_str_07_store_and_procurement_reads_preserve_report_rbac(self):
        for name, args in (
            ("report-list-create", []), ("report-types", []), ("report-detail", [1]), ("report-export", [1]),
        ):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403)
        for actor in (self.manager, self.procurement):
            self.client.force_authenticate(actor)
            self.assertEqual(self.client.get(self.url).status_code, 200)
        supplier = create_role_user("consumption-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier, supplier=self.supplier)
        plain = User.objects.create_user(username="consumption-plain")
        for actor in (None, supplier, plain):
            self.client.force_authenticate(actor)
            self.assertIn(self.client.get(self.url).status_code, (401, 403) if actor is None else (403,))
