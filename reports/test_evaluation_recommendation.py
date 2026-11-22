import csv
from datetime import datetime, time, timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from configuration.services import ORGANISATION_TIME_ZONE, organisation_today
from evaluations.models import EvaluationCommitteeMember, SupplierEvaluation
from suppliers.models import Supplier

from .models import ReportRun, ReportType


class EvaluationRecommendationReportTests(APITestCase):
    def test_recommendation_filters_save_and_export_the_audited_snapshot(self):
        admin = get_user_model().objects.create_user(username="recommendation-admin", is_staff=True)
        self.client.force_authenticate(admin)
        supplier = Supplier.objects.create(name="Recommended supplier", email="recommended@example.test")
        other_supplier = Supplier.objects.create(name="Other supplier", email="other@example.test")
        members = [
            EvaluationCommitteeMember.objects.create(full_name=name, email=f"{name}@example.test")
            for name in ("first", "second", "third")
        ]
        rows = SupplierEvaluation.objects.bulk_create([
            SupplierEvaluation(
                supplier=vendor, committee_member=member, score="83.50",
                recommendation=SupplierEvaluation.Recommendation.AWARD,
            )
            for vendor, member in (
                (supplier, members[0]), (supplier, members[1]),
                (other_supplier, members[0]), (supplier, members[2]),
            )
        ])
        today = organisation_today()
        end_of_day = datetime.combine(today, time(23, 59), ORGANISATION_TIME_ZONE)
        SupplierEvaluation.objects.filter(pk__in=[row.pk for row in rows]).update(evaluation_date=end_of_day)
        SupplierEvaluation.objects.filter(pk=rows[3].pk).update(evaluation_date=end_of_day + timedelta(minutes=1))
        report_type = ReportType.EVALUATION_RECOMMENDATION

        catalog = self.client.get(reverse("report-types"))
        self.assertIn(report_type, [item["report_type"] for item in catalog.data])
        report_url = reverse("report-list-create")
        filters = {
            "report_type": report_type, "date_from": today.isoformat(), "date_to": today.isoformat(),
        }
        for identifiers, expected in (
            ({}, [rows[2], rows[1], rows[0]]),
            ({"supplier": supplier.pk}, [rows[1], rows[0]]),
            ({"committee_member": members[0].pk}, [rows[2], rows[0]]),
            ({"supplier": supplier.pk, "committee_member": members[0].pk}, [rows[0]]),
        ):
            with self.subTest(identifiers=identifiers):
                response = self.client.post(report_url, {**filters, **identifiers}, format="json")
                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual([row["id"] for row in response.data["results"]], [row.pk for row in expected])

        snapshot = ReportRun.objects.get(pk=response.data["id"])
        self.assertEqual(snapshot.filters["supplier"], supplier.pk)
        self.assertEqual(snapshot.filters["committee_member"], members[0].pk)
        self.assertEqual(snapshot.results[0]["score"], "83.50")
        SupplierEvaluation.objects.filter(pk=rows[0].pk).update(score="0.00")
        export = reverse("report-export", args=[snapshot.pk])
        payload = self.client.get(export, {"export_format": "json"})
        self.assertEqual(payload.status_code, 200)
        self.assertEqual(payload.json()["results"], snapshot.results)
        download = self.client.get(export, {"export_format": "csv"})
        self.assertEqual(download.status_code, 200)
        csv_rows = list(csv.DictReader(StringIO(download.content.decode("utf-8-sig"))))
        self.assertEqual(len(csv_rows), 1)
        self.assertEqual(csv_rows[0]["score"], "83.50")
        self.assertEqual(AuditLog.objects.filter(
            module="reports", object_type="reports.ReportRun", object_id=str(snapshot.pk), actor=admin,
        ).count(), 3)
