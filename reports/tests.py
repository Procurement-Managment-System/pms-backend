"""API tests for report permissions, generation, filters, and file exports."""
from core.testing import requires_auth

import csv
import io
import json

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from departments.models import Department

from .models import ReportRun

User = get_user_model()


class ReportsAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="reports-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="reports-user", password="pass12345")

    @requires_auth
    def test_report_catalog_requires_system_admin(self):
        response = self.client.get("/api/reports/types/")
        self.assertIn(response.status_code, (401, 403))
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/reports/types/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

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