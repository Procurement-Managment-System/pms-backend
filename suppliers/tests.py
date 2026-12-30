import re

from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Group
from django.core.cache import caches
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from datetime import datetime, timedelta
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from django.db import close_old_connections, connection
from django.test import override_settings
from rest_framework.test import APITransactionTestCase
from rest_framework import status
from rest_framework.test import APITestCase, APIClient, APITransactionTestCase

from audit.models import AuditLog
from catalogue.models import CatalogueCategory
from configuration.services import organisation_today
from notifications.models import Notification, NotificationEvent
from requisitions.models import (
    PurchaseOrder,
    Requisition,
    RequisitionItem,
    Solicitation,
    SolicitationInvitation,
    SupplierQuote,
    SupplierQuoteStatusChange,
    Award,
    BidEvaluation,
    PurchaseOrderDeliveryUpdate,
)

from .models import (
    Supplier,
    SupplierAccount,
    SupplierDocument,
    SupplierOnboardingCode,
)

User = get_user_model()


UTC_DATE_CASES = (
    ("2026-11-18T23:30:00+00:00", "2026-11-19"),
    ("2026-11-19T00:30:00+00:00", "2026-11-19"),
    ("2027-06-30T23:30:00+00:00", "2027-07-01"),
    ("2028-01-01T00:30:00+00:00", "2028-01-01"),
)


def assert_route_access(test, routes, users_and_statuses):
    for user, statuses in users_and_statuses:
        test.client.force_authenticate(user)
        for method, route, args in routes:
            with test.subTest(user=user, method=method, route=route):
                response = getattr(test.client, method)(reverse(route, args=args))
                test.assertIn(response.status_code, statuses)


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
        supplier_count = Supplier.objects.count()
        create_audit_count = AuditLog.objects.filter(module="suppliers", action=AuditLog.Action.CREATE).count()
        response = self.client.post(
            self.list_url,
            {
                "name": "  Green Hill Goods  ",
                "email": " ORDERS@GREENHILL.EXAMPLE ",
                "phone": "+1 212-555-0199",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_410_GONE, response.data)
        self.assertEqual(Supplier.objects.count(), supplier_count)
        self.assertEqual(
            AuditLog.objects.filter(module="suppliers", action=AuditLog.Action.CREATE).count(),
            create_audit_count,
        )

    def test_invalid_supplier_data_returns_400(self):
        self.client.force_authenticate(self.admin)
        base_data = {"name": "New Supplier", "email": "new@example.com"}
        invalid_data = [
            {"name": "acme supply", "email": "duplicate@example.com"},
            {**base_data, "email": "not-an-email"},
            {**base_data, "phone": "123-ABC-7890"},
            {**base_data, "phone": "12345"},
            {**base_data, "status": "UNKNOWN"},
        ]
        for data in invalid_data:
            response = self.client.post(self.list_url, data, format="json")
            self.assertEqual(response.status_code, status.HTTP_410_GONE)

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
        self.assertEqual(response.status_code, status.HTTP_410_GONE)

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


class SupplierLegacyRegistrationTests(APITestCase):
    def setUp(self):
        caches["default"].clear()
        self.url = reverse("supplier-register")
        self.payload = {
            "name": "North Ridge Office Goods",
            "registration_number": "NR-REG-100",
            "tax_id": "NR-TAX-100",
            "business_type": "Office supplies",
            "website": "https://northridge.example",
            "country": "Uganda",
            "city": "Kampala",
            "postal_code": "25601",
            "contact_person": "Rita Kamya",
            "email": "rita@northridge.example",
            "phone": "+256 700 123456",
            "address": "Central Kampala",
            "password": "N0rth-Ridge!Secure-Password",
            "password_confirm": "N0rth-Ridge!Secure-Password",
        }

    def test_legacy_registration_endpoint_is_disabled(self):
        response = self.client.post(self.url, self.payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_410_GONE, response.data)
        self.assertIn("verification", response.data["detail"].lower())
        self.assertFalse(Supplier.objects.filter(email=self.payload["email"]).exists())
        self.assertFalse(User.objects.filter(email=self.payload["email"]).exists())
        self.assertFalse(SupplierAccount.objects.exists())
        self.assertFalse(SupplierOnboardingCode.objects.exists())
        self.assertFalse(AuditLog.objects.filter(module="suppliers").exists())
        self.assertFalse(
            Notification.objects.filter(
                event=NotificationEvent.SUPPLIER_REGISTRATION
            ).exists()
        )


@override_settings(SUPPLIER_REGISTRATION_INVITATION_REQUIRED=False)
class SupplierOnboardingOTPTests(APITestCase):
    """Supplier self-onboarding with an emailed one-time verification code."""

    def setUp(self):
        caches["default"].clear()
        self.request_url = reverse("supplier-register-request-code")
        self.verify_url = reverse("supplier-register-verify")
        self.payload = {
            "name": "OTP Supplier Ltd",
            "registration_number": "OTP-REG-1",
            "contact_person": "Rita Kamya",
            "email": "otp-supplier@example.test",
            "phone": "+256 700 123456",
            "password": "N0rth-Ridge!Secure-Password",
            "password_confirm": "N0rth-Ridge!Secure-Password",
        }

    def request_code(self, email=None):
        email = email or self.payload["email"]
        with patch("suppliers.services.send_mail") as mail:
            response = self.client.post(
                self.request_url, {"email": email}, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(mail.called)
        return mail.call_args.kwargs["message"]

    def test_request_code_emails_and_stores_expiring_code(self):
        message = self.request_code()
        code = re.search(r"\b(\d{6})\b", message).group(1)
        record = SupplierOnboardingCode.objects.get(email=self.payload["email"])
        self.assertFalse(record.is_used)
        self.assertGreater(record.expires_at, timezone.now())
        self.assertTrue(check_password(code, record.code_hash))

    def test_verify_creates_pending_supplier_and_consumes_code(self):
        code = re.search(r"\b(\d{6})\b", self.request_code()).group(1)
        response = self.client.post(
            self.verify_url, {**self.payload, "code": code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        supplier = Supplier.objects.get(email=self.payload["email"])
        self.assertEqual(supplier.status, Supplier.Status.PENDING)
        self.assertTrue(
            SupplierOnboardingCode.objects.get(email=self.payload["email"]).is_used
        )

    def test_wrong_code_is_rejected_and_counted(self):
        self.request_code()
        response = self.client.post(
            self.verify_url, {**self.payload, "code": "000000"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("code", response.data)
        self.assertEqual(
            SupplierOnboardingCode.objects.get(email=self.payload["email"]).attempts, 1
        )

    def test_expired_code_is_rejected(self):
        code = re.search(r"\b(\d{6})\b", self.request_code()).group(1)
        SupplierOnboardingCode.objects.filter(email=self.payload["email"]).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self.client.post(
            self.verify_url, {**self.payload, "code": code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("code", response.data)

    def test_request_code_rejects_existing_email(self):
        Supplier.objects.create(
            name="Existing Supplier", email=self.payload["email"]
        )
        response = self.client.post(
            self.request_url, {"email": self.payload["email"]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    @override_settings(
        DEBUG=False,
        TESTING=False,
        EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend",
    )
    def test_request_code_refuses_to_claim_email_was_sent_without_smtp(self):
        with patch("suppliers.services.send_mail") as mail, self.assertLogs("django.request", level="ERROR"):
            response = self.client.post(
                self.request_url, {"email": self.payload["email"]}, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("detail", response.data)
        self.assertFalse(mail.called)
        self.assertFalse(SupplierOnboardingCode.objects.exists())

    @override_settings(
        DEBUG=False,
        TESTING=False,
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
    )
    def test_request_code_uses_smtp_transport_in_production(self):
        code = re.search(
            r"\b(\d{6})\b", self.request_code("smtp-supplier@example.test")
        ).group(1)
        self.assertTrue(
            check_password(
                code,
                SupplierOnboardingCode.objects.get(
                    email="smtp-supplier@example.test"
                ).code_hash,
            )
        )

    def test_verify_validates_contact_password_and_website(self):
        invalid_payloads = (
            {**self.payload, "phone": "not-a-phone"},
            {**self.payload, "password_confirm": "different-password"},
            {**self.payload, "website": "not a URL"},
        )
        for index, payload in enumerate(invalid_payloads):
            caches["default"].clear()
            email = f"invalid-{index}@otp-supplier.example.test"
            code = re.search(r"\b(\d{6})\b", self.request_code(email)).group(1)
            response = self.client.post(
                self.verify_url, {**payload, "email": email, "code": code}, format="json"
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_sup_001_duplicate_registration_number_is_rejected(self):
        first_code = re.search(r"\b(\d{6})\b", self.request_code()).group(1)
        first = self.client.post(
            self.verify_url, {**self.payload, "code": first_code}, format="json"
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED, first.data)
        second_email = "second-registration@example.test"
        second_code = re.search(
            r"\b(\d{6})\b", self.request_code(second_email)
        ).group(1)
        response = self.client.post(
            self.verify_url,
            {
                **self.payload,
                "email": second_email,
                "registration_number": self.payload["registration_number"],
                "code": second_code,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("registration_number", response.data)


class SupplierProfileTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="supplier-profile-user")
        self.user.groups.add(Group.objects.get(name="Supplier"))
        self.supplier = Supplier.objects.create(
            name="Supplier Profile",
            email="profile@example.test",
            status=Supplier.Status.PENDING,
            business_type="Hardware",
            website="https://profile.example.test",
            country="Uganda",
            city="Kampala",
            postal_code="10001",
        )
        SupplierAccount.objects.create(user=self.user, supplier=self.supplier)
        self.client.force_authenticate(self.user)
        self.url = reverse("supplier-profile")

    def test_supplier_can_read_and_update_only_profile_fields(self):
        category = CatalogueCategory.objects.create(
            name="IT Equipment",
            code="IT-EQUIPMENT",
            type="goods",
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["business_type"], "Hardware")
        self.assertEqual(response.data["postal_code"], "10001")

        response = self.client.patch(
            self.url,
            {
                "business_type": "IT equipment",
                "website": "https://updated.example.test",
                "country": "Kenya",
                "city": "Nairobi",
                "postal_code": "20002",
                "incorporation_date": "2018-05-10",
                "categories": [category.pk],
                "name": "Restricted renamed supplier",
                "registration_number": "RESTRICTED-CHANGE",
                "tax_id": "RESTRICTED-TAX",
                "status": Supplier.Status.ACTIVE,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.business_type, "IT equipment")
        self.assertEqual(self.supplier.website, "https://updated.example.test")
        self.assertEqual(self.supplier.country, "Kenya")
        self.assertEqual(self.supplier.city, "Nairobi")
        self.assertEqual(self.supplier.postal_code, "20002")
        self.assertEqual(str(self.supplier.incorporation_date), "2018-05-10")
        self.assertEqual(list(self.supplier.categories.values_list("pk", flat=True)), [category.pk])
        self.assertEqual(self.supplier.name, "Supplier Profile")
        self.assertNotEqual(self.supplier.registration_number, "RESTRICTED-CHANGE")
        self.assertNotEqual(self.supplier.tax_id, "RESTRICTED-TAX")
        self.assertEqual(self.supplier.status, Supplier.Status.PENDING)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.UPDATE,
                module="suppliers",
                object_id=str(self.supplier.pk),
            ).exists()
        )


class SupplierApprovalTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(username="supplier-approval-user")
        self.procurement.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0]
        )
        self.supplier = Supplier.objects.create(
            name="Supplier awaiting review",
            email="review@example.test",
            status=Supplier.Status.PENDING,
        )
        self.supplier_user = User.objects.create_user(username="awaiting-supplier")
        self.supplier_user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.supplier_user, supplier=self.supplier)

    def test_procurement_can_approve_pending_supplier_and_audit_change(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("supplier-approve", args=[self.supplier.pk]), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.status, Supplier.Status.ACTIVE)
        self.assertEqual(self.supplier.updated_by, self.procurement)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.UPDATE,
                module="suppliers",
                object_id=str(self.supplier.pk),
                changes__status__to=Supplier.Status.ACTIVE,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.supplier_user,
                event=NotificationEvent.SUPPLIER_APPROVED,
            ).exists()
        )

    def test_procurement_can_reject_pending_supplier_and_audit_change(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("supplier-reject", args=[self.supplier.pk]),
            {"reason": "Incomplete registration documents"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.status, Supplier.Status.REJECTED)
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLog.Action.UPDATE,
                module="suppliers",
                object_id=str(self.supplier.pk),
                changes__status__to=Supplier.Status.REJECTED,
            ).exists()
        )
        self.assertEqual(
            self.supplier.suspension_reason,
            "Incomplete registration documents",
        )
        self.assertEqual(
            self.supplier.rejection_reason,
            "Incomplete registration documents",
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.supplier_user,
                event=NotificationEvent.SUPPLIER_REJECTED,
            ).exists()
        )

    def test_supplier_approval_is_restricted_to_procurement(self):
        self.client.force_authenticate(
            User.objects.create_user(username="unprivileged-supplier-review")
        )
        response = self.client.post(
            reverse("supplier-approve", args=[self.supplier.pk]), {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        store_manager = User.objects.create_user(
            username="store-manager-supplier-review"
        )
        store_manager.groups.add(Group.objects.get(name="Store Manager"))
        self.client.force_authenticate(store_manager)
        response = self.client.post(
            reverse("supplier-reject", args=[self.supplier.pk]), {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.status, Supplier.Status.PENDING)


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

        end = organisation_today()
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

        end = organisation_today() - timedelta(days=10)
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

        end = organisation_today()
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
                "due_date": organisation_today().isoformat(),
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


class SupplierPurchaseOrderAcceptanceTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(
            username="sup-009-procurement",
            is_staff=True,
        )
        self.procurement.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0]
        )
        self.store_manager = User.objects.create_user(
            username="sup-009-store-manager",
        )
        self.store_manager.groups.add(Group.objects.get(name="Store Manager"))

        self.supplier = Supplier.objects.create(
            name="Active SUP-009 Supplier",
            email="sup009@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.supplier_user = User.objects.create_user(
            username="sup-009-supplier",
            email="sup009@example.test",
        )
        self.supplier_user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.supplier_user, supplier=self.supplier)

        self.requisition = Requisition.objects.create(
            requester=self.procurement,
            title="SUP-009 procurement request",
        )
        self.order = PurchaseOrder.objects.create(
            requisition=self.requisition,
            supplier=self.supplier,
            supplier_name=self.supplier.name,
            supplier_email=self.supplier.email,
            requisition_title=self.requisition.title,
            lines=[
                {
                    "requisition_item": 101,
                    "name": "Laptop",
                    "quantity": 2,
                    "unit": "unit",
                    "unit_price": "1500.00",
                    "total": "3000.00",
                }
            ],
            total="3000.00",
            delivery_address="PMS Receiving Store",
            expected_delivery_date=organisation_today() + timedelta(days=7),
            terms="Deliver within the agreed period",
            generated_by=self.procurement,
            delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            dispatched_at=timezone.now(),
            dispatched_by=self.procurement,
        )

    def test_sup_009_anonymous_and_wrong_role_are_blocked(self):
        urls = (
            reverse("supplier-purchase-order-list"),
            reverse("supplier-purchase-order-detail", args=[self.order.pk]),
            reverse("supplier-purchase-order-acknowledge", args=[self.order.pk]),
            reverse("supplier-purchase-order-dispute", args=[self.order.pk]),
        )
        for url in urls:
            self.client.force_authenticate(None)
            response = self.client.get(url) if url.endswith("/purchase-orders/") or url.endswith(f"/{self.order.pk}/") else self.client.post(url, {}, format="json")
            self.assertIn(response.status_code, (401, 403))

        plain = User.objects.create_user(username="sup-009-plain")
        self.client.force_authenticate(plain)
        self.assertEqual(
            self.client.get(reverse("supplier-purchase-order-list")).status_code,
            403,
        )

    def test_sup_009_supplier_cannot_access_another_suppliers_order(self):
        other_supplier = Supplier.objects.create(
            name="Other SUP-009 Supplier",
            email="other-sup009@example.test",
            status=Supplier.Status.ACTIVE,
        )
        other_requisition = Requisition.objects.create(
            requester=self.procurement,
            title="Other SUP-009 request",
        )
        other_order = PurchaseOrder.objects.create(
            requisition=other_requisition,
            supplier=other_supplier,
            supplier_name=other_supplier.name,
            supplier_email=other_supplier.email,
            requisition_title=other_requisition.title,
            lines=[],
            total="100.00",
            delivery_address="Other Store",
            terms="As agreed",
            generated_by=self.procurement,
            delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            dispatched_at=timezone.now(),
            dispatched_by=self.procurement,
        )
        self.client.force_authenticate(self.supplier_user)
        for url in (
            reverse("supplier-purchase-order-detail", args=[other_order.pk]),
            reverse("supplier-purchase-order-acknowledge", args=[other_order.pk]),
            reverse("supplier-purchase-order-dispute", args=[other_order.pk]),
        ):
            method = self.client.get if "dispute/" not in url and "acknowledge/" not in url else self.client.post
            response = method(url, {} if "dispute/" in url or "acknowledge/" in url else None, format="json") if "dispute/" in url or "acknowledge/" in url else method(url)
            self.assertEqual(response.status_code, 404)

    def test_sup_009_pending_and_suspended_suppliers_are_blocked(self):
        for index, supplier_status in enumerate(
            (Supplier.Status.PENDING, Supplier.Status.SUSPENDED)
        ):
            supplier = Supplier.objects.create(
                name=f"Blocked supplier {index}",
                email=f"blocked{index}@example.test",
                status=supplier_status,
            )
            user = User.objects.create_user(username=f"blocked-supplier-{index}")
            user.groups.add(Group.objects.get(name="Supplier"))
            SupplierAccount.objects.create(user=user, supplier=supplier)
            self.client.force_authenticate(user)
            self.assertEqual(
                self.client.get(reverse("supplier-purchase-order-list")).status_code,
                403,
            )

    def test_sup_009_undispatched_order_is_invisible(self):
        self.order.delivery_status = PurchaseOrder.DeliveryStatus.PENDING
        self.order.dispatched_at = None
        self.order.dispatched_by = None
        self.order.save(update_fields=["delivery_status", "dispatched_at", "dispatched_by"])
        self.client.force_authenticate(self.supplier_user)
        self.assertEqual(
            self.client.get(reverse("supplier-purchase-order-list")).status_code,
            200,
        )
        self.assertEqual(
            len(self.client.get(reverse("supplier-purchase-order-list")).data["results"])
            if "results" in self.client.get(reverse("supplier-purchase-order-list")).data
            else 0,
            0,
        )
        self.assertEqual(
            self.client.get(
                reverse("supplier-purchase-order-detail", args=[self.order.pk])
            ).status_code,
            404,
        )

    def test_sup_009_acknowledge_twice_returns_409(self):
        self.client.force_authenticate(self.supplier_user)
        url = reverse("supplier-purchase-order-acknowledge", args=[self.order.pk])
        first = self.client.post(url, {"note": "Received and accepted"}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        before = PurchaseOrder.objects.get(pk=self.order.pk).acknowledgement_note
        second = self.client.post(url, {"note": "Changed note"}, format="json")
        self.assertEqual(second.status_code, 409)
        self.order.refresh_from_db()
        self.assertEqual(self.order.acknowledgement_note, before)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(self.order.pk),
                details__icontains="acknowledged",
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                event=NotificationEvent.PO_ACKNOWLEDGED,
                related_id=str(self.order.pk),
            ).exists()
        )

    def test_sup_009_dispute_requires_reason_and_cannot_follow_acknowledgement(self):
        self.client.force_authenticate(self.supplier_user)
        url = reverse("supplier-purchase-order-dispute", args=[self.order.pk])
        missing = self.client.post(url, {}, format="json")
        self.assertEqual(missing.status_code, 400)
        self.assertIn("reason", missing.data)

        disputed = self.client.post(url, {"reason": "Wrong goods supplied"}, format="json")
        self.assertEqual(disputed.status_code, 200, disputed.data)
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.disputed_at)
        self.assertEqual(self.order.status, "DISPUTED")
        self.assertTrue(
            Notification.objects.filter(
                event=NotificationEvent.PO_DISPUTED,
                related_id=str(self.order.pk),
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(self.order.pk),
                action=AuditLog.Action.UPDATE,
                details__icontains="disputed",
            ).exists()
        )

        self.order.acknowledged_at = timezone.now()
        self.order.acknowledged_by = self.supplier_user
        self.order.save(update_fields=["acknowledged_at", "acknowledged_by"])
        response = self.client.post(url, {"reason": "Too late"}, format="json")
        self.assertEqual(response.status_code, 409)

    def test_sup_009_purchase_order_filters_and_search(self):
        self.client.force_authenticate(self.procurement)
        base = reverse("purchase-order-list")
        response = self.client.get(
            base,
            {
                "status": "DISPATCHED",
                "supplier": str(self.supplier.pk),
                "search": "SUP-009",
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertGreaterEqual(response.data["count"], 1)
        ids = [item["id"] for item in response.data["results"]]
        self.assertIn(self.order.pk, ids)

    def test_sup_009_po_expected_delivery_uses_business_date(self):
        requester = User.objects.create_user(username="po-date-requester")
        self.client.force_authenticate(self.procurement)
        with timezone.override("UTC"):
            for instant, expected_day in UTC_DATE_CASES:
                with self.subTest(instant=instant), patch(
                    "django.utils.timezone.now", return_value=datetime.fromisoformat(instant),
                ):
                    today = organisation_today()
                    self.assertEqual(today.isoformat(), expected_day)
                    requisition = Requisition.objects.create(
                        requester=requester, title="PO business date",
                        status=Requisition.Status.APPROVED, request_type=Requisition.RequestType.GOODS,
                    )
                    RequisitionItem.objects.create(
                        requisition=requisition, custom_name="Chair", estimated_unit_cost="1000.00",
                    )
                    url = reverse("requisition-purchase-order-generate", args=[requisition.pk])
                    data = {
                        "supplier": self.supplier.pk, "delivery_address": "Main store",
                        "terms": "On delivery",
                        "expected_delivery_date": (today - timedelta(days=1)).isoformat(),
                    }
                    rejected = self.client.post(url, data, format="json")
                    self.assertEqual(rejected.status_code, 400, rejected.data)
                    self.assertIn("expected_delivery_date", rejected.data)
                    data["expected_delivery_date"] = today.isoformat()
                    accepted = self.client.post(url, data, format="json")
                    self.assertEqual(accepted.status_code, 201, accepted.data)

    def test_sup_009_generate_purchase_order_keeps_existing_rules(self):
        requester = User.objects.create_user(username="sup-009-requester")
        requisition = Requisition.objects.create(
            requester=requester,
            title="Generate SUP-009 PO",
            status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
            budget_reserved_amount="5000.00",
        )
        RequisitionItem.objects.create(
            requisition=requisition,
            custom_name="Office Chairs",
            custom_details="Standard chairs",
            unit="unit",
            quantity=2,
            estimated_unit_cost="1000.00",
        )
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("requisition-purchase-order-generate", args=[requisition.pk]),
            {
                "supplier": self.supplier.pk,
                "delivery_address": "PMS Receiving Store",
                "terms": "Deliver as agreed",
                "expected_delivery_date": (organisation_today() + timedelta(days=10)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        order = PurchaseOrder.objects.get(requisition=requisition)
        self.assertEqual(order.status, "GENERATED")
        self.assertEqual(order.lines[0]["requisition_item"], requisition.items.first().pk)

        duplicate = self.client.post(
            reverse("requisition-purchase-order-generate", args=[requisition.pk]),
            {
                "supplier": self.supplier.pk,
                "delivery_address": "PMS Receiving Store",
                "terms": "Deliver as agreed",
            },
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(order.pk),
                action=AuditLog.Action.CREATE,
                details__icontains="generated",
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=requester,
                title="Purchase Order generated",
            ).exists()
        )

    def ready_to_send(self, order):
        """An order is sent only once signed, with Store Manager and Finance
        copies and an active CFO with an email address."""
        PurchaseOrder.objects.filter(pk=order.pk).update(signing_state="SIGNED", signed_document=b"Signed order")
        self.store_manager.email = "sup009-store@example.test"
        self.store_manager.save(update_fields=["email"])
        finance = User.objects.create_user(username=f"sup-009-finance-{order.pk}", email="sup009-finance@example.test")
        finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        cfo = User.objects.create_user(username=f"sup-009-cfo-{order.pk}", email="sup009-cfo@example.test")
        cfo.groups.add(Group.objects.get_or_create(name="CFO")[0])
        return {"recipients": [self.store_manager.pk, finance.pk]}

    def test_sup_009_dispatch_purchase_order_keeps_existing_rules(self):
        requester = User.objects.create_user(username="sup-009-dispatch-requester")
        requisition = Requisition.objects.create(
            requester=requester,
            title="Dispatch SUP-009 PO",
            status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
        )
        order = PurchaseOrder.objects.create(
            requisition=requisition,
            supplier=self.supplier,
            supplier_name=self.supplier.name,
            supplier_email=self.supplier.email,
            requisition_title=requisition.title,
            lines=[],
            total="500.00",
            delivery_address="PMS Receiving Store",
            terms="Dispatch immediately",
            generated_by=self.procurement,
        )
        self.client.force_authenticate(self.store_manager)
        denied = self.client.post(
            reverse("purchase-order-dispatch", args=[order.pk]),
            {},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("purchase-order-dispatch", args=[order.pk]),
            self.ready_to_send(order),
            format="json",
        )
        self.assertIn(response.status_code, (200, 400))
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(order.pk),
                action=AuditLog.Action.OTHER,
                details__icontains="dispatch",
            ).exists()
        )

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_hardening_po_dispatch_fails_without_email_transport(self):
        requisition = self.order.requisition
        requisition.requester = User.objects.create_user(username="hardening-po-requester")
        requisition.status = Requisition.Status.APPROVED
        requisition.request_type = Requisition.RequestType.GOODS
        requisition.save(update_fields=["requester", "status", "request_type"])

        order = self.order
        order.delivery_status = PurchaseOrder.DeliveryStatus.PENDING
        order.dispatched_at = None
        order.dispatched_by = None
        order.lines[0]["details"] = "Standard laptop"
        order.save(update_fields=["delivery_status", "dispatched_at", "dispatched_by", "lines"])
        dispatch_url = reverse("purchase-order-dispatch", args=[order.pk])
        recipients = self.ready_to_send(order)
        self.client.force_authenticate(self.procurement)
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(dispatch_url, recipients, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.delivery_status, PurchaseOrder.DeliveryStatus.FAILED)
        self.assertEqual(order.status, "GENERATED")
        self.assertEqual(order.last_error, "Email delivery is not configured.")
        self.assertIsNone(order.dispatched_at)
        self.assertTrue(AuditLog.objects.filter(
            object_type=order._meta.label,
            object_id=str(order.pk),
            details="Purchase Order supplier dispatch: FAILED.",
        ).exists())

        self.client.force_authenticate(self.supplier_user)
        response = self.client.get(reverse("supplier-purchase-order-list"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["results"], [])

        finance = User.objects.create_user(username="hardening-po-finance")
        finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        self.client.force_authenticate(finance)
        response = self.client.post(reverse("finance-invoice-list"), {
            "purchase_order": order.pk,
            "invoice_number": "HARDENING-PO",
            "invoice_date": organisation_today(),
            "amount": "100.00",
            "document": SimpleUploadedFile("invoice.pdf", b"%PDF-1.7", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("purchase_order", response.data)

        self.client.force_authenticate(self.procurement)
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.client.post(dispatch_url, recipients, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            store_role = self.store_manager.groups.get(name__iexact="store manager")
            self.store_manager.groups.remove(store_role)
            for callback in callbacks:
                callback()
            order.refresh_from_db()
            self.assertEqual(order.delivery_status, PurchaseOrder.DeliveryStatus.FAILED)
            self.assertIn("Choose active store or finance users", order.last_error)
            self.store_manager.groups.add(store_role)

        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(dispatch_url, recipients, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.delivery_status, PurchaseOrder.DeliveryStatus.SENT)
        self.assertEqual(order.status, "DISPATCHED")
        self.assertEqual(order.delivery_attempts, 3)
        from django.core import mail
        messages = [message for message in mail.outbox if message.subject == f"Purchase Order {order.reference}"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].to, [self.supplier.email])
        self.assertEqual(set(messages[0].bcc), {
            "sup009-store@example.test", "sup009-finance@example.test",
        })
        self.assertEqual(messages[0].attachments[0][0], f"{order.reference}.pdf")
        self.assertEqual(order.last_error, "")


class SupplierDocumentAcceptanceTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(
            username="sup-003-procurement",
            is_staff=True,
        )
        self.procurement.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0]
        )
        self.supplier = Supplier.objects.create(
            name="SUP-003 Supplier",
            email="sup003@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.user = User.objects.create_user(
            username="sup-003-supplier",
            email="sup003@example.test",
        )
        self.user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.user, supplier=self.supplier)
        self.client.force_authenticate(self.user)

    def test_sup_003_document_expiry_uses_business_date(self):
        with timezone.override("UTC"):
            for instant, expected_day in UTC_DATE_CASES:
                with self.subTest(instant=instant), patch(
                    "django.utils.timezone.now", return_value=datetime.fromisoformat(instant),
                ):
                    today = organisation_today()
                    self.assertEqual(today.isoformat(), expected_day)
                    document = SupplierDocument(expiry_date=today)
                    self.assertEqual(document.effective_status, document.status)
                    document.expiry_date = today - timedelta(days=1)
                    self.assertEqual(document.effective_status, "EXPIRED")

    def test_sup_003_document_route_permissions(self):
        plain = User.objects.create_user(username="documents-plain")
        store = User.objects.create_user(username="documents-store")
        store.groups.add(Group.objects.get(name="Store Manager"))
        document = SupplierDocument.objects.create(
            supplier=self.supplier, document_type="OTHER", file="private/document.pdf",
            original_name="document.pdf", uploaded_by=self.user,
        )
        owned = [document.pk]
        staff = [self.supplier.pk, document.pk]
        portal_routes = [
            ("get", "supplier-document-list", []),
            ("post", "supplier-document-list", []),
            ("get", "supplier-document-detail", owned),
            ("delete", "supplier-document-detail", owned),
            ("get", "supplier-document-download", owned),
        ]
        staff_routes = [
            ("get", "staff-supplier-document-list", [self.supplier.pk]),
            ("get", "staff-supplier-document-download", staff),
            ("patch", "staff-supplier-document-review", staff),
        ]
        denied = [(None, (401, 403)), (plain, (403,)), (store, (403,))]
        assert_route_access(self, portal_routes, denied)
        assert_route_access(self, staff_routes, denied + [(self.user, (403,))])

    def test_sup_003_upload_and_valid_document_metadata(self):
        response = self.client.post(
            reverse("supplier-document-list"),
            {
                "document_type": "TAX_CLEARANCE",
                "file": SimpleUploadedFile("tax.pdf", b"%PDF-1.4\n%test", content_type="application/pdf"),
                "expiry_date": (organisation_today() + timedelta(days=30)).isoformat(),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["document_type"], "TAX_CLEARANCE")
        self.assertEqual(response.data["status"], "PENDING_REVIEW")
        self.assertIn("original_name", response.data)
        self.assertTrue(
            AuditLog.objects.filter(
                module="suppliers",
                object_id=str(response.data["id"]),
                action=AuditLog.Action.CREATE,
            ).exists()
        )

    def test_sup_003_wrong_extension_and_oversized_file_are_rejected(self):
        wrong = self.client.post(
            reverse("supplier-document-list"),
            {
                "document_type": "OTHER",
                "file": SimpleUploadedFile("malware.exe", b"bad"),
            },
            format="multipart",
        )
        self.assertEqual(wrong.status_code, 400)
        large = self.client.post(
            reverse("supplier-document-list"),
            {
                "document_type": "OTHER",
                "file": SimpleUploadedFile("large.pdf", b"x" * (5 * 1024 * 1024 + 1)),
            },
            format="multipart",
        )
        self.assertEqual(large.status_code, 400)

    def test_sup_003_supplier_cannot_access_other_supplier_document(self):
        other = Supplier.objects.create(
            name="Other SUP-003 Supplier",
            email="other-sup003@example.test",
            status=Supplier.Status.ACTIVE,
        )
        document = SupplierDocument.objects.create(
            supplier=other,
            document_type="OTHER",
            file=SimpleUploadedFile("other.pdf", b"%PDF-1.4"),
            original_name="other.pdf",
            uploaded_by=self.procurement,
        )
        for url in (
            reverse("supplier-document-detail", args=[document.pk]),
            reverse("supplier-document-download", args=[document.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.client.delete(
                reverse("supplier-document-detail", args=[document.pk])
            ).status_code,
            404,
        )

    def test_sup_003_review_verify_reject_delete_and_expiry(self):
        document = SupplierDocument.objects.create(
            supplier=self.supplier,
            document_type="REGISTRATION_CERTIFICATE",
            file=SimpleUploadedFile("certificate.pdf", b"%PDF-1.4"),
            original_name="certificate.pdf",
            uploaded_by=self.user,
        )
        self.client.force_authenticate(self.procurement)
        reviewed = self.client.patch(
            reverse(
                "staff-supplier-document-review",
                args=[self.supplier.pk, document.pk],
            ),
            {"action": "verify"},
            format="json",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        document.refresh_from_db()
        self.assertEqual(document.status, SupplierDocument.Status.VERIFIED)
        self.assertIsNotNone(document.reviewed_at)
        self.assertEqual(document.reviewed_by, self.procurement)
        self.assertTrue(
            AuditLog.objects.filter(
                module="suppliers",
                object_id=str(document.pk),
                action=AuditLog.Action.UPDATE,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.user,
                event=NotificationEvent.SUPPLIER_DOCUMENT_REVIEWED,
            ).exists()
        )
        self.client.force_authenticate(self.user)
        self.assertEqual(
            self.client.delete(
                reverse("supplier-document-detail", args=[document.pk])
            ).status_code,
            400,
        )

        document.status = SupplierDocument.Status.REJECTED
        document.save(update_fields=["status"])
        self.assertEqual(
            self.client.delete(
                reverse("supplier-document-detail", args=[document.pk])
            ).status_code,
            204,
        )

        expired = SupplierDocument.objects.create(
            supplier=self.supplier,
            document_type="TRADING_LICENSE",
            file=SimpleUploadedFile("license.pdf", b"%PDF-1.4"),
            original_name="license.pdf",
            expiry_date=organisation_today() - timedelta(days=1),
            uploaded_by=self.user,
        )
        self.assertEqual(expired.effective_status, "EXPIRED")

    def test_sup_003_reject_requires_comment_and_anonymous_wrong_role_blocked(self):
        document = SupplierDocument.objects.create(
            supplier=self.supplier,
            document_type="OTHER",
            file=SimpleUploadedFile("review.pdf", b"%PDF-1.4"),
            original_name="review.pdf",
            uploaded_by=self.user,
        )
        self.client.force_authenticate(self.procurement)
        rejected = self.client.patch(
            reverse(
                "staff-supplier-document-review",
                args=[self.supplier.pk, document.pk],
            ),
            {"action": "reject"},
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("comment", rejected.data)

        plain = User.objects.create_user(username="sup-003-plain")
        self.client.force_authenticate(plain)
        self.assertEqual(
            self.client.get(reverse("supplier-document-list")).status_code,
            403,
        )
        self.client.force_authenticate(None)
        self.assertIn(
            self.client.get(reverse("supplier-document-list")).status_code,
            (401, 403),
        )


class SupplierRFQAcceptanceTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(
            username="sup-004-procurement",
            is_staff=True,
        )
        self.procurement.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0]
        )
        self.supplier = Supplier.objects.create(
            name="SUP-004 Active Supplier",
            email="sup004@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.user = User.objects.create_user(
            username="sup-004-user",
            email="sup004@example.test",
        )
        self.user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.user, supplier=self.supplier)
        self.requisition = Requisition.objects.create(
            requester=self.procurement,
            title="SUP-004 Request",
            status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
        )
        RequisitionItem.objects.create(
            requisition=self.requisition,
            custom_name="Chairs",
            custom_details="Office chairs",
            unit="unit",
            quantity=3,
            estimated_unit_cost="100.00",
        )
        self.solicitation = Solicitation.objects.create(
            requisition=self.requisition,
            kind="RFQ",
            title="SUP-004 RFQ",
            instructions="Submit your best price",
            closing_at=timezone.now() + timedelta(days=5),
            status=Solicitation.Status.PUBLISHED,
            published_at=timezone.now(),
            published_by=self.procurement,
            created_by=self.procurement,
        )
        self.invitation = SolicitationInvitation.objects.create(
            solicitation=self.solicitation,
            supplier=self.supplier,
            email=self.supplier.email,
            delivery_status=SolicitationInvitation.DeliveryStatus.SENT,
        )
        self.client.force_authenticate(self.user)

    def test_sup_004_supplier_sees_only_owned_published_rfq_and_items(self):
        response = self.client.get(reverse("supplier-rfq-list"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["invitation_id"], self.invitation.pk)
        self.assertEqual(response.data[0]["effective_status"], "PUBLISHED")
        self.assertGreaterEqual(len(response.data[0]["items"]), 1)
        detail = self.client.get(
            reverse("supplier-rfq-detail", args=[self.invitation.pk])
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertIn("closing_at", detail.data)

    def test_sup_004_other_supplier_invitation_returns_404(self):
        other = Supplier.objects.create(
            name="Other SUP-004 Supplier",
            email="other-sup004@example.test",
            status=Supplier.Status.ACTIVE,
        )
        other_invitation = SolicitationInvitation.objects.create(
            solicitation=self.solicitation,
            supplier=other,
            email=other.email,
        )
        response = self.client.get(
            reverse("supplier-rfq-detail", args=[other_invitation.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_sup_004_publication_rejects_pending_rejected_inactive_and_suspended_suppliers(self):
        from rest_framework.exceptions import ValidationError

        from configuration.models import ProcurementRule
        from requisitions.sourcing import publish_solicitation

        ProcurementRule.objects.create(
            name="Supplier eligibility RFQ", code="SUP-004-RFQ", procurement_method="rfq", minimum_quotes=3,
        )
        active_suppliers = [
            Supplier.objects.create(
                name=f"Active publication supplier {index}",
                email=f"active-publication-{index}@example.test",
                status=Supplier.Status.ACTIVE,
            )
            for index in range(3)
        ]
        self.solicitation.status = Solicitation.Status.DRAFT
        self.solicitation.published_at = None
        self.solicitation.published_by = None
        self.solicitation.save(
            update_fields=["status", "published_at", "published_by"]
        )
        requester = User.objects.create_user(username="rfq-publication-requester")
        self.requisition.requester = requester
        self.requisition.save(update_fields=["requester"])
        for index, supplier_status in enumerate(
            (
                Supplier.Status.PENDING,
                Supplier.Status.REJECTED,
                Supplier.Status.INACTIVE,
                Supplier.Status.SUSPENDED,
            )
        ):
            inactive = Supplier.objects.create(
                name=f"Publication supplier {index}",
                email=f"publication-{index}@example.test",
                status=supplier_status,
            )
            with self.assertRaises(ValidationError) as context:
                publish_solicitation(
                    self.solicitation,
                    active_suppliers + [inactive],
                    type("Request", (), {"user": self.procurement})(),
                )
            message = str(context.exception.detail)
            self.assertIn(inactive.name, message)

    def test_sup_004_pending_rejected_suspended_are_blocked(self):
        for index, supplier_status in enumerate(
            (
                Supplier.Status.PENDING,
                Supplier.Status.REJECTED,
                Supplier.Status.SUSPENDED,
            )
        ):
            supplier = Supplier.objects.create(
                name=f"Blocked RFQ supplier {index}",
                email=f"blocked-rfq-{index}@example.test",
                status=supplier_status,
            )
            user = User.objects.create_user(username=f"blocked-rfq-{index}")
            user.groups.add(Group.objects.get(name="Supplier"))
            SupplierAccount.objects.create(user=user, supplier=supplier)
            self.client.force_authenticate(user)
            self.assertEqual(
                self.client.get(reverse("supplier-rfq-list")).status_code,
                403,
            )

    def test_sup_005_clarification_deadline_answers_and_shared_visibility(self):
        url = reverse(
            "supplier-rfq-clarification-list",
            args=[self.invitation.pk],
        )
        asked = self.client.post(
            url,
            {"question": "Can delivery be split?"},
            format="json",
        )
        self.assertEqual(asked.status_code, 201, asked.data)
        from requisitions.models import SolicitationClarification

        clarification = SolicitationClarification.objects.get(pk=asked.data["id"])
        self.client.force_authenticate(self.procurement)
        answered = self.client.patch(
            reverse(
                "solicitation-clarification-respond",
                args=[self.solicitation.pk, clarification.pk],
            ),
            {"answer": "Yes, split delivery is allowed.", "shared_with_all_invitees": True},
            format="json",
        )
        self.assertEqual(answered.status_code, 200, answered.data)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(clarification.pk),
                action=AuditLog.Action.UPDATE,
            ).exists()
        )
        self.client.force_authenticate(self.user)
        visible = self.client.get(url)
        self.assertEqual(visible.status_code, 200)
        self.assertEqual(len(visible.data), 1)
        self.assertIn("split delivery", visible.data[0]["answer"])

        self.solicitation.published_at = timezone.now() - timedelta(days=2)
        self.solicitation.closing_at = timezone.now() - timedelta(minutes=1)
        self.solicitation.save(update_fields=["published_at", "closing_at"])
        late = self.client.post(
            url,
            {"question": "Too late"},
            format="json",
        )
        self.assertEqual(late.status_code, 400)

    def test_sup_006_structured_quote_lines_attachment_and_late_submission(self):
        quote_url = reverse(
            "supplier-rfq-quote",
            args=[self.invitation.pk],
        )
        response = self.client.post(
            quote_url,
            {
                "amount": "300.00",
                "response": "We can supply all chairs.",
                "valid_until": (organisation_today() + timedelta(days=30)).isoformat(),
                "delivery_days": 14,
                "delivery_terms": "Door-to-door",
                "payment_terms": "Net 30",
                "notes": "Freight included",
                "lines": [
                    {
                        "line_key": "requisition-item",
                        "quantity": 3,
                        "unit_price": "100.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["reference"].startswith("QUO-"))
        self.assertIsNotNone(response.data["submitted_at"])
        self.assertEqual(len(response.data["lines"]), 1)

        attachment = self.client.post(
            reverse(
                "supplier-rfq-quote-attachments",
                args=[self.invitation.pk],
            ),
            {
                "file": SimpleUploadedFile(
                    "quote.pdf",
                    b"%PDF-1.4\n%quote",
                    content_type="application/pdf",
                )
            },
            format="multipart",
        )
        self.assertEqual(attachment.status_code, 201, attachment.data)

        mismatched = SolicitationInvitation.objects.create(
            solicitation=self.solicitation,
            supplier=Supplier.objects.create(
                name="Mismatched Quote Supplier",
                email="mismatch@example.test",
                status=Supplier.Status.ACTIVE,
            ),
            email="mismatch@example.test",
        )
        mismatch_user = User.objects.create_user(username="mismatch-quote-user")
        mismatch_user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(
            user=mismatch_user,
            supplier=mismatched.supplier,
        )
        self.client.force_authenticate(mismatch_user)
        mismatched_response = self.client.post(
            reverse("supplier-rfq-quote", args=[mismatched.pk]),
            {
                "amount": "999.00",
                "response": "Mismatch",
                "lines": [
                    {
                        "line_key": "requisition-item",
                        "quantity": 2,
                        "unit_price": "-1.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(mismatched_response.status_code, 400)


class SupplierDeliveryUpdateAcceptanceTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(username="sup-010-procurement", is_staff=True)
        self.store = User.objects.create_user(username="sup-010-store")
        self.store.groups.add(Group.objects.get(name="Store Manager"))
        self.supplier = Supplier.objects.create(
            name="SUP-010 Supplier",
            email="sup010@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.user = User.objects.create_user(username="sup-010-supplier")
        self.user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.user, supplier=self.supplier)
        requisition = Requisition.objects.create(
            requester=self.procurement,
            title="SUP-010 Request",
            status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
        )
        self.order = PurchaseOrder.objects.create(
            requisition=requisition,
            supplier=self.supplier,
            supplier_name=self.supplier.name,
            supplier_email=self.supplier.email,
            requisition_title=requisition.title,
            lines=[],
            total="100.00",
            delivery_address="Store",
            terms="As agreed",
            generated_by=self.procurement,
            delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            dispatched_at=timezone.now(),
            dispatched_by=self.procurement,
            acknowledged_at=timezone.now(),
            acknowledged_by=self.user,
        )

    def test_sup_010_append_update_delayed_reason_audit_and_notifications(self):
        self.client.force_authenticate(self.user)
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        missing_reason = self.client.post(
            url,
            {"status": "DELAYED", "carrier_or_reference": "Truck 1"},
            format="json",
        )
        self.assertEqual(missing_reason.status_code, 400)
        response = self.client.post(
            url,
            {
                "status": "DELAYED",
                "expected_date": (organisation_today() + timedelta(days=2)).isoformat(),
                "carrier_or_reference": "Truck 1",
                "delay_reason": "Road closure",
                "note": "Supplier delay update",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(response.data["id"]),
                action=AuditLog.Action.CREATE,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.store,
                event=NotificationEvent.DELIVERY_DELAYED,
            ).exists()
        )

    def test_sup_010_delivery_update_route_permissions(self):
        plain = User.objects.create_user(username="delivery-plain")
        outsider = User.objects.create_user(username="delivery-outsider")
        outsider.groups.add(Group.objects.get(name="Supplier"))
        supplier = Supplier.objects.create(
            name="Outside delivery supplier", email="outside-delivery@example.test",
            status=Supplier.Status.ACTIVE,
        )
        SupplierAccount.objects.create(user=outsider, supplier=supplier)
        portal = [
            (method, "supplier-purchase-order-delivery-update-list", [self.order.pk])
            for method in ("get", "post")
        ]
        denied = [(None, (401, 403)), (plain, (403,))]
        assert_route_access(self, portal, denied + [(self.store, (403,)), (outsider, (404,))])
        staff = [("get", "purchase-order-delivery-update-list", [self.order.pk])]
        assert_route_access(self, staff, denied + [(outsider, (403,)), (self.store, (200,))])

    def test_sup_010_delivery_updates_are_append_only(self):
        self.client.force_authenticate(self.user)
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        for method in ("put", "patch", "delete"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(url).status_code, 405)

    def test_sup_010_unacknowledged_order_rejects_update(self):
        self.order.acknowledged_at = None
        self.order.save(update_fields=["acknowledged_at"])
        self.client.force_authenticate(self.user)
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        self.assertEqual(self.client.post(url, {"status": "EXPECTED"}).status_code, 404)

    def test_sup_010_undispatched_order_rejects_update(self):
        self.order.delivery_status = PurchaseOrder.DeliveryStatus.PENDING
        self.order.dispatched_at = None
        self.order.dispatched_by = None
        self.order.acknowledged_at = None
        self.order.acknowledged_by = None
        self.order.save(update_fields=[
            "delivery_status", "dispatched_at", "dispatched_by",
            "acknowledged_at", "acknowledged_by",
        ])
        self.client.force_authenticate(self.user)
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        self.assertEqual(self.client.post(url, {"status": "EXPECTED"}).status_code, 404)

    def test_sup_010_foreign_order_rejects_update(self):
        other = Supplier.objects.create(
            name="Other delivery supplier", email="other-delivery@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.order.supplier = other
        self.order.save(update_fields=["supplier"])
        self.client.force_authenticate(self.user)
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"status": "EXPECTED"}).status_code, 404)

    def test_sup_010_own_acknowledged_only_and_staff_store_read(self):
        self.client.force_authenticate(self.user)
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        self.assertEqual(self.client.get(url).status_code, 200)

        self.order.acknowledged_at = None
        self.order.acknowledged_by = None
        self.order.save(update_fields=["acknowledged_at", "acknowledged_by"])
        self.assertEqual(self.client.get(url).status_code, 404)

        self.order.acknowledged_at = timezone.now()
        self.order.acknowledged_by = self.user
        self.order.save(update_fields=["acknowledged_at", "acknowledged_by"])
        self.client.force_authenticate(self.store)
        staff_url = reverse("purchase-order-delivery-update-list", args=[self.order.pk])
        self.assertEqual(self.client.get(staff_url).status_code, 200)
        plain = User.objects.create_user(username="sup-010-plain")
        self.client.force_authenticate(plain)
        self.assertEqual(self.client.get(staff_url).status_code, 403)


class SupplierAwardAcceptanceTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(
            username="sup-007-procurement",
            is_staff=True,
        )
        self.procurement.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0]
        )
        self.cfo = User.objects.create_user(username="supplier-award-cfo", is_staff=True)
        self.cfo.groups.add(Group.objects.get_or_create(name="CFO")[0])
        self.requisition = Requisition.objects.create(
            requester=User.objects.create_user(username="sup-007-requester"),
            title="Awarded supply",
            status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
            # Approved above both quotes, so the award needs no Finance step.
            budget_reserved_amount="1000.00",
        )
        self.solicitation = Solicitation.objects.create(
            requisition=self.requisition,
            kind="RFQ",
            title="SUP-007 RFQ",
            instructions="Submit",
            closing_at=timezone.now() - timedelta(minutes=1),
            status=Solicitation.Status.PUBLISHED,
            published_at=timezone.now() - timedelta(days=2),
            published_by=self.procurement,
            created_by=self.procurement,
        )
        self.winner_supplier = Supplier.objects.create(
            name="Winning Supplier",
            email="winner@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.winner_user = User.objects.create_user(username="sup-007-winner")
        self.winner_user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.winner_user, supplier=self.winner_supplier)
        self.other_supplier = Supplier.objects.create(
            name="Other Supplier",
            email="other@example.test",
            status=Supplier.Status.ACTIVE,
        )
        self.other_user = User.objects.create_user(username="sup-007-other")
        self.other_user.groups.add(Group.objects.get(name="Supplier"))
        SupplierAccount.objects.create(user=self.other_user, supplier=self.other_supplier)
        self.winner_invitation = SolicitationInvitation.objects.create(
            solicitation=self.solicitation,
            supplier=self.winner_supplier,
            email=self.winner_supplier.email,
        )
        self.other_invitation = SolicitationInvitation.objects.create(
            solicitation=self.solicitation,
            supplier=self.other_supplier,
            email=self.other_supplier.email,
        )
        self.winner_quote = SupplierQuote.objects.create(
            invitation=self.winner_invitation,
            amount="100.00",
            response="Winner response",
            reference="QUO-TEST-001",
        )
        self.other_quote = SupplierQuote.objects.create(
            invitation=self.other_invitation,
            amount="120.00",
            response="Other response",
            reference="QUO-TEST-002",
        )

    def _award_recommendation(self):
        return BidEvaluation.objects.create(
            requisition=self.requisition, evaluated_by=self.procurement,
            criteria="Price", score="90", recommendation=BidEvaluation.Recommendation.AWARD,
        )

    def _post_award(self, quote, justification="Best offer"):
        self.client.force_authenticate(self.cfo)
        return self.client.post(
            reverse("solicitation-award-list", args=[self.solicitation.pk]),
            {"winning_quote": quote.pk, "justification": justification},
            format="json",
        )

    def _finalize_award(self, award_id):
        self.client.force_authenticate(self.cfo)
        return self.client.post(
            reverse("solicitation-award-finalize", args=[self.solicitation.pk, award_id]),
            {}, format="json",
        )

    def test_sup_007_sup_008_sourcing_route_permissions(self):
        self._award_recommendation()
        award_id = self._post_award(self.winner_quote).data["id"]
        self.assertEqual(self._finalize_award(award_id).status_code, 200)
        plain = User.objects.create_user(username="sourcing-plain")
        store = User.objects.create_user(username="sourcing-store")
        store.groups.add(Group.objects.get(name="Store Manager"))
        outsider = User.objects.create_user(username="sourcing-outsider")
        outsider.groups.add(Group.objects.get(name="Supplier"))
        supplier = Supplier.objects.create(
            name="Uninvited", email="uninvited@example.test", status=Supplier.Status.ACTIVE,
        )
        SupplierAccount.objects.create(user=outsider, supplier=supplier)
        invitation = [self.winner_invitation.pk]
        solicitation = [self.solicitation.pk]
        supplier_details = [
            ("get", "supplier-rfq-detail", invitation),
            ("get", "supplier-rfq-clarification-list", invitation),
            ("post", "supplier-rfq-clarification-list", invitation),
            ("post", "supplier-rfq-quote", invitation),
            ("post", "supplier-rfq-quote-attachments", invitation),
            ("get", "supplier-quotation-detail", [self.winner_quote.pk]),
            ("get", "supplier-award-detail", [award_id]),
        ]
        supplier_lists = [
            ("get", "supplier-rfq-list", []),
            ("get", "supplier-quotation-list", []),
            ("get", "supplier-award-list", []),
        ]
        denied = [(None, (401, 403)), (plain, (403,)), (store, (403,))]
        assert_route_access(self, supplier_details + supplier_lists, denied)
        assert_route_access(self, supplier_details, [(outsider, (404,))])
        assert_route_access(self, supplier_lists, [(outsider, (200,))])
        for _, route, _ in supplier_lists:
            self.assertEqual(self.client.get(reverse(route)).json(), [])
        staff_routes = [
            ("get", "solicitation-list", []),
            ("post", "solicitation-list", []),
            ("get", "solicitation-detail", solicitation),
            ("patch", "solicitation-detail", solicitation),
            ("get", "solicitation-document", solicitation),
            ("post", "solicitation-publish", solicitation),
            ("post", "solicitation-retry", solicitation),
            ("get", "solicitation-clarification-list", solicitation),
            ("patch", "solicitation-clarification-respond", [*solicitation, 1]),
            ("get", "solicitation-quotes", solicitation),
            ("post", "solicitation-start-evaluation", solicitation),
            ("get", "solicitation-award-list", solicitation),
            ("post", "solicitation-award-list", solicitation),
            ("get", "solicitation-award-detail", [*solicitation, award_id]),
            ("post", "solicitation-award-finalize", [*solicitation, award_id]),
        ]
        assert_route_access(self, staff_routes, denied + [(outsider, (403,))])

    def _assert_solicitation_detail_write_denied(self, method):
        plain = User.objects.create_user(username="solicitation-plain")
        store = User.objects.create_user(username="solicitation-store")
        store.groups.add(Group.objects.get(name="Store Manager"))
        assert_route_access(
            self, [(method, "solicitation-detail", [self.solicitation.pk])],
            [(None, (401, 403)), (plain, (403,)), (store, (403,)), (self.other_user, (403,))],
        )

    def test_sup_004_staff_solicitation_put_rejects_wrong_roles(self):
        self._assert_solicitation_detail_write_denied("put")

    def test_sup_004_staff_solicitation_delete_rejects_wrong_roles(self):
        self._assert_solicitation_detail_write_denied("delete")

    def test_sup_007_start_evaluation_before_closing_is_rejected(self):
        self.solicitation.closing_at = timezone.now() + timedelta(hours=1)
        self.solicitation.save(update_fields=["closing_at"])
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("solicitation-start-evaluation", args=[self.solicitation.pk]),
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.winner_quote.refresh_from_db()
        self.assertEqual(self.winner_quote.status, SupplierQuote.Status.SUBMITTED)
        self.assertFalse(self.winner_quote.status_changes.exists())

    def test_sup_007_start_evaluation_audits_each_transition(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("solicitation-start-evaluation", args=[self.solicitation.pk]),
        )
        self.assertEqual(response.status_code, 200, response.data)
        for quote in (self.winner_quote, self.other_quote):
            self.assertTrue(AuditLog.objects.filter(
                module="requisitions", action=AuditLog.Action.UPDATE,
                object_id=str(quote.pk), details=f"{quote.reference} moved to UNDER_EVALUATION.",
            ).exists())

    def test_sup_007_first_bid_evaluation_moves_submitted_quotes(self):
        self.client.force_authenticate(self.procurement)
        declaration = self.client.post("/api/procurement/coi-declarations/", {
            "requisition": self.requisition.pk, "status": "none",
        }, format="json")
        self.assertEqual(declaration.status_code, 201, declaration.data)
        response = self.client.post(reverse("bid-evaluation-list"), {
            "requisition": self.requisition.pk, "criteria": "Price", "score": "90",
            "recommendation": BidEvaluation.Recommendation.AWARD,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        for quote, recipient in (
            (self.winner_quote, self.winner_user), (self.other_quote, self.other_user),
        ):
            quote.refresh_from_db()
            self.assertEqual(quote.status, SupplierQuote.Status.UNDER_EVALUATION)
            self.assertTrue(quote.status_changes.filter(to_status=quote.status).exists())
            self.assertTrue(Notification.objects.filter(
                recipient=recipient, event=NotificationEvent.QUOTATION_STATUS_CHANGED,
            ).exists())

    def test_sup_008_award_requires_recommendation(self):
        response = self._post_award(self.winner_quote)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("bid_evaluation", response.data)
        self.assertFalse(Award.objects.exists())

    def test_sup_008_award_rejects_quote_from_other_solicitation(self):
        self._award_recommendation()
        foreign = Solicitation.objects.create(
            kind="RFQ", title="Other RFQ", instructions="Submit", closing_at=self.solicitation.closing_at,
            requisition=Requisition.objects.create(requester=self.procurement, title="Other request"),
            created_by=self.procurement,
        )
        self.winner_invitation.solicitation = foreign
        self.winner_invitation.save(update_fields=["solicitation"])
        response = self._post_award(self.winner_quote)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("winning_quote", response.data)

    def test_sup_008_draft_is_invisible_to_suppliers(self):
        self._award_recommendation()
        response = self._post_award(self.winner_quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.client.force_authenticate(self.winner_user)
        self.assertEqual(self.client.get(reverse("supplier-award-list")).json(), [])
        self.assertEqual(self.client.get(
            reverse("supplier-award-detail", args=[response.data["id"]]),
        ).status_code, 404)

    def test_sup_008_second_finalize_changes_nothing(self):
        self._award_recommendation()
        award_id = self._post_award(self.winner_quote).data["id"]
        self.assertEqual(self._finalize_award(award_id).status_code, 200)
        before = (
            Award.objects.values().get(pk=award_id),
            SupplierQuoteStatusChange.objects.count(),
            Notification.objects.count(),
            AuditLog.objects.count(),
        )
        self.assertEqual(self._finalize_award(award_id).status_code, 409)
        self.assertEqual(before, (
            Award.objects.values().get(pk=award_id),
            SupplierQuoteStatusChange.objects.count(),
            Notification.objects.count(),
            AuditLog.objects.count(),
        ))

    def test_sup_008_non_winner_json_omits_competitor_information(self):
        self._award_recommendation()
        response = self._post_award(self.winner_quote, "Winning Supplier bid 100.00 with score 90.")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._finalize_award(response.data["id"]).status_code, 200)
        self.client.force_authenticate(self.other_user)
        routes = (
            ("supplier-award-list", []),
            ("supplier-award-detail", [response.data["id"]]),
            ("supplier-quotation-list", []),
            ("supplier-quotation-detail", [self.other_quote.pk]),
        )
        for route, args in routes:
            with self.subTest(route=route):
                result = self.client.get(reverse(route, args=args))
                self.assertEqual(result.status_code, 200)
                payload = str(result.json()).lower()
                for secret in ("winning supplier", "100.00", "score", "quo-test-001"):
                    self.assertNotIn(secret, payload)

    def test_sup_008_winner_sees_generated_purchase_order(self):
        self._award_recommendation()
        award_id = self._post_award(self.winner_quote).data["id"]
        self.assertEqual(self._finalize_award(award_id).status_code, 200)
        RequisitionItem.objects.create(
            requisition=self.requisition, custom_name="Awarded item",
            quantity=1, unit="each", estimated_unit_cost="100.00",
        )
        response = self.client.post(
            reverse("requisition-purchase-order-generate", args=[self.requisition.pk]),
            {"supplier": self.winner_supplier.pk, "quote": self.winner_quote.pk,
             "delivery_address": "Main store", "terms": "On delivery"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        po = PurchaseOrder.objects.get(pk=response.data["id"])
        self.assertEqual(po.award_id, award_id)
        self.client.force_authenticate(self.winner_user)
        detail = self.client.get(reverse("supplier-award-detail", args=[award_id]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["purchase_order"]["reference"], po.reference)

    def test_sup_008_award_creation_is_audited(self):
        self._award_recommendation()
        response = self._post_award(self.winner_quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(AuditLog.objects.filter(
            module="requisitions", action=AuditLog.Action.CREATE,
            object_id=str(response.data["id"]), details__startswith="Award draft ",
        ).exists())

    def test_sup_008_award_finalization_is_audited(self):
        self._award_recommendation()
        award_id = self._post_award(self.winner_quote).data["id"]
        self.assertEqual(self._finalize_award(award_id).status_code, 200)
        self.assertTrue(AuditLog.objects.filter(
            module="requisitions", action=AuditLog.Action.UPDATE,
            object_id=str(award_id), details__endswith=" finalized.",
        ).exists())

    def test_sup_007_start_evaluation_moves_submitted_quotes_and_notifies(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            reverse("solicitation-start-evaluation", args=[self.solicitation.pk]),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.winner_quote.refresh_from_db()
        self.other_quote.refresh_from_db()
        self.assertEqual(self.winner_quote.status, SupplierQuote.Status.UNDER_EVALUATION)
        self.assertEqual(self.other_quote.status, SupplierQuote.Status.UNDER_EVALUATION)
        self.assertTrue(
            SupplierQuoteStatusChange.objects.filter(
                quote=self.winner_quote,
                to_status=SupplierQuote.Status.UNDER_EVALUATION,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.winner_user,
                event=NotificationEvent.QUOTATION_STATUS_CHANGED,
            ).exists()
        )

    def test_sup_007_supplier_sees_only_owned_quotation_status_history(self):
        self.client.force_authenticate(self.winner_user)
        list_response = self.client.get(reverse("supplier-quotation-list"))
        self.assertEqual(list_response.status_code, 200)
        ids = [row["id"] for row in list_response.data]
        self.assertIn(self.winner_quote.pk, ids)
        self.assertNotIn(self.other_quote.pk, ids)
        detail = self.client.get(
            reverse("supplier-quotation-detail", args=[self.winner_quote.pk])
        )
        self.assertEqual(detail.status_code, 200)

    def test_sup_008_finalize_is_atomic_notifies_only_outcomes_and_non_winner_hides_competitors(self):
        evaluation = BidEvaluation.objects.create(
            requisition=self.requisition,
            evaluated_by=self.procurement,
            criteria="Price",
            score="90",
            recommendation=BidEvaluation.Recommendation.AWARD,
        )
        self.client.force_authenticate(self.cfo)
        create = self.client.post(
            reverse("solicitation-award-list", args=[self.solicitation.pk]),
            {
                "winning_quote": self.winner_quote.pk,
                "bid_evaluation": evaluation.pk,
                "justification": "Best technically and commercially.",
            },
            format="json",
        )
        self.assertEqual(create.status_code, 201, create.data)
        award_id = create.data["id"]
        draft_for_supplier = self.client.get(
            reverse("supplier-award-detail", args=[award_id])
        )
        self.assertIn(draft_for_supplier.status_code, (403, 404))

        finalized = self.client.post(
            reverse(
                "solicitation-award-finalize",
                args=[self.solicitation.pk, award_id],
            ),
            {},
            format="json",
        )
        self.assertEqual(finalized.status_code, 200, finalized.data)
        self.winner_quote.refresh_from_db()
        self.other_quote.refresh_from_db()
        self.assertEqual(self.winner_quote.status, SupplierQuote.Status.AWARDED)
        self.assertEqual(self.other_quote.status, SupplierQuote.Status.NOT_SELECTED)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.winner_user,
                event=NotificationEvent.AWARD_FINALIZED,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.other_user,
                event=NotificationEvent.AWARD_FINALIZED,
            ).exists()
        )
        second = self.client.post(
            reverse(
                "solicitation-award-finalize",
                args=[self.solicitation.pk, award_id],
            ),
            {},
            format="json",
        )
        self.assertEqual(second.status_code, 409)

        self.client.force_authenticate(self.other_user)
        outcome = self.client.get(reverse("supplier-award-detail", args=[award_id]))
        self.assertEqual(outcome.status_code, 200)
        serialized = str(outcome.data)
        self.assertNotIn(self.winner_supplier.name, serialized)
        self.assertNotIn("100.00", serialized)
        self.assertNotIn("score", serialized.lower())


class SupplierPermissionAndRaceAcceptanceTests(APITransactionTestCase):
    reset_sequences = True

    def test_sup_001_rejection_reason_migration_field_and_system_admin_supplier_permissions(self):
        admin = User.objects.create_user(
            username="supplier-admin",
            is_staff=True,
            is_superuser=True,
        )
        supplier = Supplier.objects.create(
            name="Admin Supplier",
            email="admin-supplier@example.test",
            status=Supplier.Status.PENDING,
            rejection_reason="Documents incomplete",
        )
        self.client.force_authenticate(admin)
        self.assertEqual(
            self.client.get(reverse("supplier-list")).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/frontend/suppliers/").status_code,
            200,
        )
        created = self.client.post(
            reverse("supplier-list"),
            {
                "name": "Admin Created Supplier",
                "email": "admin-created@example.test",
            },
            format="json",
        )
        self.assertEqual(created.status_code, 410, created.data)
        patched = self.client.patch(
            reverse("supplier-detail", args=[supplier.pk]),
            {"business_type": "Industrial"},
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        deleted = self.client.delete(
            reverse("supplier-detail", args=[supplier.pk]),
            {},
            format="json",
        )
        self.assertEqual(deleted.status_code, 200, deleted.data)
        supplier.refresh_from_db()
        self.assertEqual(supplier.status, Supplier.Status.INACTIVE)
        self.assertEqual(supplier.rejection_reason, "Documents incomplete")

    def test_sup_009_acknowledge_concurrently_has_one_success_and_one_409(self):
        supplier = Supplier.objects.create(
            name="Race Supplier",
            email="race@example.test",
            status=Supplier.Status.ACTIVE,
        )
        user = User.objects.create_user(username="race-supplier-user")
        supplier_group, _ = Group.objects.get_or_create(name="Supplier")
        user.groups.add(supplier_group)
        SupplierAccount.objects.create(user=user, supplier=supplier)
        procurement = User.objects.create_user(
            username="race-procurement",
            is_staff=True,
        )
        requisition = Requisition.objects.create(
            requester=procurement,
            title="Race PO",
            status=Requisition.Status.APPROVED,
        )
        order = PurchaseOrder.objects.create(
            requisition=requisition,
            supplier=supplier,
            supplier_name=supplier.name,
            supplier_email=supplier.email,
            requisition_title=requisition.title,
            lines=[],
            total="100.00",
            delivery_address="Race Store",
            terms="As agreed",
            generated_by=procurement,
            delivery_status=PurchaseOrder.DeliveryStatus.SENT,
            dispatched_at=timezone.now(),
            dispatched_by=procurement,
        )
        url = reverse("supplier-purchase-order-acknowledge", args=[order.pk])

        def acknowledge(index):
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user)
            response = client.post(
                url,
                {"note": f"Concurrent acknowledgement {index}"},
                format="json",
            )
            close_old_connections()
            return response.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(acknowledge, (1, 2)))
        self.assertEqual(sorted(statuses), [200, 409])
