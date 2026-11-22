from datetime import UTC, datetime, time, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from configuration.models import SystemSetting
from configuration.services import organisation_today
from notifications.models import Notification, NotificationEvent
from stores.test_intake import create_order, create_receipt, create_role_user
from suppliers.models import Supplier

from .models import SupplierInvoice


@override_settings(PMS_OPEN_ACCESS=False)
class InvoiceAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.recorder = create_role_user("invoice-api-finance", "Finance")
        cls.reviewer = create_role_user("invoice-api-cfo", "Chief Financial Officer")
        cls.receiver = create_role_user("invoice-api-store", "Store Manager")
        cls.supplier = Supplier.objects.create(name="North supplies", email="north-invoice@example.test")
        cls.order = create_order(cls.recorder, cls.supplier, quantities=(10,))

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(
            SupplierInvoice._meta.get_field("document"), "storage", FileSystemStorage(location=directory),
        ))
        self.client.force_authenticate(self.recorder)

    def url(self, action="list", pk=None):
        return reverse(f"finance-invoice-{action}", args=[pk] if pk is not None else None)

    def submit(self, **overrides):
        payload = {
            "purchase_order": self.order.pk, "invoice_number": "NORTH-220",
            "invoice_date": organisation_today(), "amount": "60.00",
            "document": SimpleUploadedFile("invoice.pdf", b"%PDF-1.7", content_type="application/pdf"),
            **overrides,
        }
        return self.client.post(self.url(), payload, format="multipart")

    def make_invoice(self, **overrides):
        response = self.submit(**overrides)
        self.assertEqual(response.status_code, 201, response.data)
        return SupplierInvoice.objects.get(pk=response.data["id"])

    def receive(self, number="GRN-FIN-01"):
        receipt = create_receipt(self.order, self.receiver, number=number, quantities=(10,))
        receipt.lines.update(accepted_qty=10, rejected_qty=0)

    def action(self, invoice, action, **payload):
        return self.client.post(self.url(action, invoice.pk), payload, format="json")

    def audit(self, invoice, detail):
        return AuditLog.objects.get(
            module="finance", object_type=invoice._meta.label, object_id=str(invoice.pk), details=detail,
        )

    def notice(self, invoice):
        return Notification.objects.get(
            event=NotificationEvent.INVOICE_DECISION, recipient=self.recorder, related_id=str(invoice.pk),
            related_type=invoice._meta.label,
        )

    def test_fin_004_create_derives_identity_matches_and_audits(self):
        self.receive()
        invoice = self.make_invoice(supplier=self.recorder.pk, requisition=9999)
        self.assertEqual(invoice.supplier_id, self.order.supplier_id)
        self.assertEqual(invoice.requisition_id, self.order.requisition_id)
        self.assertEqual(invoice.currency, self.order.currency)
        self.assertEqual(invoice.match_status, "MATCHED")
        audit = self.audit(invoice, "Supplier invoice recorded.")
        self.assertEqual((audit.action, audit.actor), ("create", self.recorder))
        trail = self.client.get("/api/finance/audit-logs/", {"requisition_reference": f"REQ-{invoice.requisition_id:04d}"})
        self.assertIn(audit.pk, [row["id"] for row in trail.data["results"]])
        detail = self.client.get(f"/api/finance/audit-logs/{audit.pk}/")
        self.assertEqual(detail.data["requisition"]["reference"], f"REQ-{invoice.requisition_id:04d}")

    def test_fin_004_create_rejects_duplicate_undispatched_order_currency_and_bad_files(self):
        self.make_invoice()
        other_order = create_order(self.recorder, self.supplier, dispatched=False)
        for field, payload in (
            ("invoice_number", {}),
            ("purchase_order", {"purchase_order": other_order.pk}),
            ("currency", {"currency": "USD"}),
            ("document", {"document": SimpleUploadedFile("file.txt", b"bad", content_type="text/plain")}),
            ("document", {"document": SimpleUploadedFile("large.pdf", b"%PDF-" + b"0" * (10 * 1024 * 1024), content_type="application/pdf")}),
        ):
            with self.subTest(field=field):
                response = self.submit(**payload)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(field, response.data)
        self.assertEqual(SupplierInvoice.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(object_type="invoices.SupplierInvoice").count(), 1)

    def test_fin_004_list_filters_and_create_dates_use_kampala_after_midnight(self):
        first = self.make_invoice(invoice_date=organisation_today() - timedelta(days=1))
        with patch("django.utils.timezone.now", return_value=datetime.combine(
            organisation_today() - timedelta(days=1), time(21, 30), UTC,
        )):
            today = organisation_today()
            response = self.submit(invoice_date=today + timedelta(days=1), invoice_number="Future")
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("invoice_date", response.data)
            latest = self.make_invoice(invoice_date=today, invoice_number="Recent reference", amount="30.00")
        cases = (
            ({"status": "RECORDED"}, {first.pk, latest.pk}),
            ({"match_status": "MISMATCH"}, {first.pk, latest.pk}),
            ({"supplier": self.supplier.pk}, {first.pk, latest.pk}),
            ({"po_number": self.order.reference}, {first.pk, latest.pk}),
            ({"requisition_reference": f"REQ-{self.order.requisition_id:04d}"}, {first.pk, latest.pk}),
            ({"date_from": today, "date_to": today}, {latest.pk}),
            ({"q": "recent"}, {latest.pk}),
            ({"supplier": self.supplier.pk + 100}, set()),
        )
        for filters, ids in cases:
            with self.subTest(filters=filters):
                response = self.client.get(self.url(), filters)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual({row["id"] for row in response.data["results"]}, ids)
        self.assertEqual(self.client.get(self.url(), {"date_from": today, "date_to": today - timedelta(days=1)}).status_code, 400)

    def test_fin_004_detail_and_private_document_download(self):
        invoice = self.make_invoice()
        detail = self.client.get(self.url("detail", invoice.pk))
        self.assertEqual(detail.data["match_details"], invoice.match_details)
        self.assertNotIn("document", detail.data)
        document = self.client.get(self.url("document", invoice.pk))
        self.assertEqual(document.status_code, 200)
        self.assertEqual(document["Content-Type"], "application/pdf")
        self.assertEqual(document["X-Content-Type-Options"], "nosniff")
        self.assertIn(f'invoice-{invoice.pk}.pdf', document["Content-Disposition"])
        self.assertEqual(b"".join(document.streaming_content), b"%PDF-1.7")
        for method in (self.client.patch, self.client.delete):
            self.assertEqual(method(self.url("detail", invoice.pk)).status_code, 405)

    def test_fin_004_recheck_after_verified_receipt_matches_and_audits(self):
        invoice = self.make_invoice()
        self.assertEqual(invoice.match_status, "MISMATCH")
        self.receive()
        response = self.action(invoice, "recheck")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["match_status"], "MATCHED")
        self.assertEqual(self.audit(invoice, "Supplier invoice match rechecked.").actor, self.recorder)

    def test_fin_004_verify_rechecks_match_notifies_and_blocks_second_decision(self):
        invoice = self.make_invoice()
        self.receive()
        self.client.force_authenticate(self.reviewer)
        response = self.action(invoice, "verify")
        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.match_status, invoice.decided_by), ("VERIFIED", "MATCHED", self.reviewer))
        self.assertIsNotNone(invoice.decided_at)
        self.assertEqual(self.audit(invoice, "Supplier invoice verified.").actor, self.reviewer)
        self.assertEqual(self.notice(invoice).recipient_id, self.recorder.pk)
        for action in ("verify", "reject", "hold", "recheck"):
            self.assertEqual(self.action(invoice, action, reason="Another reason").status_code, 409)
        latest = SupplierInvoice.objects.get(pk=invoice.pk)
        self.assertEqual(latest.updated_at, invoice.updated_at)

    def test_fin_004_mismatch_verification_requires_and_records_override_reason(self):
        invoice = self.make_invoice()
        self.client.force_authenticate(self.reviewer)
        for reason in ("", "too short"):
            response = self.action(invoice, "verify", override_reason=reason)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("override_reason", response.data)
        response = self.action(invoice, "verify", override_reason="Receipt filed separately")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["match_status"], "MISMATCH")
        self.assertEqual(response.data["decision_reason"], "Receipt filed separately")
        self.assertEqual(self.audit(invoice, "Supplier invoice verified.").changes["decision_reason"], "Receipt filed separately")
        self.assertEqual(self.notice(invoice).recipient_id, self.recorder.pk)

    def test_fin_004_independent_verification_can_be_configured(self):
        self.receive()
        invoice = self.make_invoice()
        response = self.action(invoice, "verify")
        self.assertEqual(response.status_code, 403, response.data)
        self.assertIn("independent", str(response.data))
        SystemSetting.objects.create(
            key="invoices.enforce_separation_of_duties", value_type="boolean", value="false",
        )
        self.assertEqual(self.action(invoice, "verify").status_code, 200)
        self.assertEqual(self.audit(invoice, "Supplier invoice verified.").actor, self.recorder)
        self.assertFalse(Notification.objects.filter(event=NotificationEvent.INVOICE_DECISION).exists())

    def test_fin_004_hold_and_reject_require_reasons_and_audit_and_notify(self):
        for action, state in (("hold", "ON_HOLD"), ("reject", "REJECTED")):
            with self.subTest(action=action):
                self.client.force_authenticate(self.recorder)
                invoice = self.make_invoice(invoice_number=action)
                self.client.force_authenticate(self.reviewer)
                response = self.action(invoice, action, reason="   ")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("reason", response.data)
                response = self.action(invoice, action, reason="Check supplier statement")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["status"], state)
                self.assertEqual(self.audit(invoice, f"Supplier invoice {invoice.Status(state).label.lower()}.").actor, self.reviewer)
                self.assertEqual(self.notice(invoice).recipient_id, self.recorder.pk)
        self.client.force_authenticate(self.recorder)
        own = self.make_invoice(invoice_number="own")
        self.assertEqual(self.action(own, "hold", reason="Check invoice").status_code, 200)
        self.assertEqual(self.action(own, "reject", reason="Duplicate copy").status_code, 200)
        self.assertEqual(self.make_invoice(invoice_number="own").status, "RECORDED")

    def test_fin_004_invoice_list_paginates_newest_first(self):
        page_size = settings.REST_FRAMEWORK["PAGE_SIZE"]
        ids = [
            self.make_invoice(invoice_number=f"PAGE-{index}", amount="1.00").pk
            for index in range(page_size + 1)
        ]
        first = self.client.get(self.url())
        second = self.client.get(self.url(), {"page": 2})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertIsNotNone(first.data["next"])
        self.assertEqual([row["id"] for row in first.data["results"]], ids[:0:-1])
        self.assertEqual([row["id"] for row in second.data["results"]], ids[:1])

    def test_fin_004_non_finance_roles_are_denied_on_every_invoice_route(self):
        invoice = self.make_invoice()
        forbidden = [None, self.receiver] + [
            create_role_user(f"invoice-denied-{index}", role)
            for index, role in enumerate(("Supplier", "General User", "Procurement Officer"))
        ]
        routes = [("get", self.url()), ("post", self.url())] + [
            (method, self.url(action, invoice.pk))
            for method, action in (
                ("get", "detail"), ("get", "document"), ("post", "recheck"),
                ("post", "verify"), ("post", "reject"), ("post", "hold"),
            )
        ]
        routes.extend(
            (method, url) for url in {path for _, path in routes} for method in ("head", "options")
        )
        for user in forbidden:
            self.client.force_authenticate(user)
            for method, url in routes:
                with self.subTest(user=user, method=method, url=url):
                    self.assertEqual(getattr(self.client, method)(url).status_code, 403)
        self.assertEqual(AuditLog.objects.filter(object_type="invoices.SupplierInvoice").count(), 1)
