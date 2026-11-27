from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core import mail
from django.test import TestCase, override_settings

from configuration import document_templates
from requisitions import orders
from suppliers import services


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="https://portal.example.test/",
)
class SupplierEmailCopyTests(TestCase):
    def test_code_preserves_original_instruction_and_adds_context(self):
        with patch.object(services.secrets, "randbelow", return_value=123456):
            services.issue_supplier_onboarding_code("supplier@example.test")

        self.assertEqual(mail.outbox[0].body.splitlines(), [
            "Your supplier registration verification code is 123456. It expires in 10 minutes.",
            "Enter this code on the supplier registration page to continue.",
            "If you did not request this code, you can ignore this email.",
        ])
        self.assertEqual(mail.outbox[0].attachments, [])

    def test_order_includes_delivery_amount_and_portal_without_changing_attachment(self):
        order = SimpleNamespace(
            pk=1, reference="PO-SAMPLE", supplier=SimpleNamespace(status="ACTIVE"),
            supplier_email="supplier@example.test", supplier_name="Supplier",
            supplier_address="Supplier address", requisition_title="Exercise books",
            department_name="Teaching", delivery_address="School",
            requisition=SimpleNamespace(requester=Mock()), generated_at=datetime(2026, 11, 21, tzinfo=UTC),
            expected_delivery_date=date(2026, 12, 3), terms="School hours", lines=[],
            total=Decimal("125000.00"), delivery_status="PENDING", delivery_attempts=0, save=Mock(),
        )
        request = SimpleNamespace(user=Mock())
        with (
            patch.object(orders.PurchaseOrder, "objects") as records,
            patch.object(orders, "_check_order_access"),
            patch.object(orders, "record_audit"),
            patch.object(orders, "notify_user"),
            patch.object(document_templates, "approved_order_document") as approved,
        ):
            records.select_for_update.return_value.select_related.return_value.get.return_value = order
            approved.return_value = None
            orders.deliver_purchase_order(order.pk, request)
            fallback = str(orders.purchase_order_document(order))

            approved.return_value = (b"Sample PDF bytes", "application/pdf", ".pdf")
            order.delivery_status = "FAILED"
            order.expected_delivery_date = None
            orders.deliver_purchase_order(order.pk, request)

        self.assertEqual(mail.outbox[0].body.splitlines(), [
            "Please fulfil the attached Purchase Order PO-SAMPLE for 125000.00 UGX according to its delivery terms.",
            "Total: UGX 125,000.00",
            "Expected delivery: 3 December 2026",
            "Questions about this order: reply to this email.",
            "To acknowledge or dispute this order, sign in to the supplier portal: https://portal.example.test",
        ])
        self.assertEqual(mail.outbox[0].attachments, [("PO-SAMPLE.html", fallback, "text/html")])
        self.assertIn("Expected delivery: As agreed", mail.outbox[1].body)
        self.assertEqual(mail.outbox[1].attachments, [("PO-SAMPLE.pdf", b"Sample PDF bytes", "application/pdf")])
