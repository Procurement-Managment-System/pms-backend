"""Tests for audit-log access, filtering, and read-only behavior."""
from core.testing import requires_auth


from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from .models import AuditException, AuditLog

User = get_user_model()


def _make_user(username, staff=False, procurement_group=False):
    user = User.objects.create_user(username=username, password="pass12345", is_staff=staff)
    if procurement_group:
        from django.contrib.auth.models import Group

        group, _ = Group.objects.get_or_create(name="Procurement Officer")
        user.groups.add(group)
    return user


class AuditLogAPITests(APITestCase):
    def setUp(self):
        self.admin = _make_user("audit-admin", staff=True)
        self.user = _make_user("audit-user")
        self.procurement_officer = _make_user("procurement-officer", procurement_group=True)
        self.auditor = _make_user("auditor-user")
        from django.contrib.auth.models import Group
        auditor_group, _ = Group.objects.get_or_create(name="Auditor")
        self.auditor.groups.add(auditor_group)
        AuditLog.objects.create(actor=self.admin, module="configuration", action="create", details="created setting")
        AuditLog.objects.create(actor=self.admin, module="departments", action="update", details="changed department")
        AuditLog.objects.create(actor=self.admin, module="requisitions", action="approve", details="approved requisition")
        AuditLog.objects.create(actor=self.admin, module="suppliers", action="create", details="created supplier")
        AuditLog.objects.create(actor=self.admin, module="finance", action="update", details="finance review")

    @requires_auth
    def test_procurement_access_required_for_audit_logs(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @requires_auth
    def test_procurement_officer_can_list_procurement_audit_logs(self):
        self.client.force_authenticate(self.procurement_officer)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in response.data["results"]}
        self.assertTrue(modules)
        self.assertTrue(modules <= {"requisitions", "suppliers", "deliveries", "reports"})

    @requires_auth
    def test_procurement_officer_does_not_see_non_procurement_modules(self):
        self.client.force_authenticate(self.procurement_officer)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in response.data["results"]}
        self.assertNotIn("configuration", modules)
        self.assertNotIn("departments", modules)

    @requires_auth
    def test_admin_sees_all_audit_modules(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/audit-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in response.data["results"]}
        self.assertIn("configuration", modules)
        self.assertIn("departments", modules)
        self.assertIn("requisitions", modules)

    def test_admin_can_filter_audit_logs_by_module(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/audit-logs/?module=configuration")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["module"], "configuration")

    def test_audit_logs_are_read_only(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post("/api/audit-logs/", {"module": "fake"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    @requires_auth
    def test_auditor_can_view_procurement_and_finance_audit_logs_read_only(self):
        self.client.force_authenticate(self.auditor)
        procurement = self.client.get("/api/audit-logs/")
        finance = self.client.get("/api/finance/audit-logs/")
        overview = self.client.get("/api/audit/overview/")
        self.assertEqual(procurement.status_code, status.HTTP_200_OK)
        self.assertEqual(finance.status_code, status.HTTP_200_OK)
        self.assertEqual(overview.status_code, status.HTTP_200_OK)
        modules = {entry["module"] for entry in procurement.data["results"]}
        self.assertIn("requisitions", modules)
        self.assertIn("finance", modules)
        self.assertIn("procurement_activity", overview.data)
        self.assertIn("approvals", overview.data)
        self.assertIn("financial_records", overview.data)
        self.assertIn("exceptions", overview.data)
        self.assertIn("audit_items", overview.data)
        write = self.client.post("/api/audit-logs/", {"module": "fake"}, format="json")
        self.assertIn(write.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_405_METHOD_NOT_ALLOWED))


    @requires_auth
    def test_auditor_cannot_mutate_business_records(self):
        from requisitions.models import Requisition
        from departments.models import Department
        dept = Department.objects.create(name="Audit Dept", code="AUD", campus="Main")
        req = Requisition.objects.create(requester=self.admin, department=dept, title="Test Req", request_type=Requisition.RequestType.GOODS, status=Requisition.Status.SUBMITTED)
        self.client.force_authenticate(self.auditor)
        self.assertEqual(self.client.post("/api/requisitions/", {"title":"x"}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(f"/api/requisitions/{req.pk}/approve/", {}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(f"/api/requisitions/{req.pk}/reject/", {"reason":"x"}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(f"/api/users/{self.user.pk}/", {"first_name":"No"}, format="json").status_code, status.HTTP_403_FORBIDDEN)


    @requires_auth
    def test_auditor_read_only_access_to_domain_endpoints(self):
        self.client.force_authenticate(self.auditor)
        read_paths = [
            "/api/requisitions/",
            "/api/requisitions/review/",
            "/api/approvals/",
            "/api/contracts/",
            "/api/suppliers/",
            "/api/deliveries/",
            "/api/reports/types/",
            "/api/reports/",
        ]
        for path in read_paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertIn(response.status_code, (status.HTTP_200_OK, status.HTTP_404_NOT_FOUND))

    @requires_auth
    def test_auditor_cannot_mutate_domain_endpoints(self):
        self.client.force_authenticate(self.auditor)
        write_cases = [
            ("post", "/api/requisitions/", {"title": "x"}),
            ("post", "/api/approvals/", {}),
            ("post", "/api/contracts/", {}),
            ("post", "/api/suppliers/", {}),
            ("post", "/api/deliveries/", {}),
            ("post", "/api/reports/", {"report_type": "procurement_summary"}),
        ]
        for method, path, payload in write_cases:
            with self.subTest(path=path):
                response = getattr(self.client, method)(path, payload, format="json")
                self.assertIn(
                    response.status_code,
                    (status.HTTP_403_FORBIDDEN, status.HTTP_405_METHOD_NOT_ALLOWED, status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND),
                )

    @requires_auth
    def test_internal_auditor_role_and_new_read_routes(self):
        from django.contrib.auth.models import Group
        internal_auditor = _make_user("internal-auditor")
        group, _ = Group.objects.get_or_create(name="Internal Auditor")
        internal_auditor.groups.add(group)
        self.client.force_authenticate(internal_auditor)
        self.assertEqual(self.client.get("/api/audit/records/").status_code, status.HTTP_200_OK)
        overview = self.client.get("/api/audit/overview/?date_from=2020-01-01&date_to=2030-01-01")
        self.assertEqual(overview.status_code, status.HTTP_200_OK)
        self.assertIn("money_totals", overview.data["period_metrics"])
        self.assertIn("monthly_activity", overview.data["period_metrics"])
        self.assertEqual(self.client.get("/api/audit/records/?type=unknown").status_code, status.HTTP_400_BAD_REQUEST)

    @requires_auth
    def test_auditor_can_create_exception_and_write_is_audited(self):
        self.client.force_authenticate(self.auditor)
        response = self.client.post("/api/audit/exceptions/", {
            "record_type": "requisition", "record_id": "1", "exception_type": "budget",
            "severity": "high", "description": "Budget approval needs review.",
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(AuditException.objects.count(), 1)
        self.assertTrue(AuditLog.objects.filter(module="audit", action="create", object_id=str(response.data["id"])).exists())

    @requires_auth
    def test_auditor_can_list_and_inspect_requisition_record(self):
        from departments.models import Department
        from requisitions.models import Requisition
        department = Department.objects.create(name="Auditor Records", code="AUD-REC")
        requisition = Requisition.objects.create(
            requester=self.admin, department=department, title="Record review",
            request_type=Requisition.RequestType.GOODS,
            status=Requisition.Status.SUBMITTED,
        )
        self.client.force_authenticate(self.auditor)
        listed = self.client.get("/api/audit/records/?type=requisition")
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertEqual(listed.data["count"], 1)
        detail = self.client.get(f"/api/audit/records/requisition/{requisition.pk}/")
        self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.data)
        self.assertEqual(detail.data["id"], requisition.pk)
        self.assertIn("automatic_checks", detail.data)
        self.assertIn("amounts", detail.data)
