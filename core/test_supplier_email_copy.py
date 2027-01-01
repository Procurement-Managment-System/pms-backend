from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core import mail
from django.test import TestCase, override_settings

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

    def test_order_includes_delivery_amount_portal_and_pdf(self):
        order = SimpleNamespace(
            pk=1, reference="PO-SAMPLE", supplier=SimpleNamespace(status="ACTIVE"),
            supplier_email="supplier@example.test", supplier_name="Supplier",
            supplier_address="Supplier address", requisition_title="Exercise books",
            department_name="Teaching", delivery_address="School",
            requisition=SimpleNamespace(requester=Mock()), generated_at=datetime(2026, 11, 21, tzinfo=UTC),
            expected_delivery_date=date(2026, 12, 3), terms="School hours", lines=[],
            total=Decimal("125000.00"), delivery_status="PENDING", delivery_attempts=0, save=Mock(),
            signing_state="SIGNED", signed_document=b"Signed order bytes", distribution_recipient_ids=[],
        )
        request = SimpleNamespace(user=Mock())
        with (
            patch.object(orders.PurchaseOrder, "objects") as records,
            patch.object(orders, "_check_order_access"),
            patch.object(orders, "purchase_order_copy_recipients", return_value=([], [])),
            patch.object(orders, "record_audit"),
            patch.object(orders, "notify_user"),
        ):
            records.select_for_update.return_value.select_related.return_value.get.return_value = order
            orders.deliver_purchase_order(order.pk, request)

            order.delivery_status = "FAILED"
            order.expected_delivery_date = None
            orders.deliver_purchase_order(order.pk, request)

        self.assertEqual(mail.outbox[0].body.splitlines(), [
            "Please fulfil the attached Purchase Order PO-SAMPLE for 125000.00 UGX according to its delivery terms.",
            "Total: UGX 125,000.00",
            "Expected delivery: 3 December 2026",
            "Questions about this order: reply to this email.",
            "To acknowledge or dispute this order, sign in to the supplier portal: https://portal.example.test/supplier/sign-in",
        ])
        # Dispatch attaches the system-rendered PDF, not the editable workbook.
        for message in mail.outbox:
            attachment = message.attachments[0]
            self.assertEqual(attachment.filename, "PO-SAMPLE.pdf")
            self.assertEqual(attachment.mimetype, "application/pdf")
            self.assertTrue(attachment.content.startswith(b"%PDF-1.4"))
        self.assertIn("Expected delivery: As agreed", mail.outbox[1].body)

    def test_award_outcome_links_suppliers_to_their_sign_in_page(self):
        from requisitions.award_emails import supplier_portal_url

        self.assertEqual(supplier_portal_url(), "https://portal.example.test/supplier/sign-in")
