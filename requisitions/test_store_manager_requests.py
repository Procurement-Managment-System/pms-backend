"""P3: Store Managers create and track their own purchase requests."""

from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from departments.models import DepartmentMembership
from requisitions.models import Requisition, RequisitionAttachment
from suppliers.models import Supplier, SupplierAccount

from .tests import MY_BASE, MyRequisitionTestBase, make_user


def store_manager(name):
    user = make_user(name)
    user.groups.add(Group.objects.get_or_create(name="Store Manager")[0])
    return user


class P3StoreManagerRequesterTests(MyRequisitionTestBase):
    def setUp(self):
        super().setUp()
        ApprovalLevel.objects.all().delete()
        self.level = ApprovalLevel.objects.create(name="Budget Holder", order=1, role="Budget Holder")
        self.manager = store_manager("p3-store-manager")
        # The requester's department comes from their organisation assignment.
        DepartmentMembership.objects.create(user=self.manager, department=self.department, is_active=True)
        self.client.force_authenticate(self.manager)

    def create_draft(self):
        response = self.client.post(MY_BASE, self.payload(title="Shelving for the store"), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["requester"], self.manager.id)
        return response.data["id"]

    def test_p3_store_manager_runs_the_whole_requester_flow(self):
        request_id = self.create_draft()
        self.assertTrue(AuditLog.objects.filter(actor=self.manager, object_id=str(request_id)).exists())

        edited = self.client.patch(f"{MY_BASE}{request_id}/", {"title": "Steel shelving"}, format="json")
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data["title"], "Steel shelving")

        upload = self.client.post(
            f"{MY_BASE}{request_id}/attachments/",
            {"file": SimpleUploadedFile("quote.pdf", b"%PDF-1.4 p3", content_type="application/pdf")},
            format="multipart",
        )
        self.assertEqual(upload.status_code, 201, upload.data)
        attachment_id = upload.data["id"]
        download = self.client.get(reverse(
            "requisition-attachment-download", kwargs={"pk": request_id, "attachment_id": attachment_id},
        ))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), b"%PDF-1.4 p3")
        removed = self.client.delete(f"{MY_BASE}{request_id}/attachments/{attachment_id}/")
        self.assertEqual(removed.status_code, 204)
        self.assertFalse(RequisitionAttachment.objects.filter(pk=attachment_id).exists())

        submitted = self.client.post(f"{MY_BASE}{request_id}/submit/")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(submitted.data["status"], "SUBMITTED")
        self.assertEqual(submitted.data["current_level"], self.level.id)

        listing = self.client.get(MY_BASE)
        rows = listing.data["results"] if isinstance(listing.data, dict) else listing.data
        self.assertEqual([row["id"] for row in rows], [request_id])

        tracking = self.client.get(reverse("requisition-tracking", args=[request_id]))
        self.assertEqual(tracking.status_code, 200, tracking.data)
        self.assertEqual(tracking.data["status"], "SUBMITTED")
        history = self.client.get(reverse("requisition-approval-history", args=[request_id]))
        self.assertEqual(history.status_code, 200, history.data)

    def test_p3_store_manager_gets_404_for_another_users_request(self):
        others = [
            self.make_request(user=self.other_user),
            self.make_request(user=self.other_user, request_status=Requisition.Status.SUBMITTED),
        ]
        attachment = RequisitionAttachment.objects.create(
            requisition=others[1], file=SimpleUploadedFile("x.pdf", b"%PDF other"), original_name="x.pdf",
            uploaded_by=self.other_user,
        )
        for requisition in others:
            with self.subTest(status=requisition.status):
                self.assertEqual(self.client.get(f"{MY_BASE}{requisition.id}/").status_code, 404)
                self.assertEqual(self.client.get(reverse("requisition-tracking", args=[requisition.id])).status_code, 404)
                self.assertEqual(self.client.get(reverse("requisition-approval-history", args=[requisition.id])).status_code, 404)
        for name in ("requisition-attachment-file", "requisition-attachment-download"):
            with self.subTest(route=name):
                url = reverse(name, kwargs={"pk": others[1].id, "attachment_id": attachment.id})
                self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(f"{MY_BASE}{others[0].id}/submit/").status_code, 404)

    def test_p3_store_manager_stays_denied_everywhere_else(self):
        submitted = self.make_request(user=self.other_user, request_status=Requisition.Status.SUBMITTED)
        mine = self.make_request(user=self.manager, request_status=Requisition.Status.SUBMITTED)
        denied = [
            ("get", "/api/requisitions/"),
            ("get", f"/api/requisitions/{mine.id}/"),
            ("get", "/api/requisitions/review/"),
            ("post", f"/api/requisitions/{submitted.id}/approve/"),
            ("post", f"/api/requisitions/{submitted.id}/return/"),
            ("post", f"/api/requisitions/{submitted.id}/reject/"),
            ("get", "/api/finance/review/"),
            ("get", "/api/requisitions/budget/"),
            ("get", "/api/requisitions/solicitations/"),
            ("get", "/api/reports/"),
            ("get", "/api/audit-logs/"),
            ("get", "/api/users/"),
            ("get", "/api/roles/"),
            ("get", "/api/requisition-lookups/people/"),
        ]
        for method, url in denied:
            with self.subTest(url=url, method=method):
                response = getattr(self.client, method)(url, {}, format="json")
                self.assertEqual(response.status_code, 403, (url, response.status_code))

    def test_p3_store_manager_gets_the_form_lookups(self):
        for kind in ("requester", "schools", "departments", "cost-centers"):
            with self.subTest(kind=kind):
                self.assertEqual(self.client.get(f"/api/requisition-lookups/{kind}/").status_code, 200)
        self.assertEqual(self.client.get("/api/requisition-lookups/people/").status_code, 403)
        self.assertEqual(self.client.get("/api/frontend/catalogue/").status_code, 200)

    def test_p3_suppliers_stay_denied_on_requester_routes(self):
        supplier = Supplier.objects.create(name="P3 Supplier", email="p3@example.test", status=Supplier.Status.ACTIVE)
        user = make_user("p3-supplier")
        user.groups.add(Group.objects.get_or_create(name="Supplier")[0])
        SupplierAccount.objects.create(user=user, supplier=supplier)
        own = self.make_request(user=user)
        self.client.force_authenticate(user)
        for method, url in (
            ("get", MY_BASE), ("post", MY_BASE), ("get", f"{MY_BASE}{own.id}/"), ("post", f"{MY_BASE}{own.id}/submit/"),
            ("get", f"{MY_BASE}{own.id}/attachments/"), ("get", reverse("requisition-tracking", args=[own.id])),
            ("get", reverse("requisition-approval-history", args=[own.id])),
            ("get", "/api/requisition-lookups/requester/"), ("get", "/api/requisition-lookups/people/"),
        ):
            with self.subTest(url=url, method=method):
                self.assertEqual(getattr(self.client, method)(url, {}, format="json").status_code, 403)

    def test_p3_anonymous_users_are_denied(self):
        self.client.force_authenticate(None)
        for url in (MY_BASE, "/api/requisition-lookups/requester/"):
            with self.subTest(url=url):
                self.assertIn(self.client.get(url).status_code, (401, 403))
