import json
from io import StringIO
from unittest.mock import Mock, patch

from django.core import signing
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import PermissionDenied

from catalogue.models import CatalogueItem
from core.sage_300 import Sage300Error

from .models import SageSupplierLink, Supplier
from .sage_sync import MATCH_TOKEN_SALT, SageSupplierPreviewView, fetch_vendors


@override_settings(
    SAGE_300_API_URL="https://sage.example/Sage300WebApi",
    SAGE_300_COMPANY="GHADAT",
    SAGE_300_USERNAME="test",
    SAGE_300_PASSWORD="test-password",
)
class SageSupplierSyncTests(SimpleTestCase):
    @patch("core.sage_300.requests.Session")
    def test_reads_vendor_fields_across_pages(self, session_factory):
        session = session_factory.return_value.__enter__.return_value
        session.get.side_effect = [
            Mock(status_code=200, **{"json.return_value": {
                "value": [{"VendorNumber": "001", "VendorName": "First", "Status": 0}],
                "@odata.nextLink": "?$skip=1",
            }}),
            Mock(status_code=200, **{"json.return_value": {
                "value": [{"VendorNumber": "002", "VendorName": "Second"}],
            }}),
        ]

        vendors = fetch_vendors()

        self.assertEqual([vendor["VendorNumber"] for vendor in vendors], ["001", "002"])
        self.assertEqual(vendors[0]["Status"], 0)
        self.assertEqual(session.auth, ("test", "test-password"))
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    @patch("core.sage_300.requests.Session")
    def test_does_not_follow_a_pagination_link_to_another_host(self, session_factory):
        session = session_factory.return_value.__enter__.return_value
        session.get.return_value = Mock(status_code=200, **{"json.return_value": {
            "value": [],
            "@odata.nextLink": "https://other.example/vendors",
        }})

        with self.assertRaisesMessage(Sage300Error, "invalid pagination link"):
            fetch_vendors()

        session.get.assert_called_once()

    @patch("core.sage_300.requests.Session")
    def test_connection_check_reports_fields_without_printing_values(self, session_factory):
        session = session_factory.return_value.__enter__.return_value
        session.get.return_value = Mock(status_code=200, **{"json.return_value": {
            "value": [{"AmountDue": "1234.56", "DocumentNumber": "PRIVATE"}],
            "@odata.nextLink": "?$skip=1",
        }})
        output = StringIO()

        call_command("check_sage_300", "invoices", stdout=output)

        self.assertIn("Fields: AmountDue, DocumentNumber", output.getvalue())
        self.assertNotIn("PRIVATE", output.getvalue())
        self.assertNotIn("1234.56", output.getvalue())
        self.assertEqual(session.get.call_args.kwargs["params"], {"$top": 1})
        session.get.assert_called_once()

    @patch("core.sage_300.requests.Session")
    @patch("pathlib.Path.read_text")
    def test_saved_swagger_check_compares_paths_and_fields_offline(self, read_text, session_factory):
        read_text.return_value = json.dumps({
            "swagger": "2.0",
            "host": "sage.example:80",
            "schemes": ["https"],
            "basePath": "/Sage300WebApi",
            "paths": {
                "/v{apiVersion}/{tenant}/{company}/AP/APVendors": {
                    "get": {"parameters": [
                        {"in": "query", "name": "$select", "enum": ["VendorNumber", "VendorName"]},
                    ]},
                },
                "/v{apiVersion}/{tenant}/{company}/AP/APPostedDocuments": {
                    "get": {"parameters": [
                        {"in": "query", "name": "$select", "items": {"enum": ["VendorCurrencyAmountDue"]}},
                    ]},
                },
            },
        })
        output = StringIO()

        call_command("check_sage_300", "--spec", "sage300-swagger.json", stdout=output)

        report = output.getvalue()
        self.assertIn("Swagger advertises HTTPS on port 80", report)
        self.assertIn("Expected fields listed: VendorNumber, VendorName.", report)
        self.assertIn("Verify against a sample: ShortName, Status, CurrencyCode, TaxGroup.", report)
        self.assertIn("Expected fields listed: VendorCurrencyAmountDue.", report)
        self.assertIn("items: collection GET not listed", report)
        session_factory.assert_not_called()

    @patch("core.sage_300.requests.Session")
    @patch("pathlib.Path.read_text")
    def test_outbound_check_distinguishes_batch_creation_from_posting(self, read_text, session_factory):
        read_text.return_value = json.dumps({
            "swagger": "2.0",
            "paths": {
                "/v1.0/-/{company}/AP/APInvoiceBatches": {"post": {"parameters": [
                    {"in": "body", "schema": {"$ref": "#/definitions/InvoiceBatch"}},
                ]}},
                "/v1.0/-/{company}/AP/APPostInvoices('$process')": {"post": {}},
                "/v1.0/-/{company}/PO/POInvoices": {"get": {}},
            },
            "definitions": {"InvoiceBatch": {"properties": {"Invoices": {"type": "array"}}}},
        })
        output = StringIO()

        call_command("check_sage_300", "--spec", "sage300-swagger.json", "--outbound", stdout=output)

        report = output.getvalue()
        self.assertIn("Accounts Payable invoice batch creation: POST listed", report)
        self.assertIn("Nested collections: Invoices", report)
        self.assertIn("Accounts Payable invoice posting: POST listed", report)
        self.assertIn("Purchase Orders invoice creation: POST not listed", report)
        session_factory.assert_not_called()

    @patch("suppliers.sage_sync.fetch_vendors")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_non_procurement_user_cannot_start_preview(self, auditor, fetch):
        request = Mock(user=Mock(pk=43))
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=False))
        view = SageSupplierPreviewView()
        view.authenticators = []

        with self.assertRaises(PermissionDenied):
            view.post(request)

        fetch.assert_not_called()

    @patch("suppliers.sage_sync.Supplier.objects.values_list", return_value=[(8, "Example Supplies")])
    @patch("suppliers.sage_sync.fetch_vendors")
    @patch("suppliers.sage_sync.SageSupplierLink.objects.filter")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_procurement_officer_can_preview_a_possible_match(self, auditor, links, fetch, suppliers):
        links.return_value.select_related.return_value = []
        fetch.return_value = [{"VendorNumber": "001", "VendorName": "EXAMPLE SUPPLIES"}]
        request = Mock(user=Mock(pk=43))
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=True))
        request.data = {}

        result = SageSupplierPreviewView().post(request)

        preview = result.data["vendors"][0]
        self.assertEqual(preview["vendor"], fetch.return_value[0])
        self.assertEqual(preview["possible_matches"], [{"id": 8, "name": "Example Supplies"}])
        self.assertIsNone(preview["linked_supplier"])
        self.assertTrue(preview["match_token"])
        self.assertEqual(result.data["available_suppliers"], [{"id": 8, "name": "Example Supplies"}])
        suppliers.assert_called_once_with("id", "name")

    @patch("suppliers.sage_datasets.read_collection")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_preview_reports_accounts_with_only_recognised_fields(self, auditor, read):
        read.return_value = [{"AccountNumber": "6000", "AccountSegmentCode1": "S01", "Balance": 123}]
        request = Mock(user=Mock(pk=43), data={"dataset": "accounts"})
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=True))

        result = SageSupplierPreviewView().post(request)

        self.assertEqual(result.data["fields"], ["AccountNumber", "AccountSegmentCode1"])
        self.assertEqual(result.data["rows"][0]["values"], {"AccountNumber": "6000", "AccountSegmentCode1": "S01"})
        read.assert_called_once_with("GL/GLAccounts", limit=5)

    @patch("suppliers.sage_datasets.CanAccessFinance.has_permission", return_value=False)
    @patch("suppliers.sage_datasets.read_collection")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_procurement_invoice_preview_preserves_finance_access(self, auditor, read, finance):
        read.return_value = [{"DocumentNumber": "INV-1", "AmountDue": "123.00"}]
        request = Mock(user=Mock(pk=43), data={"dataset": "invoices"})
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=True))

        result = SageSupplierPreviewView().post(request)

        self.assertTrue(result.data["finance_values_restricted"])
        self.assertEqual(result.data["sample_count"], 1)
        self.assertEqual(result.data["rows"], [])

    @patch("suppliers.sage_datasets.read_collection", side_effect=Sage300Error("Sage returned HTTP 403."))
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_dataset_error_is_reported_for_that_request(self, auditor, read):
        request = Mock(user=Mock(pk=43), data={"dataset": "receipts"})
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=True))

        result = SageSupplierPreviewView().post(request)

        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.data["detail"], "Sage returned HTTP 403.")


@override_settings(SAGE_300_COMPANY="GHADAT")
class SageSupplierLinkTests(TestCase):
    @patch("suppliers.sage_datasets.read_collection")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_item_preview_compares_codes_without_creating_or_updating_items(self, auditor, read):
        CatalogueItem.objects.create(name="Local item", code="001")
        read.return_value = [
            {"ItemNumber": "001", "Description": "Sage item"},
            {"ItemNumber": "002", "Description": "Unmatched item"},
        ]
        request = Mock(user=Mock(pk=43), data={"dataset": "items"})
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=True))

        result = SageSupplierPreviewView().post(request)

        self.assertEqual([row["matching_reference"] for row in result.data["rows"]], [True, False])
        self.assertEqual(list(CatalogueItem.objects.values_list("code", "name")), [("001", "Local item")])

    @patch("suppliers.sage_sync.record_audit")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_confirmation_is_repeatable_and_cannot_replace_an_existing_link(self, auditor, audit):
        supplier = Supplier.objects.create(name="Example Supplies", email="supplier@example.test")
        request = Mock(user=Mock(pk=42))
        self.enterContext(patch("suppliers.sage_sync.has_pms_permission", return_value=True))
        view = SageSupplierPreviewView()

        def confirm(vendor):
            request.data = {"supplier_id": supplier.pk, "match_token": signing.dumps({
                "operator": 42,
                "company": "GHADAT",
                "vendor": vendor,
            }, salt=MATCH_TOKEN_SALT)}
            return view.post(request)

        self.assertEqual(confirm("001").status_code, 200)
        self.assertEqual(confirm("001").status_code, 200)
        self.assertEqual(confirm("002").status_code, 409)
        self.assertEqual(SageSupplierLink.objects.get().vendor_number, "001")
        audit.assert_called_once()
