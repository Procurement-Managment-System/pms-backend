from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from deliveries.models import Delivery
from notifications.models import Notification, NotificationEvent
from requisitions.models import PurchaseOrder, Requisition

from .models import GoodsReceipt
from .test_intake import create_order, create_receipt, create_role_user
from .test_verification import setup_receiving


class DeliveryLinkTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, self.order = setup_receiving()
        self.client.force_authenticate(self.manager)

    def draft(self, quantities, number, order=None):
        return create_receipt(
            order or self.order, self.manager, number=number, quantities=quantities, verified=False,
        )

    def verify(self, receipt):
        return self.client.post(reverse("stores-receipt-verify", args=[receipt.pk]))

    def approve(self, order):
        Requisition.objects.filter(pk=order.requisition_id).update(status=Requisition.Status.APPROVED)

    def test_str_04_approved_order_starts_requester_flow_once(self):
        self.approve(self.order)
        partial = self.draft((1,), "GRN-partial")
        result = self.verify(partial)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.data["delivery_recorded"])
        self.assertFalse(result.data["requisition_transitioned"])
        self.assertFalse(Delivery.objects.exists())
        self.assertEqual(Requisition.objects.get(pk=self.order.requisition_id).status, "APPROVED")

        final = self.draft((4, 3), "GRN-final")
        result = self.verify(final)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.data["delivery_recorded"])
        self.assertTrue(result.data["requisition_transitioned"])
        self.assertTrue(self.verify(final).data["already_verified"])
        delivery = Delivery.objects.get()
        self.assertEqual(delivery.recorded_by, self.manager)
        self.assertEqual(delivery.requisition.status, "DELIVERED")
        self.assertEqual(list(Notification.objects.filter(
            recipient=self.procurement, related_type="requisitions.Requisition",
            related_id=str(self.order.requisition_id),
        ).values_list("event", flat=True)), [NotificationEvent.DELIVERED])
        audit = AuditLog.objects.get(object_type="stores.GoodsReceipt", object_id=str(final.pk))
        self.assertEqual(audit.actor, self.manager)
        self.assertTrue(audit.changes["delivery_recorded"])
        self.assertTrue(audit.changes["requisition_transitioned"])

        self.client.force_authenticate(self.procurement)
        response = self.client.post(reverse("requisition-delivery-confirm", args=[self.order.requisition_id]))
        self.assertEqual(response.status_code, 200)

    def test_str_04_disallowed_status_is_skipped_by_verification_and_recovery(self):
        receipt = self.draft((5, 3), "GRN-draft")
        response = self.verify(receipt)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["delivery_recorded"])
        self.assertFalse(response.data["requisition_transitioned"])
        self.assertIn("DRAFT", response.data["delivery_reason"])
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, GoodsReceipt.Status.VERIFIED)

        approved = create_order(self.procurement, self.supplier)
        self.approve(approved)
        create_receipt(approved, self.manager, number="GRN-recovery", quantities=(5, 3))
        PurchaseOrder.objects.filter(pk=approved.pk).update(receiving_status="RECEIVED")
        output = StringIO()
        call_command("record_pending_deliveries", stdout=output)
        self.assertIn("Processed: 2, recorded: 1, skipped: 1", output.getvalue())
        self.assertIn("DRAFT", output.getvalue())
        output = StringIO()
        call_command("record_pending_deliveries", stdout=output)
        self.assertIn("Processed: 1, recorded: 0, skipped: 1", output.getvalue())
        self.assertEqual(Delivery.objects.get().requisition_id, approved.requisition_id)
        audit = AuditLog.objects.get(details="Recorded pending requisition delivery.")
        self.assertTrue(audit.changes["requisition_transitioned"])
        self.assertEqual(audit.changes["receipt_verifier_id"], self.manager.pk)
        self.assertEqual(Requisition.objects.get(pk=self.order.requisition_id).status, "DRAFT")

    def test_str_04_failed_delivery_rolls_back_approved_transition(self):
        self.approve(self.order)
        receipt = self.draft((5, 3), "GRN-failure")
        with patch("stores.services.record_delivery", side_effect=RuntimeError("failed")), self.assertLogs(
            "stores.services", level="ERROR",
        ):
            result = self.verify(receipt)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.data["delivery_recorded"])
        self.assertFalse(result.data["requisition_transitioned"])
        self.assertEqual(Requisition.objects.get(pk=self.order.requisition_id).status, "APPROVED")
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, GoodsReceipt.Status.VERIFIED)
        self.assertFalse(Delivery.objects.exists())

    def test_str_04_verification_denies_unprivileged_users_and_invalid_lines(self):
        receipt = self.draft((5, 3), "GRN-invalid")
        supplier = create_role_user("delivery-link-supplier", "Supplier")
        internal = get_user_model().objects.create_user(username="delivery-link-internal")
        for actor in (None, supplier, internal, self.procurement):
            self.client.force_authenticate(actor)
            self.assertIn(self.verify(receipt).status_code, (401, 403))
        self.client.force_authenticate(self.manager)
        receipt.lines.update(accepted_qty=1)
        result = self.verify(receipt)
        self.assertEqual(result.status_code, 400)
        self.assertIn("accepted_qty plus rejected_qty", str(result.data))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, GoodsReceipt.Status.DRAFT)
