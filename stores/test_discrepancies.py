from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from notifications.models import Notification, NotificationEvent
from requisitions.serializers import MAX_ATTACHMENT_SIZE
from suppliers.models import Supplier, SupplierAccount

from .models import DeliveryDiscrepancy
from .test_intake import User, create_order, create_receipt, create_role_user

PNG = b"\x89PNG\r\n\x1a\nphoto"


class DeliveryDiscrepancyTests(APITestCase):
    def setUp(self):
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(PRIVATE_MEDIA_ROOT=media))
        self.manager = create_role_user("discrepancy-manager", "Store Manager")
        self.procurement = create_role_user("discrepancy-procurement", "Procurement Officer")
        self.supplier = Supplier.objects.create(name="Discrepancy supplier", email="discrepancy@example.test", status="ACTIVE")
        self.order = create_order(self.procurement, self.supplier)
        self.receipt = create_receipt(self.order, self.manager, number="GRN-1", quantities=(3,), verified=False)
        self.line = self.receipt.lines.get()
        self.url = reverse("stores-receipt-discrepancies", args=[self.receipt.pk])
        self.client.force_authenticate(self.manager)

    def report(self, **data):
        return self.client.post(self.url, {"type": "OTHER", "description": "Recorded at intake", **data}, format="json")

    def upload(self, pk, name="store photo.png", data=PNG):
        return self.client.post(reverse("stores-discrepancy-photos", args=[pk]), {
            "file": SimpleUploadedFile(name, data, content_type="text/plain"),
        }, format="multipart")

    def assert_audit(self, object_type, object_id, action):
        self.assertTrue(AuditLog.objects.filter(
            module="stores", object_type=f"stores.{object_type}", object_id=str(object_id),
            action=action, actor=self.manager,
        ).exists())

    def test_str_03_types_link_to_lines_and_notify_procurement(self):
        kinds = DeliveryDiscrepancy.Type.values
        for kind in kinds:
            with self.subTest(kind=kind):
                response = self.report(type=kind, line=self.line.pk, quantity=1)
                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(response.data["type"], kind)
                self.assertEqual(response.data["line"], self.line.pk)
                self.assertEqual(response.data["reported_by"], self.manager.pk)
                self.assert_audit("DeliveryDiscrepancy", response.data["id"], AuditLog.Action.CREATE)
        self.assertEqual(Notification.objects.filter(
            recipient=self.procurement, event=NotificationEvent.DELIVERY_DISCREPANCY,
        ).count(), len(kinds))
        self.assertFalse(Notification.objects.filter(
            recipient=self.manager, event=NotificationEvent.DELIVERY_DISCREPANCY,
        ).exists())
        self.receipt.status = "VERIFIED"
        self.receipt.save(update_fields=["status"])
        other = self.report()
        self.assertEqual(other.status_code, 201, other.data)
        self.assertIsNone(other.data["line"])
        self.assertEqual(other.data["quantity"], 0)

    def test_str_03_requires_description_and_type_specific_line_and_quantity(self):
        bad = self.report(description="  ")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("description", bad.data)
        for kind in set(DeliveryDiscrepancy.Type.values) - {"OTHER"}:
            for payload, field in (({"quantity": 1}, "line"), ({"line": self.line.pk}, "quantity")):
                with self.subTest(kind=kind, field=field):
                    response = self.report(type=kind, **payload)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(field, response.data)
        for kind in ("DAMAGED", "WRONG_ITEM"):
            response = self.report(type=kind, line=self.line.pk, quantity=4)
            self.assertEqual(response.status_code, 400)
            self.assertIn("received quantity", str(response.data["quantity"]))

    def test_str_03_rejects_line_from_another_receipt(self):
        foreign = create_receipt(self.order, self.manager, number="GRN-2", quantities=(2,), verified=False)
        response = self.report(line=foreign.lines.get().pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("belong to this receipt", str(response.data["line"]))

    def test_str_03_photo_extension_size_empty_and_signature_validation(self):
        pk = self.report().data["id"]
        for filename, payload in (
            ("photo.txt", PNG), ("photo.png", b"ordinary text"), ("photo.png", b""),
            ("photo.png", PNG + b"x" * MAX_ATTACHMENT_SIZE),
        ):
            with self.subTest(filename=filename, size=len(payload)):
                response = self.upload(pk, filename, payload)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("file", response.data)
        for name, payload in (
            ("photo.jpg", b"\xff\xd8\xffphoto"), ("photo.jpeg", b"\xff\xd8\xffphoto"),
            ("photo.webp", b"RIFF\x04\x00\x00\x00WEBPphoto"),
        ):
            self.assertEqual(self.upload(pk, name, payload).status_code, 201)

    def test_str_03_photo_limit_is_five_and_upload_is_audited(self):
        pk = self.report().data["id"]
        for _ in range(5):
            response = self.upload(pk)
            self.assertEqual(response.status_code, 201, response.data)
            self.assert_audit("DiscrepancyPhoto", response.data["id"], AuditLog.Action.CREATE)
        self.assertEqual(self.upload(pk).status_code, 400)
        self.assertEqual(len(self.client.get(self.url).data[0]["photos"]), 5)

    def test_str_03_resolve_requires_note_and_is_audited_and_repeat_conflicts(self):
        pk = self.report().data["id"]
        url = reverse("stores-discrepancy-resolve", args=[pk])
        self.assertEqual(self.client.patch(url, {"resolution_note": "  "}).status_code, 400)
        response = self.client.patch(url, {"resolution_note": "Inspected and logged"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "RESOLVED")
        self.assertEqual(response.data["resolved_by"], self.manager.pk)
        self.assertIsNotNone(response.data["resolved_at"])
        self.assert_audit("DeliveryDiscrepancy", pk, AuditLog.Action.UPDATE)
        self.assertEqual(self.client.patch(url, {"resolution_note": "Changed"}).status_code, 409)
        discrepancy = DeliveryDiscrepancy.objects.get(pk=pk)
        self.assertEqual(discrepancy.resolution_note, "Inspected and logged")
        self.assertEqual(self.upload(pk).status_code, 409)

    def test_str_03_photo_download_has_validated_headers_and_permissions(self):
        pk = self.report().data["id"]
        uploaded = self.upload(pk)
        self.assertEqual(uploaded.status_code, 201, uploaded.data)
        url = reverse("stores-discrepancy-photo-download", args=[pk, uploaded.data["id"]])
        self.assertTrue(uploaded.data["download_url"].endswith(url))
        for actor in (self.manager, self.procurement):
            self.client.force_authenticate(actor)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/png")
            self.assertEqual(response["X-Content-Type-Options"], "nosniff")
            self.assertIn("store_photo.png", response["Content-Disposition"])
            self.assertEqual(b"".join(response.streaming_content), PNG)
        other = DeliveryDiscrepancy.objects.create(receipt=self.receipt, reported_by=self.manager, type="OTHER")
        self.assertEqual(self.client.get(reverse(
            "stores-discrepancy-photo-download", args=[other.pk, uploaded.data["id"]],
        )).status_code, 404)

    def test_str_03_routes_enforce_read_and_write_roles(self):
        pk = self.report().data["id"]
        photo = self.upload(pk).data["id"]
        upload = reverse("stores-discrepancy-photos", args=[pk])
        resolve = reverse("stores-discrepancy-resolve", args=[pk])
        download = reverse("stores-discrepancy-photo-download", args=[pk, photo])
        supplier = create_role_user("discrepancy-external", "Supplier")
        SupplierAccount.objects.create(user=supplier, supplier=self.supplier)
        plain = User.objects.create_user(username="discrepancy-plain")
        for actor in (None, plain, supplier, self.procurement):
            self.client.force_authenticate(actor)
            expected = (401, 403) if actor is None else (403,)
            for method, url in (("post", self.url), ("post", upload), ("patch", resolve)):
                with self.subTest(actor=actor, method=method, url=url):
                    self.assertIn(getattr(self.client, method)(url).status_code, expected)
            for url in (self.url, download):
                with self.subTest(actor=actor, url=url):
                    result = self.client.get(url)
                    self.assertIn(result.status_code, (200,) if actor == self.procurement else expected)
                    if result.streaming:
                        self.assertEqual(b"".join(result.streaming_content), PNG)
