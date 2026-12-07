from io import StringIO
from unittest.mock import Mock, patch

from django.core import signing
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import PermissionDenied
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

    @patch("suppliers.sage_sync.fetch_vendors")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_non_procurement_user_cannot_start_preview(self, auditor, fetch):
        request = Mock(user=Mock(pk=43))
        request.user.groups.filter.return_value.exists.return_value = False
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
        request.user.groups.filter.return_value.exists.return_value = True
        request.data = {}

        result = SageSupplierPreviewView().post(request)

        preview = result.data["vendors"][0]
        self.assertEqual(preview["vendor"], fetch.return_value[0])
        self.assertEqual(preview["possible_matches"], [{"id": 8, "name": "Example Supplies"}])
        self.assertIsNone(preview["linked_supplier"])
        self.assertTrue(preview["match_token"])
        self.assertEqual(result.data["available_suppliers"], [{"id": 8, "name": "Example Supplies"}])
        suppliers.assert_called_once_with("id", "name")


@override_settings(SAGE_300_COMPANY="GHADAT")
class SageSupplierLinkTests(TestCase):
    @patch("suppliers.sage_sync.record_audit")
    @patch("suppliers.sage_sync.is_auditor", return_value=False)
    def test_confirmation_is_repeatable_and_cannot_replace_an_existing_link(self, auditor, audit):
        supplier = Supplier.objects.create(name="Example Supplies", email="supplier@example.test")
        request = Mock(user=Mock(pk=42))
        request.user.groups.filter.return_value.exists.return_value = True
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
