from decimal import Decimal
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from configuration.models import SystemSetting
from configuration.services import organisation_today
from core.record_codes import reserve_record_code
from notifications.models import Notification
from requisitions.models import Requisition, RequisitionItem, RequisitionPayment
from stores.test_intake import create_order, create_receipt, create_role_user
from suppliers.models import Supplier

from .models import SupplierInvoice


@override_settings(PMS_OPEN_ACCESS=False)
class InvoicePaymentTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.finance = create_role_user("payments-finance", "Finance")
        cls.cfo = create_role_user("payments-cfo", "CFO")
        cls.owner = create_role_user("payments-procurement", "Procurement Officer")
        cls.store = create_role_user("payments-store", "Store Manager")
        cls.supplier = Supplier.objects.create(name="Payment Supplies", email="payments-supplier@example.test")

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(
            RequisitionPayment._meta.get_field("evidence"), "storage", FileSystemStorage(location=directory),
        ))
        self.client.force_authenticate(self.finance)

    def procurement(self, with_order=True):
        order = create_order(self.owner, self.supplier, quantities=(10,)) if with_order else None
        if order is None:
            request = Requisition.objects.create(requester=self.owner, title="No order")
            RequisitionItem.objects.create(requisition=request, custom_name="Item", quantity=10, unit="each")
        else:
            request = order.requisition
        request.items.update(estimated_unit_cost=Decimal("10.00"))
        request.status = Requisition.Status.APPROVED
        request.save(update_fields=["status"])
        return request, order

    def add_invoice(self, order, *, amount, status=SupplierInvoice.Status.VERIFIED):
        number = reserve_record_code("invoice")
        return SupplierInvoice.objects.create(
            number=number, invoice_number=f"SUP-{number}", purchase_order=order, requisition=order.requisition,
            supplier=order.supplier, invoice_date=organisation_today(), currency=order.currency,
            amount=Decimal(amount), status=status, document="invoices/test.pdf", recorded_by=self.finance,
            match_status=SupplierInvoice.MatchStatus.MATCHED,
        )

    def confirm(self, request, amount="20.00", reference="PAY-1"):
        return self.client.post(reverse("finance-payment-confirm"), {
            "procurement_reference": f"REQ-{request.pk:04d}", "supplier_name": self.supplier.name,
            "amount": amount, "payment_date": organisation_today(), "payment_method": "bank_transfer",
            "transaction_reference": reference,
            "evidence": SimpleUploadedFile("receipt.pdf", b"%PDF-1.7", content_type="application/pdf"),
        }, format="multipart")

    def order_for_status(self, status):
        request, order = self.procurement(with_order=status != "NO_PURCHASE_ORDER")
        if status == "EXCEEDS_VERIFIED_INVOICES":
            self.add_invoice(order, amount="19.99")
        elif status == "OK":
            self.add_invoice(order, amount="20.00")
        elif status == "NO_VERIFIED_INVOICE":
            self.add_invoice(order, amount="90.00", status=SupplierInvoice.Status.ON_HOLD)
        return request

    def test_fin_004_advisory_payment_accepts_all_statuses_and_audits_invoice_check(self):
        for index, status in enumerate(("NO_PURCHASE_ORDER", "NO_VERIFIED_INVOICE", "EXCEEDS_VERIFIED_INVOICES", "OK")):
            with self.subTest(status=status):
                request = self.order_for_status(status)
                result = self.confirm(request, reference=f"ADVICE-{index}")
                self.assertEqual(result.status_code, 201, result.data)
                check = result.data["invoice_check"]
                self.assertEqual(check["status"], status)
                self.assertEqual(check["paid_total_after"], "20.00")
                audit = AuditLog.objects.get(object_type="requisitions.RequisitionPayment", object_id=str(result.data["id"]))
                self.assertEqual(audit.changes["invoice_check"], check)
                self.assertEqual(audit.actor, self.finance)
                self.assertTrue(Notification.objects.filter(recipient=self.owner, related_id=str(request.pk)).exists())

    def test_fin_004_enforced_payment_rejects_non_ok_and_allows_verified_coverage(self):
        SystemSetting.objects.create(key="payments.require_verified_invoice", value_type="boolean", value="true")
        for index, status in enumerate(("NO_PURCHASE_ORDER", "NO_VERIFIED_INVOICE", "EXCEEDS_VERIFIED_INVOICES", "OK")):
            with self.subTest(status=status):
                request = self.order_for_status(status)
                result = self.confirm(request, reference=f"REQUIRED-{index}")
                self.assertEqual(result.status_code, 201 if status == "OK" else 400, result.data)
                self.assertEqual(result.data["invoice_check"]["status"], status)
                if status != "OK":
                    self.assertIn("detail", result.data["invoice_check"])
                    self.assertFalse(request.payments.exists())
                    self.assertFalse(AuditLog.objects.filter(module="finance", action="create",
                        changes__invoice_check__status=status).exists())

    def test_fin_004_invoice_check_includes_prior_payments_and_is_stable_on_retry(self):
        request, order = self.procurement()
        self.add_invoice(order, amount="45.00")
        first = self.confirm(request, amount="30.00")
        second = self.confirm(request, amount="20.00", reference="PAY-2")
        self.assertEqual(first.data["invoice_check"]["status"], "OK")
        self.assertEqual(second.data["invoice_check"], {
            "verified_invoice_total": "45.00", "paid_total_after": "50.00", "status": "EXCEEDS_VERIFIED_INVOICES",
        })
        self.add_invoice(order, amount="20.00")
        retry = self.confirm(request, amount="20.00", reference="PAY-2")
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data["invoice_check"], second.data["invoice_check"])
        self.assertEqual(request.payments.count(), 2)

    def test_fin_004_po_readiness_values_accepted_goods_and_payments(self):
        request, order = self.procurement()
        for index, (accepted, rejected, verified) in enumerate(((4, 1, True), (2, 0, True), (3, 0, False))):
            receipt = create_receipt(order, self.store, number=f"GRN-PAY-{index}",
                quantities=(accepted + rejected,), verified=verified)
            receipt.lines.update(accepted_qty=accepted, rejected_qty=rejected)
        order.receiving_status = order.ReceivingStatus.PARTIALLY_RECEIVED
        order.save(update_fields=["receiving_status"])
        verified = self.add_invoice(order, amount="40.00")
        recorded = self.add_invoice(order, amount="20.00", status=SupplierInvoice.Status.RECORDED)
        rejected = self.add_invoice(order, amount="60.00", status=SupplierInvoice.Status.REJECTED)
        for amount, reference in (("15.00", "PAY-1"), ("10.00", "PAY-2")):
            self.assertEqual(self.confirm(request, amount, reference).status_code, 201)
        url = reverse("finance-po-payment-readiness", args=[order.pk])
        result = self.client.get(url)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual({key: result.data[key] for key in (
            "ordered_total", "received_value", "invoiced_total_recorded", "invoiced_total_verified",
            "paid_total", "remaining_payable", "receiving_status",
        )}, {
            "ordered_total": "100.00", "received_value": "60.00", "invoiced_total_recorded": "60.00",
            "invoiced_total_verified": "40.00", "paid_total": "25.00", "remaining_payable": "15.00",
            "receiving_status": "PARTIALLY_RECEIVED",
        })
        self.assertEqual({row["id"]: row["status"] for row in result.data["invoices"]}, {
            verified.pk: "VERIFIED", recorded.pk: "RECORDED", rejected.pk: "REJECTED",
        })
        self.assertEqual(self.confirm(request, "20.00", "PAY-3").status_code, 201)
        self.assertEqual(self.client.get(url).data["remaining_payable"], "0.00")

    def test_fin_004_invoice_payment_routes_require_finance_and_readiness_404s(self):
        request, order = self.procurement()
        route = reverse("finance-po-payment-readiness", args=[order.pk])
        for user in (
            None, self.owner, self.store, create_role_user("payments-supplier", "Supplier"),
            create_role_user("payments-requester", "General User"),
        ):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                for method in (self.client.get, self.client.head, self.client.options):
                    self.assertEqual(method(route).status_code, 403)
                self.assertEqual(self.confirm(request).status_code, 403)
        self.assertFalse(request.payments.exists())
        self.client.force_authenticate(self.cfo)
        self.assertEqual(self.client.get(route).status_code, 200)
        self.assertEqual(self.client.get(reverse("finance-po-payment-readiness", args=[order.pk + 1000])).status_code, 404)
        self.assertEqual(self.confirm(request).status_code, 201)


@override_settings(PMS_OPEN_ACCESS=False)
class PayableAmountTests(InvoicePaymentTests):
    """The most that can be paid matches what purchase orders are held to."""

    def test_a_line_raised_without_an_estimate_is_paid_at_its_catalogue_price(self):
        from catalogue.models import CatalogueCategory, CatalogueItem
        category = CatalogueCategory.objects.create(name="Stationery", code="CAT-PAY")
        chalk = CatalogueItem.objects.create(name="Chalk", code="ITM-PAY", unit="box", category_record=category,
                                             unit_price=Decimal("10.00"))
        request, _ = self.procurement()
        request.items.update(estimated_unit_cost=None, catalogue_item=chalk)
        self.assertEqual(self.confirm(request, amount="100.00").status_code, 201)
        self.assertEqual(self.confirm(request, amount="0.01", reference="PAY-2").status_code, 400)

    def test_finance_approved_award_amount_raises_what_can_be_paid(self):
        request, _ = self.procurement()  # 10 x UGX 10 = UGX 100 approved
        with patch("requisitions.award_budget.revised_amount", return_value=Decimal("125.00")):
            self.assertEqual(self.confirm(request, amount="125.00").status_code, 201)

    def test_lines_without_any_price_are_named(self):
        request, _ = self.procurement()
        request.items.update(estimated_unit_cost=None)
        response = self.confirm(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Item 1", str(response.data["amount"]))

    test_fin_004_advisory_payment_accepts_all_statuses_and_audits_invoice_check = None
    test_fin_004_enforced_payment_rejects_non_ok_and_allows_verified_coverage = None
    test_fin_004_invoice_check_includes_prior_payments_and_is_stable_on_retry = None
    test_fin_004_po_readiness_values_accepted_goods_and_payments = None
    test_fin_004_invoice_payment_routes_require_finance_and_readiness_404s = None
