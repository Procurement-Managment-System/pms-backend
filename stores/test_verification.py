from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.db import close_old_connections
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from audit.models import AuditLog
from suppliers.models import Supplier, SupplierAccount

from .models import DeliveryDiscrepancy, GoodsReceipt
from .test_intake import User, create_order, create_receipt, create_role_user


def setup_receiving():
    manager = create_role_user("verification-manager", "Store Manager")
    procurement = create_role_user("verification-procurement", "Procurement Officer")
    supplier = Supplier.objects.create(name="Verification supplier", email="verification@example.test", status="ACTIVE")
    return manager, procurement, supplier, create_order(procurement, supplier)


def verification_audits(receipt):
    return AuditLog.objects.filter(
        module="stores", object_type="stores.GoodsReceipt", object_id=str(receipt.pk),
        action=AuditLog.Action.UPDATE,
    )


class GoodsReceiptVerificationTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, self.order = setup_receiving()
        self.receipt = self.draft("GRN-test", (4,))
        self.client.force_authenticate(self.manager)

    def draft(self, number, quantities):
        return create_receipt(self.order, self.manager, number=number, quantities=quantities, verified=False)

    def verify(self, receipt=None):
        return self.client.post(reverse("stores-receipt-verify", args=[(receipt or self.receipt).pk]))

    def discrepancy(self, line, quantity, **overrides):
        return DeliveryDiscrepancy.objects.create(
            receipt=line.receipt, line=line, type="OVER_DELIVERED", quantity=quantity,
            description="Counted at the store", reported_by=self.manager, **overrides,
        )

    def test_str_04_verify_sets_status_actor_date_and_audits_line_summary(self):
        response = self.verify()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["already_verified"])
        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.status, GoodsReceipt.Status.VERIFIED)
        self.assertEqual(self.receipt.verified_by, self.manager)
        self.assertIsNotNone(self.receipt.verified_at)
        audit = verification_audits(self.receipt).get()
        self.assertEqual(audit.actor, self.manager)
        self.assertEqual(audit.changes["lines"][0]["received_qty"], 4)

    def test_str_04_verify_repeated_is_idempotent_and_verified_cannot_be_patched(self):
        first = self.verify()
        self.assertEqual(first.status_code, 200, first.data)
        second = self.verify()
        self.assertEqual(second.status_code, 200, second.data)
        self.assertTrue(second.data["already_verified"])
        self.assertEqual(first.data, {**second.data, "already_verified": False})
        self.assertEqual(verification_audits(self.receipt).count(), 1)
        patch = self.client.patch(reverse("stores-receipt-detail", args=[self.receipt.pk]), {"notes": "Changed"})
        self.assertEqual(patch.status_code, 409)

    def test_str_04_verify_reports_all_uncovered_lines_and_accepts_combined_coverage(self):
        receipt = self.draft("GRN-over", (8, 4))
        first, second = receipt.lines.all()
        self.discrepancy(first, 1)
        response = self.verify(receipt)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            [(int(row["line"]), int(row["missing_excess"])) for row in response.data["over_delivery"]],
            [(first.pk, 2), (second.pk, 1)],
        )
        self.assertFalse(verification_audits(receipt).exists())
        self.discrepancy(first, 2, status=DeliveryDiscrepancy.Status.RESOLVED)
        self.discrepancy(second, 1)
        self.assertEqual(self.verify(receipt).status_code, 200)

    def test_str_04_verify_stale_draft_recalculates_progress_and_over_delivery(self):
        later = self.draft("GRN-later", (3,))
        line = later.lines.get()
        self.assertEqual(self.verify().status_code, 200)
        blocked = self.verify(later)
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertEqual(int(blocked.data["over_delivery"][0]["missing_excess"]), 2)
        line.refresh_from_db()
        self.assertEqual(line.previously_received_qty, 0)
        self.discrepancy(line, 2)
        result = self.verify(later)
        self.assertEqual(result.status_code, 200, result.data)
        line.refresh_from_db()
        self.assertEqual(line.previously_received_qty, 4)

    def test_str_04_verify_rejects_full_draft_short_against_current_po_lines(self):
        full = self.draft("GRN-full", (5, 3))
        full.delivery_type = "FULL"
        full.save(update_fields=["delivery_type"])
        self.assertEqual(self.verify().status_code, 200)
        # Receipt progress only rises, so a previously valid FULL becomes short
        # only if the underlying order requirements increase.
        self.order.lines[1]["quantity"] += 1
        self.order.save(update_fields=["lines"])
        response = self.verify(full)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("delivery_type", response.data)
        full.refresh_from_db()
        self.assertEqual(full.status, GoodsReceipt.Status.DRAFT)

    def test_str_04_verify_disputed_order_conflicts_and_unknown_receipt_returns_404(self):
        self.order.disputed_at = timezone.now()
        self.order.disputed_by = self.procurement
        self.order.save(update_fields=["disputed_at", "disputed_by"])
        self.assertEqual(self.verify().status_code, 409)
        self.assertEqual(self.client.post(reverse(
            "stores-receipt-verify", args=[self.receipt.pk + 100],
        )).status_code, 404)

    def test_str_04_verify_route_rejects_anonymous_supplier_plain_and_procurement(self):
        supplier_user = create_role_user("verify-supplier", "Supplier")
        SupplierAccount.objects.create(user=supplier_user, supplier=self.supplier)
        plain = User.objects.create_user(username="verify-plain")
        for actor in (None, supplier_user, plain, self.procurement):
            with self.subTest(actor=actor):
                self.client.force_authenticate(actor)
                self.assertIn(self.verify().status_code, (401, 403) if actor is None else (403,))


class ConcurrentGoodsReceiptVerificationTests(APITransactionTestCase):
    def test_str_04_verify_two_threads_record_one_verification(self):
        manager, _, _, order = setup_receiving()
        receipt = create_receipt(order, manager, number="GRN-race", quantities=(2,), verified=False)
        url = reverse("stores-receipt-verify", args=[receipt.pk])
        barrier = Barrier(2)

        def verify():
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=manager.pk))
                response = client.post(url)
                return response.status_code, response.data.get("already_verified")
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(verify) for _ in range(2)]
            self.assertCountEqual([future.result(timeout=60) for future in futures], [(200, False), (200, True)])
        self.assertEqual(verification_audits(receipt).count(), 1)
