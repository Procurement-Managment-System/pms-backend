from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from configuration.models import SystemSetting
from configuration.serializers import SystemSettingSerializer
from configuration.services import organisation_today
from core.record_codes import reserve_record_code
from stores.test_intake import create_order, create_receipt, create_role_user
from suppliers.models import Supplier

from .models import DUPLICATE_INVOICE_MESSAGE, SupplierInvoice
from .serializers import SupplierInvoiceCreateSerializer
from .services import TOLERANCE_SETTING, compute_match


class InvoiceModelAndMatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.recorder = create_role_user("invoice-recorder", "Finance")
        cls.receiver = create_role_user("invoice-receiver", "Store Manager")
        cls.supplier = Supplier.objects.create(name="Invoice Supplies", email="invoice-supplier@example.test")
        cls.order = create_order(cls.recorder, cls.supplier, quantities=(10,))

    def invoice(self, amount="100.00", **overrides):
        return SupplierInvoice(**{
            "purchase_order": self.order,
            "requisition": self.order.requisition,
            "supplier": self.order.supplier,
            "currency": self.order.currency,
            "invoice_number": "SUP-001",
            "amount": Decimal(amount),
            "document": "invoices/example.pdf",
            "recorded_by": self.recorder,
            "invoice_date": organisation_today(),
            **overrides,
        })

    def save_invoice(self, amount="100.00", **overrides):
        invoice = self.invoice(amount, **overrides)
        invoice.number = reserve_record_code("invoice")
        invoice.save()
        return invoice

    def receive(self, accepted, *, rejected=0, verified=True, number="GRN-INV-01"):
        receipt = create_receipt(
            self.order, self.receiver, number=number, quantities=(accepted + rejected,), verified=verified,
        )
        receipt.lines.update(accepted_qty=accepted, rejected_qty=rejected)

    def test_service_invoice_counts_each_confirmed_milestone_once(self):
        from contracts.models import Contract, ContractMilestone, ServiceEvidence
        from departments.models import Department
        from django.utils import timezone

        requisition = self.order.requisition
        requisition.department = Department.objects.create(name="Service Finance", code="SVFIN")
        requisition.save(update_fields=["department"])
        today = organisation_today()
        contract = Contract.objects.create(
            title="Installation", supplier=self.supplier, department=requisition.department,
            requisition=requisition, kind="SERVICES", value="100.00", start_date=today,
            end_date=today, status=Contract.Status.APPROVED,
        )
        milestone = ContractMilestone.objects.create(
            contract=contract, title="Installed", due_date=today, amount="60.00",
            completed_at=timezone.now(),
        )
        for title in ("Report", "Sign-off"):
            ServiceEvidence.objects.create(
                contract=contract, milestone=milestone, title=title, delivered_on=today,
                file="contracts/evidence/sample.pdf", status="APPROVED",
            )
        ContractMilestone.objects.create(
            contract=contract, title="Training", due_date=today, amount="40.00",
        )
        source = {"purchase_order": None, "contract": contract}
        self.assertEqual(compute_match(self.invoice("60.00", **source))["match_status"], "MATCHED")
        self.save_invoice("25.00", **source)
        result = compute_match(self.invoice("36.00", **source))
        self.assertEqual(result["confirmed_milestone_total"], "60.00")
        self.assertEqual(result["failing_codes"], ["WITHIN_CONFIRMED_MILESTONES"])

    def test_fin_004_match_counts_only_accepted_verified_goods_without_writing(self):
        self.receive(4, rejected=4)
        self.receive(4, verified=False, number="GRN-INV-DRAFT")
        invoice = self.save_invoice("35.00")
        with CaptureQueriesContext(connection) as queries:
            result = compute_match(invoice)
        self.assertFalse(any(query["sql"].split()[0] in {"INSERT", "UPDATE", "DELETE"} for query in queries))
        self.assertEqual(result, compute_match(invoice))
        self.assertEqual(result["match_status"], "MATCHED")
        self.assertEqual(result["ordered_total"], "100.00")
        self.assertEqual(result["received_value"], "40.00")
        self.assertEqual(result["this_invoice"], "35.00")
        self.assertEqual(result["remaining_receivable"], "5.00")
        self.assertEqual(result["failing_codes"], [])
        invoice.refresh_from_db()
        self.assertEqual(invoice.match_status, "NOT_CHECKED")
        self.assertEqual(invoice.match_details, {})

    def test_fin_004_invoice_over_ordered_total_is_a_mismatch(self):
        self.receive(12)
        result = compute_match(self.invoice("102.01"))
        self.assertEqual(result["match_status"], "MISMATCH")
        self.assertEqual(result["failing_codes"], ["WITHIN_ORDERED_TOTAL"])

    def test_fin_004_invoice_over_received_value_is_a_mismatch(self):
        self.receive(6)
        result = compute_match(self.invoice("61.21"))
        self.assertEqual(result["match_status"], "MISMATCH")
        self.assertEqual(result["failing_codes"], ["WITHIN_RECEIVED_VALUE"])

    def test_fin_004_invoice_without_a_verified_receipt_is_a_mismatch(self):
        self.receive(10, verified=False)
        result = compute_match(self.invoice())
        self.assertEqual(result["failing_codes"], ["GOODS_RECEIVED", "WITHIN_RECEIVED_VALUE"])
        self.assertEqual(result["received_value"], "0.00")

    def test_fin_004_mismatched_currency_or_supplier_fails_the_match(self):
        self.receive(10)
        other = Supplier.objects.create(name="Other supplier", email="other-invoice@example.test")
        for overrides in ({"currency": "USD"}, {"supplier": other}):
            with self.subTest(overrides=overrides):
                self.assertEqual(compute_match(self.invoice(**overrides))["failing_codes"], ["SUPPLIER_AND_CURRENCY"])

    def test_fin_004_tolerance_boundary_uses_configured_decimal_without_rounding(self):
        self.receive(10)
        setting = SystemSetting.objects.create(key=TOLERANCE_SETTING, value_type="decimal", value="1.255")
        matched = compute_match(self.invoice("101.25"))
        above = compute_match(self.invoice("101.26"))
        self.assertEqual(matched["match_status"], "MATCHED")
        self.assertEqual(above["failing_codes"], ["WITHIN_ORDERED_TOTAL", "WITHIN_RECEIVED_VALUE"])
        setting.value = "1.25"
        setting.save(update_fields=["value"])
        self.assertEqual(compute_match(self.invoice("101.25"))["match_status"], "MATCHED")

    def test_fin_004_invalid_tolerance_is_rejected_and_cannot_increase_allowance(self):
        for value in ("-1", "NaN"):
            form = SystemSettingSerializer(data={
                "key": TOLERANCE_SETTING, "label": "Tolerance", "value_type": "decimal", "value": value,
            })
            self.assertFalse(form.is_valid())
            self.assertIn("value", form.errors)
        self.receive(10)
        SystemSetting.objects.create(key=TOLERANCE_SETTING, value_type="decimal", value="-1")
        result = compute_match(self.invoice("100.01"))
        self.assertEqual(Decimal(result["tolerance_percent"]), 0)
        self.assertEqual(result["match_status"], "MISMATCH")

    def test_fin_004_multiple_invoices_include_reserved_value_and_exclude_rejected_and_self(self):
        self.receive(4)
        self.receive(4, number="GRN-INV-02")
        self.save_invoice("40.00", invoice_number="SUP-OTHER", status=SupplierInvoice.Status.ON_HOLD)
        self.save_invoice("60.00", invoice_number="SUP-REJECTED", status=SupplierInvoice.Status.REJECTED)
        invoice = self.save_invoice("41.60")
        result = compute_match(invoice)
        self.assertEqual(result["invoiced_total"], "40.00")
        self.assertEqual(result["received_value"], "80.00")
        self.assertEqual(result["match_status"], "MATCHED")
        invoice.amount += Decimal("0.01")
        self.assertEqual(compute_match(invoice)["failing_codes"], ["WITHIN_RECEIVED_VALUE"])

    def test_fin_004_unparseable_po_unit_price_returns_mismatch_with_reason(self):
        self.receive(10)
        for value in ("broken", "NaN", "Infinity"):
            with self.subTest(value=value):
                self.order.lines[0]["unit_price"] = value
                result = compute_match(self.invoice())
                self.assertEqual(result["match_status"], "MISMATCH")
                check = next(item for item in result["checks"] if item["code"] == "WITHIN_ORDERED_TOTAL")
                self.assertFalse(check["passed"])
                self.assertIn("unit price", check["reasons"][0])

    def test_fin_004_duplicate_supplier_invoice_number_and_rejected_reentry(self):
        invoice = self.save_invoice()
        duplicate = self.invoice(number=reserve_record_code("invoice"))
        with self.assertRaisesMessage(ValidationError, DUPLICATE_INVOICE_MESSAGE):
            duplicate.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            duplicate.save()
        invoice.status = SupplierInvoice.Status.REJECTED
        invoice.save(update_fields=["status"])
        duplicate.full_clean()
        duplicate.save()
        self.assertRegex(duplicate.number, r"^INV-[0-9]+$")
        self.assertNotEqual(duplicate.number, invoice.number)

    def test_fin_004_database_requires_positive_amount_and_ordered_due_date(self):
        for overrides in ({"amount": Decimal("0")}, {"due_date": organisation_today() - timedelta(days=1)}):
            with self.subTest(overrides=overrides):
                invalid = self.invoice(number=reserve_record_code("invoice"), **overrides)
                with self.assertRaises(IntegrityError), transaction.atomic():
                    invalid.save()

    def test_fin_004_future_invoice_date_uses_kampala_on_both_sides_of_midnight(self):
        utc_day = organisation_today() - timedelta(days=1)
        for instant, local_day in (
            (datetime.combine(utc_day, time(20, 59), UTC), utc_day),
            (datetime.combine(utc_day, time(21, 1), UTC), utc_day + timedelta(days=1)),
        ):
            with self.subTest(instant=instant), patch("django.utils.timezone.now", return_value=instant):
                invoice = self.invoice(invoice_date=local_day, number="INV-CLOCK")
                invoice.full_clean()
                invoice.invoice_date += timedelta(days=1)
                with self.assertRaises(ValidationError) as error:
                    invoice.full_clean()
                self.assertIn("invoice_date", error.exception.message_dict)

    def test_fin_004_invoice_upload_reuses_private_evidence_checks(self):
        fields = {
            "purchase_order": self.order.pk, "invoice_number": "SUP-001",
            "invoice_date": organisation_today(), "amount": "20.00",
        }
        for mime, content, valid in (
            ("application/pdf", b"%PDF-1.7", True),
            ("application/pdf", b"not PDF", False),
            ("text/plain", b"%PDF-1.7", False),
        ):
            with self.subTest(mime=mime, content=content):
                document = SimpleUploadedFile("invoice.pdf", content, content_type=mime)
                form = SupplierInvoiceCreateSerializer(data={**fields, "document": document})
                self.assertEqual(form.is_valid(), valid, form.errors)
