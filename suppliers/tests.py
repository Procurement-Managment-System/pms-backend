from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog

from .models import Supplier

User = get_user_model()


class SupplierAPITests(APITestCase):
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
        self.supplier = Supplier.objects.create(name="Office supply", email="office@example.com", contact_person="Mary")
        self.client.force_authenticate(User.objects.create_user(username="registry-admin", is_staff=True))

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
        response = self.client.patch(url, {"portalAccess": "Suspended", "suspensionReason": "Review required"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.status, "SUSPENDED")
        self.assertEqual(self.supplier.suspension_reason, "Review required")
        response = self.client.patch(url, {"portalAccess": "Active", "suspensionReason": ""}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["portalAccess"], "Active")
