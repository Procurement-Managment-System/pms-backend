import csv
from datetime import datetime, time, timezone
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from configuration.services import ORGANISATION_TIME_ZONE, organisation_today

from .models import GoodsReceipt, SageSyncRecord
from .sage import NOT_CONFIGURED, SageClient, build_grn_payload
from .test_intake import create_receipt, create_role_user
from .test_verification import setup_receiving


class FakeSageClient(SageClient):
    calls = []
    fail = False

    def push_grn(self, payload, idempotency_key):
        self.calls.append((payload, idempotency_key))
        if self.fail:
            raise RuntimeError("Fake SAGE failure")
        return f"EXT-{idempotency_key}"


fake_client = override_settings(SAGE_ENABLED=True, SAGE_CLIENT_CLASS="stores.test_sage.FakeSageClient")


@override_settings(SAGE_ENABLED=False, SAGE_CLIENT_CLASS="")
class SageQueueTests(APITestCase):
    def setUp(self):
        FakeSageClient.calls.clear()
        FakeSageClient.fail = False
        self.manager, self.procurement, self.supplier, self.order = setup_receiving()
        self.supplier.registration_number = "REG-100"
        self.supplier.tax_id = "TAX-200"
        self.supplier.save(update_fields=["registration_number", "tax_id"])
        self.client.force_authenticate(self.manager)

    def create(self, number="GRN-sage", *, quantity=2):
        receipt = create_receipt(self.order, self.manager, number=number, quantities=(quantity,), verified=False)
        receipt.lines.update(accepted_qty=1, rejected_qty=quantity - 1)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("stores-receipt-verify", args=[receipt.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        receipt.refresh_from_db()
        return receipt, SageSyncRecord.objects.get(receipt=receipt)

    def audit(self, details):
        return AuditLog.objects.get(module="stores", details=details)

    def test_sage_verification_creates_one_pending_snapshot_without_client(self):
        receipt, record = self.create()
        self.assertEqual(record.status, "PENDING")
        self.assertEqual(record.attempts, 0)
        self.assertEqual(record.last_message, NOT_CONFIGURED)
        self.assertEqual(record.payload_version, 1)
        self.assertEqual(record.idempotency_key, receipt.number)
        self.assertEqual(
            self.audit(f"Verified goods receipt {receipt.number}.").changes["sage_sync_record"], record.pk,
        )
        self.assertTrue(self.client.post(reverse("stores-receipt-verify", args=[receipt.pk])).data["already_verified"])
        self.assertEqual(SageSyncRecord.objects.count(), 1)

    def test_sage_payload_is_deterministic_with_kampala_date_and_totals(self):
        receipt, record = self.create()
        expected = {
            "grn_number": receipt.number,
            "verified_date": receipt.verified_at.astimezone(ORGANISATION_TIME_ZONE).date().isoformat(),
            "po_number": self.order.reference,
            "supplier_name": self.supplier.name,
            "supplier_registration_number": "REG-100",
            "supplier_tax_id": "TAX-200",
            "department": self.order.department_name,
            "currency": self.order.currency,
            "lines": [{
                "item_name": "Item 1", "catalogue_code": None, "unit": "each",
                "ordered_qty": 5, "accepted_qty": 1, "rejected_qty": 1,
                "unit_price": "10.00", "line_amount": "50",
            }],
            "totals": {
                "ordered_qty": 5, "accepted_qty": 1, "rejected_qty": 1,
                "po_total": "30.00", "accepted_amount": "10.00",
            },
        }
        self.assertEqual(record.payload, expected)
        self.supplier.tax_id = "CHANGED"
        self.supplier.save(update_fields=["tax_id"])
        self.assertEqual(build_grn_payload(receipt), expected)

        later = create_receipt(self.order, self.manager, number="GRN-date", quantities=(1,))
        date = organisation_today()
        later.verified_at = datetime.combine(date, time(0, 30), ORGANISATION_TIME_ZONE).astimezone(timezone.utc)
        self.assertNotEqual(later.verified_at.date(), date)
        self.assertEqual(build_grn_payload(later)["verified_date"], date.isoformat())

    @fake_client
    def test_sage_configured_client_syncs_once_and_audits_attempt(self):
        receipt, record = self.create()
        self.assertEqual((record.status, record.sync_method, record.attempts), ("SYNCED", "API", 1))
        self.assertEqual(record.external_reference, f"EXT-{receipt.number}")
        self.assertIsNotNone(record.last_attempt_at)
        self.assertEqual(FakeSageClient.calls, [(record.payload, receipt.number)])
        self.assertEqual(self.audit("Attempted SAGE GRN sync.").changes["status"], "SYNCED")
        self.assertEqual(self.client.post(reverse("stores-sage-sync-retry", args=[receipt.pk])).status_code, 409)
        self.assertEqual(len(FakeSageClient.calls), 1)

    @fake_client
    def test_sage_failure_preserves_verification_and_authenticated_retry_syncs(self):
        FakeSageClient.fail = True
        receipt, record = self.create()
        self.assertEqual(receipt.status, GoodsReceipt.Status.VERIFIED)
        self.assertEqual((record.status, record.attempts, record.last_error), ("FAILED", 1, "Fake SAGE failure"))
        self.assertEqual(self.audit("Attempted SAGE GRN sync.").status, "failure")
        FakeSageClient.fail = False
        response = self.client.post(reverse("stores-sage-sync-retry", args=[receipt.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.data["status"], response.data["attempts"]), ("SYNCED", 2))
        self.assertTrue(AuditLog.objects.filter(actor=self.manager, details="Attempted SAGE GRN sync.").exists())

    def test_sage_retry_and_command_without_client_leave_pending_record_untouched(self):
        receipt, record = self.create()
        response = self.client.post(reverse("stores-sage-sync-retry", args=[receipt.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["detail"], NOT_CONFIGURED)
        output = StringIO()
        call_command("sync_pending_grns", stdout=output)
        self.assertIn(NOT_CONFIGURED, output.getvalue())
        record.refresh_from_db()
        self.assertEqual((record.status, record.attempts), ("PENDING", 0))
        self.assertFalse(AuditLog.objects.filter(details="Attempted SAGE GRN sync.").exists())

    def test_sage_command_processes_pending_and_failed_records_idempotently(self):
        self.create()
        _, failed = self.create("GRN-failed")
        SageSyncRecord.objects.filter(pk=failed.pk).update(status="FAILED")
        with fake_client:
            output = StringIO()
            call_command("sync_pending_grns", stdout=output)
            self.assertIn("Processed: 2, synced: 2, failed: 0, skipped: 0", output.getvalue())
            output = StringIO()
            call_command("sync_pending_grns", stdout=output)
            self.assertIn("Processed: 0, synced: 0, failed: 0, skipped: 0", output.getvalue())
        self.assertEqual(len(FakeSageClient.calls), 2)

    def test_sage_procurement_reads_filtered_page_detail_and_audited_exports(self):
        receipt, pending = self.create()
        _, failed = self.create("GRN-failed")
        SageSyncRecord.objects.filter(pk=failed.pk).update(status="FAILED")
        self.client.force_authenticate(self.procurement)
        listing = reverse("stores-sage-sync-list")
        page = self.client.get(listing, {"status": "PENDING", "receipt_number": receipt.number})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.data["count"], 1)
        self.assertEqual(page.data["results"][0]["id"], pending.pk)
        self.assertNotIn("payload", page.data["results"][0])
        detail = self.client.get(reverse("stores-sage-sync-detail", args=[pending.pk]))
        self.assertEqual(detail.data["payload"], pending.payload)
        export = reverse("stores-sage-sync-export")
        response = self.client.get(export, {"format": "csv"})
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(StringIO(response.content.decode())))
        self.assertEqual([row["grn_number"] for row in rows], [receipt.number])
        self.assertEqual(rows[0]["unit_price"], "10.00")
        response = self.client.get(export, {"format": "json", "status": "FAILED"})
        self.assertEqual(response.json(), {"payloads": [failed.payload]})
        audits = AuditLog.objects.filter(actor=self.procurement, details="Exported SAGE GRN payloads.")
        self.assertEqual(audits.count(), 2)
        self.assertEqual(self.client.get(export, {"format": "unknown"}).status_code, 400)
        self.assertEqual(self.client.get(listing, {"status": "unknown"}).status_code, 400)

    def test_sage_manual_mark_validates_audits_and_disallows_repeated_completion(self):
        for old_status, number in (("PENDING", "GRN-pending"), ("FAILED", "GRN-failed"), ("IN_PROGRESS", "GRN-running")):
            with self.subTest(status=old_status):
                _, record = self.create(number, quantity=1)
                SageSyncRecord.objects.filter(pk=record.pk).update(status=old_status)
                url = reverse("stores-sage-sync-mark-synced", args=[record.pk])
                response = self.client.post(url, {"external_reference": " "})
                self.assertEqual(response.status_code, 400)
                self.assertIn("external_reference", response.data)
                response = self.client.post(url, {"external_reference": "MANUAL-123", "note": "Checked"})
                if old_status == "IN_PROGRESS":
                    self.assertEqual(response.status_code, 409)
                    continue
                self.assertEqual(response.status_code, 200, response.data)
                record.refresh_from_db()
                self.assertEqual((record.status, record.sync_method, record.attempts), ("SYNCED", "MANUAL", 0))
                self.assertEqual(record.synced_by, self.manager)
                self.assertIsNotNone(record.synced_at)
                self.assertEqual(record.last_message, "Checked")
                audit = AuditLog.objects.get(object_type="stores.SageSyncRecord", object_id=str(record.pk))
                self.assertEqual(audit.changes["external_reference"], "MANUAL-123")
                self.assertEqual(audit.actor, self.manager)
                self.assertEqual(self.client.post(url, {"external_reference": "other"}).status_code, 409)

    def test_sage_routes_deny_anonymous_supplier_and_plain_internal_and_gate_writes(self):
        receipt, record = self.create()
        supplier = create_role_user("sage-supplier", "Supplier")
        internal = get_user_model().objects.create_user(username="sage-internal")
        reads = (
            reverse("stores-sage-sync-list"), reverse("stores-sage-sync-detail", args=[record.pk]),
            reverse("stores-sage-sync-export"),
        )
        writes = (
            reverse("stores-sage-sync-retry", args=[receipt.pk]),
            reverse("stores-sage-sync-mark-synced", args=[record.pk]),
        )
        for actor in (None, supplier, internal, self.procurement):
            self.client.force_authenticate(actor)
            if actor != self.procurement:
                for url in reads:
                    self.assertIn(self.client.get(url).status_code, (401, 403), url)
            for url in writes:
                self.assertIn(self.client.post(url, {"external_reference": "test"}).status_code, (401, 403), url)
        record.refresh_from_db()
        self.assertEqual(record.status, "PENDING")
