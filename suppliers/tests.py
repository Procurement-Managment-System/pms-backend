from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog

from .models import Supplier

User = get_user_model()


class SupplierAPITests(APITestCase):
    def test_supplier_routes_match_frontend_paths(self):
        self.assertEqual(reverse("supplier-list"), "/api/suppliers/")
        self.assertEqual(reverse("supplier-detail", args=[1]), "/api/suppliers/1/")
        self.assertEqual(reverse("supplier-performance"), "/api/suppliers/performance/")

    def setUp(self):
        self.admin = User.objects.create_user(
            username="supplier-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(
            username="supplier-user", password="pass12345"
        )
        self.list_url = reverse("supplier-list")
        self.supplier = Supplier.objects.create(
            name="Acme Supply",
            email="orders@acme.example",
            registration_number="REG-100",
        )
        self.detail_url = reverse("supplier-detail", args=[self.supplier.pk])

    @requires_auth
    def test_anonymous_requests_are_rejected_on_all_endpoints(self):
        responses = [
            self.client.get(self.list_url),
            self.client.post(self.list_url, {}, format="json"),
            self.client.get(self.detail_url),
            self.client.patch(self.detail_url, {}, format="json"),
        ]
        for response in responses:
            self.assertIn(
                response.status_code,
                (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
            )

    @requires_auth
    def test_non_admin_is_forbidden_on_all_endpoints(self):
        self.client.force_authenticate(self.user)
        responses = [
            self.client.get(self.list_url),
            self.client.post(self.list_url, {}, format="json"),
            self.client.get(self.detail_url),
            self.client.patch(self.detail_url, {}, format="json"),
        ]
        for response in responses:
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_lists_suppliers_with_pagination_search_and_status_filter(self):
        Supplier.objects.create(
            name="Northwind Parts",
            email="contact@northwind.example",
            contact_person="Morgan Lee",
            status=Supplier.Status.SUSPENDED,
        )
        self.client.force_authenticate(self.admin)

        response = self.client.get(self.list_url, {"page_size": 1})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertIn("next", response.data)
        self.assertIn("previous", response.data)

        response = self.client.get(self.list_url, {"search": "REG-100"})
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Acme Supply")

        response = self.client.get(self.list_url, {"status": "SUSPENDED"})
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["status"], "SUSPENDED")

    def test_admin_retrieves_supplier_and_unknown_id_returns_404(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], self.supplier.name)

        response = self.client.get(reverse("supplier-detail", args=[999999]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data, {"detail": "Not found."})

    def test_admin_creates_supplier_and_records_audit(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            self.list_url,
            {
                "name": "  Green Hill Goods  ",
                "email": " ORDERS@GREENHILL.EXAMPLE ",
                "phone": "+1 212-555-0199",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["name"], "Green Hill Goods")
        self.assertEqual(response.data["email"], "orders@greenhill.example")
        self.assertEqual(response.data["status"], Supplier.Status.ACTIVE)
        self.assertEqual(response.data["updated_by"], self.admin.pk)
        self.assertIn("updated_at", response.data)
        self.assertTrue(
            AuditLog.objects.filter(
                module="suppliers",
                action=AuditLog.Action.CREATE,
                object_id=str(response.data["id"]),
            ).exists()
        )

    def test_invalid_supplier_data_returns_400(self):
        self.client.force_authenticate(self.admin)
        base_data = {"name": "New Supplier", "email": "new@example.com"}
        invalid_data = [
            {"name": "acme supply", "email": "duplicate@example.com"},
            {**base_data, "email": "not-an-email"},
            {**base_data, "phone": "123-ABC-7890"},
            {**base_data, "phone": "12345"},
            {**base_data, "status": "PENDING"},
        ]
        for data in invalid_data:
            response = self.client.post(self.list_url, data, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_registration_number_must_be_unique_when_provided(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            self.list_url,
            {
                "name": "Other Supplier",
                "email": "other@example.com",
                "registration_number": "REG-100",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_patch_persists_updates_and_audits_field_diff(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            self.detail_url,
            {"name": "Acme Industrial", "email": "SALES@ACME.EXAMPLE"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["name"], "Acme Industrial")
        self.assertEqual(response.data["email"], "sales@acme.example")

        get_response = self.client.get(self.detail_url)
        self.assertEqual(get_response.data["name"], "Acme Industrial")
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.name, "Acme Industrial")

        log = AuditLog.objects.get(
            module="suppliers",
            action=AuditLog.Action.UPDATE,
            object_id=str(self.supplier.pk),
        )
        self.assertEqual(
            log.changes["name"],
            {"from": "Acme Supply", "to": "Acme Industrial"},
        )
        self.assertEqual(
            log.changes["email"],
            {"from": "orders@acme.example", "to": "sales@acme.example"},
        )

    def test_patch_unknown_id_returns_404(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            reverse("supplier-detail", args=[999999]),
            {"name": "Missing Supplier"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data, {"detail": "Not found."})

    def test_status_changes_persist_and_are_returned(self):
        self.client.force_authenticate(self.admin)
        for supplier_status in (Supplier.Status.INACTIVE, Supplier.Status.SUSPENDED):
            response = self.client.patch(
                self.detail_url,
                {"status": supplier_status},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.data["status"], supplier_status)
            self.supplier.refresh_from_db()
            self.assertEqual(self.supplier.status, supplier_status)


class FrontendSupplierTests(APITestCase):
    def setUp(self):
        self.supplier = Supplier.objects.create(
            name="Office supply", email="office@example.com", contact_person="Mary"
        )
        self.client.force_authenticate(
            User.objects.create_user(username="registry-admin", is_staff=True)
        )

    def test_registry_contract_and_suspend_restore(self):
        response = self.client.get("/api/frontend/suppliers/")
        self.assertEqual(response.status_code, 200)
        row = response.data["results"][0]
        self.assertEqual(row["id"], str(self.supplier.pk))
        self.assertEqual(row["contact"], "office@example.com")
        self.assertEqual(row["contactPerson"], "Mary")
        self.assertEqual(row["qualification"], "Not recorded")
        self.assertEqual(row["documents"], [])
        url = f"/api/frontend/suppliers/{self.supplier.pk}/"
        response = self.client.patch(
            url,
            {"portalAccess": "Suspended", "suspensionReason": "Review required"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.status, "SUSPENDED")
        self.assertEqual(self.supplier.suspension_reason, "Review required")
        response = self.client.patch(
            url, {"portalAccess": "Active", "suspensionReason": ""}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["portalAccess"], "Active")


class SupplierPerformanceTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="performance-admin",
            first_name="Actual",
            last_name="Creator",
            is_staff=True,
        )
        self.client.force_authenticate(self.admin)
        self.supplier = Supplier.objects.create(
            name="Measured supplier", email="supplier@example.test"
        )

    def order(
        self,
        *,
        due=None,
        delivered=None,
        verification="confirmed",
        sent=True,
        dispatched=None,
    ):
        from datetime import datetime, timezone as dt_timezone
        from requisitions.models import Requisition, PurchaseOrder
        from deliveries.models import Delivery
        from django.utils import timezone

        req = Requisition.objects.create(
            requester=self.admin, title="Recorded purchase"
        )
        order = PurchaseOrder.objects.create(
            requisition=req,
            supplier=self.supplier,
            supplier_name=self.supplier.name,
            supplier_email=self.supplier.email,
            requisition_title=req.title,
            lines=[],
            total="100",
            delivery_address="School",
            terms="Agreed terms",
            generated_by=self.admin,
            expected_delivery_date=due,
            delivery_status="SENT" if sent else "PENDING",
            dispatched_at=(dispatched or timezone.now()) if sent else None,
            dispatched_by=self.admin if sent else None,
        )
        if delivered:
            Delivery.objects.create(
                requisition=req,
                recorded_by=self.admin,
                delivered_at=datetime.combine(
                    delivered, datetime.min.time(), tzinfo=dt_timezone.utc
                ),
                verification=verification,
            )
        return order

    def test_real_deliveries_drive_metrics_and_missing_dates_do_not_lower_rate(self):
        from datetime import timedelta
        from django.utils import timezone

        end = timezone.localdate()
        self.order(due=end - timedelta(days=2), delivered=end - timedelta(days=3))
        self.order(
            due=end - timedelta(days=3),
            delivered=end - timedelta(days=1),
            verification="disputed",
        )
        self.order(due=end - timedelta(days=1))
        self.order(due=end + timedelta(days=2))
        self.order(delivered=end)
        self.order(sent=False)
        response = self.client.get(reverse("supplier-performance"))
        self.assertEqual(response.status_code, 200, response.data)
        summary = response.data["summary"]
        self.assertEqual(summary["orders"], 5)
        self.assertEqual(summary["delivered"], 3)
        self.assertEqual(summary["on_time_rate"], 50)
        self.assertEqual(summary["overdue"], 1)
        self.assertEqual(summary["disputed"], 1)
        self.assertEqual(sum(row["value"] for row in response.data["outcomes"]), 5)
        self.assertEqual(sum(row["on_time"] for row in response.data["monthly"]), 1)

    def test_empty_data_has_no_invented_score(self):
        response = self.client.get(reverse("supplier-performance"))
        self.assertIsNone(response.data["summary"]["on_time_rate"])
        self.assertEqual(response.data["summary"]["orders"], 0)
        self.assertEqual(response.data["suppliers"], [])

    def test_end_date_excludes_later_deliveries(self):
        from datetime import timedelta
        from django.utils import timezone

        end = timezone.localdate() - timedelta(days=10)
        self.order(
            due=end - timedelta(days=1),
            delivered=end + timedelta(days=2),
            dispatched=timezone.now() - timedelta(days=15),
        )
        response = self.client.get(
            reverse("supplier-performance"), {"to": end.isoformat()}
        )
        self.assertEqual(response.data["summary"]["delivered"], 0)
        self.assertEqual(response.data["summary"]["overdue"], 1)

    def test_filters_and_invalid_periods(self):
        from datetime import timedelta
        from django.utils import timezone

        end = timezone.localdate()
        self.order(due=end)
        other = Supplier.objects.create(
            name="Other measured supplier", email="other@example.test"
        )
        response = self.client.get(
            reverse("supplier-performance"), {"supplier": other.pk}
        )
        self.assertEqual(response.data["summary"]["orders"], 0)
        self.assertEqual(
            self.client.get(
                reverse("supplier-performance"), {"from": "invalid"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                reverse("supplier-performance"),
                {"from": end.isoformat(), "to": (end - timedelta(days=1)).isoformat()},
            ).status_code,
            400,
        )

    def test_follow_up_is_saved_with_real_people_and_requires_resolution(self):
        from django.utils import timezone
        from .models import SupplierFollowUp

        url = reverse("supplier-follow-ups")
        response = self.client.post(
            url,
            {
                "supplier": self.supplier.pk,
                "action": "Confirm replacement delivery",
                "due_date": timezone.localdate().isoformat(),
                "added_by": "Invented person",
            },
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["added_by"], "Actual Creator")
        detail = reverse("supplier-follow-up-detail", args=[response.data["id"]])
        self.assertEqual(
            self.client.patch(detail, {"status": "RESOLVED"}).status_code, 400
        )
        editor = User.objects.create_user(
            username="performance-editor",
            first_name="Actual",
            last_name="Editor",
            is_staff=True,
        )
        self.client.force_authenticate(editor)
        response = self.client.patch(
            detail,
            {"status": "RESOLVED", "notes": "Replacement received and confirmed."},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["added_by"], "Actual Creator")
        self.assertEqual(response.data["edited_by"], "Actual Editor")
        self.assertEqual(SupplierFollowUp.objects.get().status, "RESOLVED")
        self.assertEqual(
            self.client.get(reverse("supplier-performance")).data["summary"][
                "open_follow_ups"
            ],
            0,
        )

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_performance_is_visible_without_login_in_open_access_mode(self):
        self.client.force_authenticate(None)
        response = self.client.get(reverse("supplier-performance"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("summary", response.data)
        self.assertIn("outcomes", response.data)

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_performance_and_follow_ups_require_procurement_or_admin(self):
        self.client.force_authenticate(
            User.objects.create_user(username="performance-reader")
        )
        self.assertEqual(
            self.client.get(reverse("supplier-performance")).status_code, 403
        )
        self.assertEqual(
            self.client.get(reverse("supplier-follow-ups")).status_code, 403
        )
        self.client.force_authenticate(None)
        self.assertIn(
            self.client.get(reverse("supplier-performance")).status_code, (401, 403)
        )

    def test_uganda_midnight_boundaries_use_the_selected_calendar_day(self):
        from datetime import datetime, date, timezone as dt_timezone
        from deliveries.models import Delivery

        day = date(2024, 2, 1)
        order = self.order(
            due=day, dispatched=datetime(2024, 1, 31, 22, 30, tzinfo=dt_timezone.utc)
        )
        Delivery.objects.create(
            requisition=order.requisition,
            recorded_by=self.admin,
            delivered_at=datetime(2024, 1, 31, 23, 30, tzinfo=dt_timezone.utc),
        )
        response = self.client.get(
            reverse("supplier-performance"),
            {"from": day.isoformat(), "to": day.isoformat()},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["summary"]["orders"], 1)
        self.assertEqual(response.data["summary"]["on_time_rate"], 100)

    def test_school_filter_does_not_duplicate_multi_school_departments(self):
        from departments.models import School, Department

        first = School.objects.create(name="Performance school A", code="P-A")
        second = School.objects.create(name="Performance school B", code="P-B")
        department = Department.objects.create(
            name="Shared performance department", code="P-D", campus=first.name
        )
        department.campuses.add(first, second)
        order = self.order()
        order.requisition.department = department
        order.requisition.save()
        for school in (first, second):
            response = self.client.get(
                reverse("supplier-performance"), {"school": school.name}
            )
            self.assertEqual(response.data["summary"]["orders"], 1)
        self.assertEqual(
            self.client.get(
                reverse("supplier-performance"), {"school": "Another school"}
            ).data["summary"]["orders"],
            0,
        )
