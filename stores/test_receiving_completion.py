from itertools import product
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from audit.models import AuditLog
from deliveries.models import Delivery
from notifications.models import Notification, NotificationEvent
from requisitions.models import PurchaseOrder, PurchaseOrderDeliveryUpdate, Requisition
from suppliers.models import SupplierAccount

from .models import GoodsReceipt
from .services import po_line_progress
from .test_intake import create_order, create_receipt, create_role_user
from .test_verification import setup_receiving


class ReceivingCompletionTests(APITestCase):
    def setUp(self):
        self.manager, self.procurement, self.supplier, self.order = setup_receiving()
        self.client.force_authenticate(self.manager)

    def supplier_login(self):
        user = create_role_user("completion-supplier", "Supplier")
        SupplierAccount.objects.create(user=user, supplier=self.supplier)
        self.client.force_authenticate(user)
        return user

    def verify(self, receipt):
        return self.client.post(reverse("stores-receipt-verify", args=[receipt.pk]))

    def draft(self, quantities, number, order=None):
        return create_receipt(order or self.order, self.manager, number=number, quantities=quantities, verified=False)

    def mark_requisition_received(self, order):
        Requisition.objects.filter(pk=order.requisition_id).update(status=Requisition.Status.RECEIVED)

    def test_str_04_po_status_follows_precedence_for_all_combinations(self):
        now = timezone.now()
        states = PurchaseOrder.ReceivingStatus
        for disputed, acknowledged, dispatch, receipt in product(
            (False, True), (False, True), PurchaseOrder.DeliveryStatus.values, states.values,
        ):
            with self.subTest(disputed=disputed, acknowledged=acknowledged, dispatch=dispatch, receipt=receipt):
                self.order.disputed_at = now if disputed else None
                self.order.acknowledged_at = now if acknowledged else None
                self.order.delivery_status = dispatch
                self.order.receiving_status = receipt
                expected = next(state for applies, state in (
                    (disputed, "DISPUTED"), (receipt != states.NOT_RECEIVED, receipt),
                    (acknowledged, "ACKNOWLEDGED"), (dispatch == "SENT", "DISPATCHED"), (True, "GENERATED"),
                ) if applies)
                with self.assertNumQueries(0):
                    self.assertEqual(self.order.status, expected)

    def test_str_04_intake_and_drafts_follow_partial_and_final_verifications(self):
        intake = reverse("stores-purchase-order-list")
        detail = reverse("stores-purchase-order-detail", args=[self.order.pk])
        first = self.draft((1, 1), "GRN-initial")
        verified = self.verify(first)
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertFalse(verified.data["delivery_recorded"])
        self.assertFalse(Delivery.objects.exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.receiving_status, "PARTIALLY_RECEIVED")
        self.assertEqual(self.client.get(intake).data["results"][0]["outstanding_qty"], 6)
        self.assertTrue(self.client.get(detail).data["receivable"])

        body = {"purchase_order": self.order.pk, "delivery_type": "FULL", "lines": [
            {"po_line_key": line["po_line_key"], "received_qty": line["outstanding_qty"],
             "accepted_qty": line["outstanding_qty"], "rejected_qty": 0}
            for line in po_line_progress(self.order)
        ]}
        self.assertEqual([line["received_qty"] for line in body["lines"]], [4, 2])
        drafts = reverse("stores-receipt-list")
        created = self.client.post(drafts, body, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        final = GoodsReceipt.objects.get(pk=created.data["id"])
        edited = self.client.patch(reverse("stores-receipt-detail", args=[final.pk]), {"notes": "Checked"})
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(self.verify(final).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.receiving_status, "RECEIVED")
        self.assertTrue(all(line["outstanding_qty"] == 0 for line in po_line_progress(self.order)))
        self.assertEqual(self.client.get(intake).data["count"], 0)
        self.assertFalse(self.client.get(detail).data["receivable"])
        self.assertEqual(self.client.post(drafts, body, format="json").status_code, 400)

    def test_str_04_purchase_order_filters_use_receiving_status_and_precedence(self):
        partial = self.draft((1,), "GRN-partial")
        complete = create_order(self.procurement, self.supplier, acknowledged=True)
        self.assertEqual(self.verify(partial).status_code, 200)
        self.assertEqual(self.verify(self.draft((5, 3), "GRN-complete", complete)).status_code, 200)
        self.client.force_authenticate(self.procurement)
        url = reverse("purchase-order-list")
        for state, order in (("PARTIALLY_RECEIVED", self.order), ("RECEIVED", complete)):
            response = self.client.get(url, {"status": state})
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual([row["id"] for row in response.data["results"]], [order.pk])
            self.assertEqual(response.data["results"][0]["receiving_status"], state)
        self.assertEqual(self.client.get(url, {"status": "ACKNOWLEDGED"}).data["count"], 0)

    def test_str_04_purchase_order_list_queries_do_not_grow_per_order(self):
        self.client.force_authenticate(self.procurement)
        url = reverse("purchase-order-list")
        with CaptureQueriesContext(connection) as one:
            self.client.get(url)
        for _ in range(4):
            order = create_order(self.procurement, self.supplier)
            PurchaseOrderDeliveryUpdate.objects.create(
                purchase_order=order, status="SCHEDULED", created_by=self.procurement,
            )
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(url)
        # The first request can initialize unrelated middleware caches.
        for captured in (one, many):
            order_queries = [query for query in captured if "requisitions_purchaseorder" in query["sql"]]
            self.assertEqual(len(order_queries), 3)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 5)
        self.assertEqual(response.data["results"][0]["latest_delivery_update"]["status"], "SCHEDULED")

    def test_str_04_supplier_can_acknowledge_partial_and_cannot_dispute_received_goods(self):
        self.assertEqual(self.verify(self.draft((1,), "GRN-partial")).status_code, 200)
        user = self.supplier_login()
        args = [self.order.pk]
        blocked = self.client.post(reverse("supplier-purchase-order-dispute", args=args), {"reason": "Problem"})
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("already received", str(blocked.data))
        response = self.client.post(reverse("supplier-purchase-order-acknowledge", args=args), {"note": "Read"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "PARTIALLY_RECEIVED")
        self.order.refresh_from_db()
        self.assertEqual(self.order.acknowledged_by, user)
        self.assertTrue(AuditLog.objects.filter(actor=user, details__contains="acknowledged by supplier").exists())
        self.assertTrue(Notification.objects.filter(
            recipient=self.procurement, event=NotificationEvent.PO_ACKNOWLEDGED,
        ).exists())

    def test_str_04_supplier_updates_accept_partial_and_reject_received(self):
        self.assertEqual(self.verify(self.draft((1,), "GRN-partial")).status_code, 200)
        supplier_user = self.supplier_login()
        self.client.post(reverse("supplier-purchase-order-acknowledge", args=[self.order.pk]), {})
        url = reverse("supplier-purchase-order-delivery-update-list", args=[self.order.pk])
        response = self.client.post(url, {"status": "SCHEDULED"})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(AuditLog.objects.filter(actor=supplier_user, details__contains="delivery update appended").exists())
        self.assertTrue(Notification.objects.filter(
            recipient=self.manager, related_id=str(self.order.pk), event=NotificationEvent.DELIVERY_EXPECTED,
        ).exists())
        self.client.force_authenticate(self.manager)
        self.assertEqual(self.verify(self.draft((4, 3), "GRN-final")).status_code, 200)
        self.client.force_authenticate(supplier_user)
        self.assertEqual(self.client.post(url, {"status": "SCHEDULED"}).status_code, 400)
        self.assertEqual(self.order.delivery_updates.count(), 1)

    def test_str_04_final_verification_records_delivery_once_and_requester_can_confirm(self):
        self.mark_requisition_received(self.order)
        partial = self.draft((1,), "GRN-partial")
        final = self.draft((4, 3), "GRN-final")
        self.assertFalse(self.verify(partial).data["delivery_recorded"])
        result = self.verify(final)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data["delivery_recorded"])
        delivery = Delivery.objects.get(requisition=self.order.requisition)
        final.refresh_from_db()
        self.assertEqual(delivery.recorded_by, self.manager)
        self.assertEqual(delivery.delivered_at, final.verified_at)
        self.assertIn(partial.number, delivery.notes)
        self.assertIn(final.number, delivery.notes)
        self.assertTrue(self.verify(final).data["delivery_recorded"])
        self.assertEqual(Delivery.objects.count(), 1)
        self.assertEqual(Notification.objects.filter(
            recipient=self.procurement, event=NotificationEvent.DELIVERED,
        ).count(), 1)
        self.client.force_authenticate(self.procurement)
        result = self.client.post(reverse("requisition-delivery-confirm", args=[self.order.requisition_id]))
        self.assertEqual(result.status_code, 200, result.data)
        delivery.refresh_from_db()
        self.assertEqual(delivery.verification, Delivery.Verification.CONFIRMED)

    def test_str_04_requester_can_report_an_automatically_recorded_delivery(self):
        self.mark_requisition_received(self.order)
        self.assertTrue(self.verify(self.draft((5, 3), "GRN-final")).data["delivery_recorded"])
        self.client.force_authenticate(self.procurement)
        result = self.client.post(reverse("requisition-delivery-report", args=[self.order.requisition_id]), {
            "problem": "Wrong packaging",
        })
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(Delivery.objects.get().verification, Delivery.Verification.DISPUTED)

    def test_str_04_final_verification_preserves_an_existing_delivery(self):
        existing = Delivery.objects.create(
            requisition=self.order.requisition, recorded_by=self.procurement, notes="Manual record",
        )
        result = self.verify(self.draft((5, 3), "GRN-final"))
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(result.data["delivery_recorded"])
        self.assertIn("already", result.data["delivery_reason"])
        self.assertEqual(Delivery.objects.get(pk=existing.pk).notes, "Manual record")
        self.assertEqual(Delivery.objects.count(), 1)

    def test_str_04_delivery_rejection_rolls_back_savepoint_and_preserves_verification(self):
        self.mark_requisition_received(self.order)
        final = self.draft((5, 3), "GRN-final")

        def reject(requisition, **kwargs):
            Delivery.objects.create(requisition=requisition, **kwargs)
            raise ValidationError("Delivery rejected")

        with patch("stores.services.record_delivery", side_effect=reject):
            result = self.verify(final)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(result.data["delivery_recorded"])
        self.assertIn("Delivery rejected", result.data["delivery_reason"])
        self.assertFalse(Delivery.objects.exists())
        final.refresh_from_db()
        self.assertEqual(final.status, "VERIFIED")
        audit = AuditLog.objects.get(object_type="stores.GoodsReceipt", object_id=str(final.pk))
        self.assertEqual(audit.changes["delivery_reason"], result.data["delivery_reason"])
