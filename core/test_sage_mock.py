import shutil
import unittest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from core.sage_300 import Sage300Error, read_collection
from sage_mock.testing import running_mock
from stores.sage_mock_client import MockSage300GrnClient
from suppliers.sage_datasets import preview_dataset
from suppliers.sage_sync import fetch_vendors

GRN_PAYLOAD = {
    "grn_number": "GRN-000042",
    "verified_date": "2026-12-28",
    "po_number": "PO-000001",
    "supplier_name": "Kampala Office Supplies Ltd",
    "currency": "UGX",
    "lines": [{
        "item_name": "A4 printing paper (ream)", "catalogue_code": "STA-0001", "unit": "REAM",
        "ordered_qty": 10, "accepted_qty": 9, "rejected_qty": 1, "unit_price": "25000.00", "line_amount": "250000.00",
    }],
}


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed for the Sage mock's certificates")
class SageMockServerTests(SimpleTestCase):
    def mock(self, **options):
        context = running_mock(**options)
        state, settings = self.enterContext(context)
        self.enterContext(override_settings(**settings))
        return state

    def test_reads_every_vendor_across_pages_over_verified_https(self):
        self.mock(page_size=2)
        vendors = fetch_vendors()
        self.assertEqual([vendor["VendorNumber"] for vendor in vendors], ["V0001", "V0002", "V0003", "V0004", "V0005"])
        self.assertEqual(set(vendors[0]), {"VendorNumber", "VendorName", "ShortName", "Status", "CurrencyCode", "TaxGroup"})

    def test_top_limit_holds_across_pages_and_select_trims_fields(self):
        self.mock(page_size=2)
        rows = list(read_collection("IC/ICItems", fields=("ItemNumber",), limit=3))
        self.assertEqual(rows, [{"ItemNumber": "STA-0001"}, {"ItemNumber": "STA-0002"}, {"ItemNumber": "FOD-0001"}])

    def test_dataset_preview_reads_the_mock(self):
        self.mock()
        with patch("suppliers.sage_datasets.CanAccessFinance.has_permission", return_value=True):
            preview = preview_dataset("invoices", request=None, view=None)
        self.assertEqual(preview["sample_count"], 3)
        self.assertIn("PaymentStatus", preview["fields"])

    def test_rejects_wrong_password_and_unknown_company(self):
        self.mock()
        with override_settings(SAGE_300_PASSWORD="wrong"), self.assertRaisesMessage(Sage300Error, "HTTP 401"):
            list(read_collection("AP/APVendors"))
        with override_settings(SAGE_300_COMPANY="OTHER"), self.assertRaisesMessage(Sage300Error, "HTTP 404"):
            list(read_collection("AP/APVendors"))

    def test_certificate_is_not_trusted_without_the_ca_bundle(self):
        self.mock()
        with override_settings(SAGE_300_CA_BUNDLE=""), self.assertRaisesMessage(Sage300Error, "Could not read from Sage"):
            list(read_collection("AP/APVendors"))

    def test_injected_failure_surfaces_as_sage_error(self):
        self.mock(failures={"AP/APVendors": 503})
        with self.assertRaisesMessage(Sage300Error, "HTTP 503"):
            fetch_vendors()

    def test_grn_push_is_idempotent_and_appears_in_receipts(self):
        state = self.mock()
        client = MockSage300GrnClient()
        first = client.push_grn(GRN_PAYLOAD, "GRN-000042")
        again = client.push_grn(GRN_PAYLOAD, "GRN-000042")
        self.assertEqual(first, again)
        receipts = state.rows("PO/POReceipts")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["Lines"][0]["QuantityReceived"], 9)
        self.assertIn(first, [row["ReceiptNumber"] for row in read_collection("PO/POGetReceipts")])

    def test_grn_push_failure_raises(self):
        self.mock(failures={"PO/POReceipts": 500})
        with self.assertRaisesMessage(Sage300Error, "HTTP 500"):
            MockSage300GrnClient().push_grn(GRN_PAYLOAD, "GRN-000042")


@override_settings(
    SAGE_300_API_URL="https://sage.example.com/Sage300WebApi", SAGE_300_COMPANY="LIVE",
    SAGE_300_USERNAME="user", SAGE_300_PASSWORD="secret",
)
class MockGrnClientGuardTests(SimpleTestCase):
    @patch("stores.sage_mock_client.requests.Session")
    def test_refuses_a_non_local_sage_server(self, session_factory):
        with self.assertRaisesMessage(Sage300Error, "only talks to a Sage mock on this machine"):
            MockSage300GrnClient().push_grn(GRN_PAYLOAD, "GRN-000042")
        session_factory.assert_not_called()
