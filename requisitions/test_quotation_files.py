"""Supplier files, item reservations and access control for RFQ preparation."""
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from zipfile import ZipFile
from xml.etree import ElementTree

from django.contrib.auth.models import Group
from django.db import close_old_connections, connection
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient, APITransactionTestCase

from audit.models import AuditLog
from departments.models import School
from .models import QuotationDocument, QuotationDocumentItem, RequisitionItem, Solicitation
from .sourcing_documents import document_data
from .tests import RequisitionTestBase, SolicitationSetup

BASE = "/api/requisitions/quotation-files/"


class SupplierTemplateTests(TestCase):
    def test_extended_pricing_and_independent_proposal_tables(self):
        from pypdf import PdfReader
        from .quotation_templates import generate_quotation_file

        for kind in ("RFQ", "RFP"):
            with self.subTest(kind=kind):
                document = SimpleNamespace(reference=f"GH/{kind}/99", title="Refurbishment", content={
                    "kind": kind, "items": [
                        {"name": f"Line {i}", "quantity": i, "unit": "Day", "estimated_unit_cost": "987654"}
                        for i in range(1, 6)
                    ],
                    "deliverables": [{"name": f"Stage {i}"} for i in range(1, 5)],
                    "criteria": [{"name": "Experience", "weight": 60}], "price_weight": 40,
                })
                word, _ = generate_quotation_file(document, "docx")
                with ZipFile(BytesIO(word)) as archive:
                    xml = archive.read("word/document.xml")
                    self.assertIn(document.reference.encode(), archive.read("word/footer1.xml"))
                self.assertNotIn(b"{{", xml)
                self.assertNotIn(b"987654", xml)
                tables = ElementTree.fromstring(xml).findall(".//{*}tbl")
                pricing = next(t for t in tables if "UNIT PRICE" in "".join(t.itertext()))
                rows = pricing.findall("{*}tr")[1:]
                self.assertEqual(len(rows), 5)
                for index, row in enumerate(rows, 1):
                    cells = ["".join(cell.itertext()) for cell in row.findall("{*}tc")]
                    self.assertEqual(cells, [f"{index:02}", f"Line {index}", "Day", str(index), "", ""])
                pdf, _ = generate_quotation_file(document, "pdf")
                pages = [page.extract_text() for page in PdfReader(BytesIO(pdf)).pages]
                self.assertNotIn("987654", "".join(pages))
                self.assertIn("Line 5", "".join(pages))
                if kind == "RFP":
                    self.assertIn(b"Stage 4", xml)
                    self.assertIn(b"Experience", xml)
                    self.assertIn(b"40%", xml)
                    self.assertIn("FINANCIAL PROPOSAL", pages[1])


class QuotationFilesTests(SolicitationSetup, RequisitionTestBase):
    def setUp(self):
        super().setUp()
        self.school = School.objects.create(name="Kibuli Nursery", code="KBN", address="School address", phone="0414000000")
        self.requisition.school = self.school
        self.requisition.save(update_fields=["school"])
        self.first = self.requisition.items.first()
        self.goods_item.category = "Classroom"
        self.goods_item.unit = "Each"
        self.goods_item.save()
        self.first.estimated_unit_cost = "987654.32"
        self.first.save()
        self.second = RequisitionItem.objects.create(requisition=self.requisition, catalogue_item=self.services_item, quantity=3, unit="Day", estimated_unit_cost=100)

    def prepare(self, ids=None, **extra):
        if extra.get("kind") == "RFP":
            proposal = {
                "work_title": "Classroom works", "location": "Classroom", "work_window": "School holiday",
                "finish_by": "2026-12-11", "deliverables": [{"id": "d1", "name": "Complete the works"}],
                "submission_items": [{"id": "a1", "name": "Method statement", "required": True, "criterion_id": "c1"}],
                "quality_weight": 60, "price_weight": 40, "pass_mark": 50,
                "criteria": [{"id": "c1", "name": "Method", "weight": 60}],
            }
            extra = {**proposal, **extra}
        selection = {} if "requisition_ids" in extra else {"items": ids or [self.first.pk]}
        return self.client.post(BASE, {"title": "Classroom RFQ", **selection,
            "required_delivery_date": "2026-12-11", **extra}, format="json")

    def test_prepared_rfq_leaves_terms_to_supplier(self):
        response = self.prepare(delivery_place="Main campus", price_valid_days=30, payment_terms="Within 30 days")
        self.assertEqual(response.status_code, 201, response.data)
        content = response.data["content"]
        self.assertEqual(content["delivery_place"], "Main campus")
        self.assertNotIn("price_valid_days", content)
        self.assertNotIn("payment_terms", content)

    def test_prepared_rfp_checks_criterion_weights(self):
        response = self.prepare(kind="RFP", criteria=[{"id": "c1", "name": "Method", "weight": 30}])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("criteria", response.data)

    def test_prepared_rfp_accepts_approved_requisition_ids(self):
        response = self.prepare(kind="RFP", requisition_ids=[self.requisition.pk])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["content"]["requisition_ids"], [self.requisition.pk])
        self.assertEqual(response.data["content"]["submission_items"][0]["criterion_id"], "c1")

    def test_prepared_rfp_keeps_its_kind_and_checks_the_invitation_minimum(self):
        prepared = self.prepare(kind="RFP")
        draft = self.draft(kind="RESTRICTED_TENDER", prepared_quotation=prepared.data["id"])
        self.assertEqual(draft.status_code, 201, draft.data)
        self.assertEqual(draft.data["kind"], "RFP")
        self.assertEqual(draft.data["invitation_mode"], "INVITED")
        self.assertTrue(draft.data["reference"].startswith("RFP-"))
        suppliers = [supplier.pk for supplier in self.suppliers]
        response = self.publish(draft.data["id"], suppliers[:2])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("exactly three suppliers", str(response.data))
        response = self.publish(draft.data["id"], suppliers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["kind_display"], "Request for proposal")
        self.assertEqual(len(response.data["invitations"]), 3)

    def test_candidates_are_individual_approved_items_without_internal_prices(self):
        response = self.client.get(BASE + "items/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual({item["id"] for item in response.data}, {self.first.pk, self.second.pk})
        self.assertEqual(response.data[0]["category"], "Classroom")
        self.assertNotIn("estimated_unit_cost", str(response.data))
        self.assertNotIn("987654", str(response.data))

    def test_partial_request_is_reserved_once_and_other_items_remain_available(self):
        created = self.prepare()
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual([item["id"] for item in self.client.get(BASE + "items/").data], [self.second.pk])
        self.assertEqual(self.prepare().status_code, 400)
        self.assertEqual(self.prepare([self.second.pk]).status_code, 201)
        self.assertEqual(QuotationDocument.objects.count(), 2)
        self.assertEqual(QuotationDocumentItem.objects.count(), 2)

    def test_sourcing_uses_only_saved_quotation_items(self):
        created = self.prepare()
        quotation = QuotationDocument.objects.get(pk=created.data["id"])
        solicitation = Solicitation.objects.create(
            requisition=self.requisition, prepared_quotation=quotation,
            kind=Solicitation.Kind.RFQ, instructions="Provide a quote",
            closing_at=timezone.now() + timedelta(days=10), created_by=self.user,
        )
        self.goods_item.name = "Changed after preparation"
        self.goods_item.save()
        result = document_data(solicitation)
        self.assertEqual(result["reference"], quotation.reference)
        self.assertEqual(len(result["lots"]), 1)
        self.assertEqual(len(result["lots"][0]["items"]), 1)
        self.assertEqual(result["lots"][0]["items"][0]["name"], quotation.content["items"][0]["name"])
        self.assertNotIn(self.second.catalogue_item.name, str(result))
        self.assertNotIn("987654", str(result))
        response = self.client.delete(f"{BASE}{quotation.pk}/")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(QuotationDocument.objects.filter(pk=quotation.pk).exists())

    def test_linked_prepared_rfq_can_be_published_without_exposing_other_items(self):
        created = self.prepare()
        quotation = QuotationDocument.objects.get(pk=created.data["id"])
        draft = self.draft(prepared_quotation=quotation.pk)
        self.assertEqual(draft.status_code, 201, draft.data)
        solicitation = Solicitation.objects.get(pk=draft.data["id"])
        response = self.client.post(
            f"{self.url}{solicitation.pk}/publish/",
            {"suppliers": [supplier.pk for supplier in self.suppliers]}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        solicitation.refresh_from_db()
        self.assertEqual(solicitation.status, Solicitation.Status.PUBLISHED)
        self.assertEqual(len(solicitation.requirements["lots"][0]["items"]), 1)
        self.assertEqual(solicitation.requirements["lots"][0]["items"][0]["name"], quotation.content["items"][0]["name"])

    def test_direct_procurement_requires_one_supplier(self):
        quotation = self.prepare()
        draft = self.draft(kind="DIRECT", prepared_quotation=quotation.data["id"])
        self.assertEqual(draft.status_code, 201, draft.data)
        url = f"{self.url}{draft.data['id']}/publish/"
        response = self.client.post(url, {"suppliers": [supplier.pk for supplier in self.suppliers[:2]]}, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        response = self.client.post(url, {"suppliers": [self.suppliers[0].pk]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["invitations"]), 1)

    def test_restricted_tender_uses_three_suppliers_without_a_matching_rule(self):
        from configuration.models import ProcurementRule
        ProcurementRule.objects.all().update(is_active=False)
        ProcurementRule.objects.create(name="Unrelated rule", code="OTHER-TEST", procurement_method="rfq", min_amount=0, max_amount=1, minimum_quotes=8)
        quotation = self.prepare()
        draft = self.draft(kind="RESTRICTED_TENDER", prepared_quotation=quotation.data["id"],
                           opening_at=(timezone.now() + timedelta(days=11)).isoformat())
        self.assertEqual(draft.status_code, 201, draft.data)
        response = self.client.post(f"{self.url}{draft.data['id']}/publish/",
                                    {"suppliers": [supplier.pk for supplier in self.suppliers]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["invitations"]), 3)

    def test_direct_proposal_emails_only_the_selected_supplier_without_rules(self):
        from configuration.models import ProcurementRule
        from django.core import mail
        ProcurementRule.objects.update(is_active=False)
        prepared = self.prepare(kind="RFP")
        draft = self.draft(kind="DIRECT", prepared_quotation=prepared.data["id"])
        self.assertEqual(draft.status_code, 201, draft.data)
        self.assertEqual(draft.data["invitation_mode"], "DIRECT")
        with self.settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            published = self.publish(draft.data["id"], [self.suppliers[0].pk])
        self.assertEqual(published.status_code, 200, published.data)
        self.assertIsNone(published.data["public_link"])
        invites = [message for message in mail.outbox if "supplierInvitation=" in message.body]
        self.assertEqual([message.to for message in invites], [[self.suppliers[0].email]])
        self.assertTrue(invites[0].attachments)

    def test_open_proposal_includes_all_active_suppliers_and_public_link_without_rules(self):
        from configuration.models import ProcurementRule
        ProcurementRule.objects.update(is_active=False)
        prepared = self.prepare(kind="RFP")
        draft = self.draft(kind="OPEN_TENDER", prepared_quotation=prepared.data["id"],
                           opening_at=(timezone.now() + timedelta(days=8)).isoformat())
        published = self.publish(draft.data["id"], [])
        self.assertEqual(published.status_code, 200, published.data)
        self.assertIn("supplierOnboarding=", published.data["public_link"])
        self.assertEqual(len(published.data["invitations"]), 3)

    def test_items_from_one_request_can_be_sourced_in_separate_rfqs(self):
        first = self.prepare()
        self.assertEqual(self.prepare([self.second.pk]).status_code, 201)
        solicitation = Solicitation.objects.create(
            requisition=self.requisition, prepared_quotation_id=first.data["id"],
            kind=Solicitation.Kind.RFQ, instructions="Please quote",
            closing_at=timezone.now() + timedelta(days=10), created_by=self.officer,
        )
        response = self.client.post(
            f"{self.url}{solicitation.pk}/publish/",
            {"suppliers": [supplier.pk for supplier in self.suppliers]}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        other_file = QuotationDocument.objects.exclude(pk=first.data["id"]).get()
        other = self.draft(prepared_quotation=other_file.pk)
        self.assertEqual(other.status_code, 201, other.data)
        second_response = self.client.post(
            f"{self.url}{other.data['id']}/publish/",
            {"suppliers": [supplier.pk for supplier in self.suppliers]}, format="json",
        )
        self.assertEqual(second_response.status_code, 200, second_response.data)
        self.assertNotEqual(
            response.data["document"]["lots"][0]["items"][0]["name"],
            second_response.data["document"]["lots"][0]["items"][0]["name"],
        )

    def test_unused_items_remain_available_after_starting_a_prepared_rfq(self):
        created = self.prepare()
        draft = self.draft(prepared_quotation=created.data["id"])
        self.assertEqual(draft.status_code, 201, draft.data)
        available = self.client.get(BASE + "items/")
        self.assertEqual(available.status_code, 200)
        self.assertEqual([item["id"] for item in available.data], [self.second.pk])

    def test_prepared_rfq_can_combine_items_from_multiple_requests(self):
        from configuration.models import ProcurementRule
        rule = ProcurementRule.objects.create(name="RFQ test", code="RFQ-TEST", procurement_method="rfq", min_amount=0, max_amount=100000000, minimum_quotes=3)
        other = self.make_requisition(user=self.other_user)
        other.status = other.Status.APPROVED
        other.save(update_fields=["status"])
        other_item = other.items.first()
        response = self.prepare([self.first.pk, other_item.pk])
        self.assertEqual(response.status_code, 201, response.data)
        draft = self.draft(
            requisitions=[self.requisition.pk, other.pk],
            prepared_quotation=response.data["id"],
            procurement_rule=rule.pk,
        )
        self.assertEqual(draft.status_code, 201, draft.data)
        items = [item for lot in draft.data["document"]["lots"] for item in lot["items"]]
        self.assertEqual(len(items), 2)
        self.assertEqual({lot["requisition_id"] for lot in draft.data["document"]["lots"]}, {self.requisition.pk, other.pk})

    def test_prepared_quotation_cannot_be_attached_to_a_different_request(self):
        created = self.prepare()
        other = self.make_requisition(user=self.other_user)
        other.status = other.Status.APPROVED
        other.save(update_fields=["status"])
        response = self.draft(requisition=other.pk, prepared_quotation=created.data["id"])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Solicitation.objects.exists())

    def test_duplicate_or_unavailable_selection_does_not_create_a_partial_file(self):
        self.assertEqual(self.prepare([self.first.pk, self.first.pk]).status_code, 400)
        self.assertEqual(self.prepare([self.first.pk, 99999999]).status_code, 400)
        self.assertEqual(QuotationDocument.objects.count(), 0)

    def test_saved_file_is_a_snapshot_and_discard_releases_items(self):
        created = self.prepare()
        self.goods_item.name = "Changed later"
        self.goods_item.save()
        self.assertNotIn("Changed later", str(self.client.get(BASE).data))
        self.assertEqual(self.client.delete(f'{BASE}{created.data["id"]}/').status_code, 204)
        self.assertEqual(QuotationDocumentItem.objects.count(), 0)
        self.assertEqual(self.prepare().status_code, 201)

    def test_excel_has_one_supplier_table_blank_prices_formulas_and_correct_school(self):
        created = self.prepare([self.first.pk, self.second.pk])
        response = self.client.get(f'{BASE}{created.data["id"]}/download/?file_format=xlsx')
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet["A2"].value, "Kibuli Nursery")
        self.assertEqual(sheet["A3"].value, "School address")
        self.assertEqual(sheet["E12"].value, "UNIT COST")
        self.assertIsNone(sheet["E13"].value)
        self.assertFalse(sheet["E13"].protection.locked)
        self.assertEqual(sheet["F13"].value, '=IF(E13="","",D13*E13)')
        self.assertIn("SUM(F13:F14)", sheet["F15"].value)
        self.assertIn("-N(F16)+N(F17)+N(F18)", sheet["F19"].value)
        self.assertNotIn("987654", str([[cell.value for cell in row] for row in sheet]))
        self.assertIn("attachment", response["Content-Disposition"])

    def test_word_uses_supplied_rfq_with_one_row_per_item(self):
        self.requisition.technical_specifications = 'Manufacturer details required'
        self.requisition.save(update_fields=['technical_specifications'])
        created = self.prepare([self.first.pk, self.second.pk], instructions="Deliver <safely> & promptly")
        response = self.client.get(f'{BASE}{created.data["id"]}/download/?file_format=docx')
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as archive:
            xml = archive.read("word/document.xml")
        document = ElementTree.fromstring(xml)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        table = document.findall(".//w:tbl", ns)[4]
        rows = table.findall("w:tr", ns)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(len(row.findall("w:tc", ns)) == 6 for row in rows))
        self.assertNotIn(b"{{", xml)
        self.assertNotIn(b"Payment terms", xml)
        for text in [b"Request for quotation", b"Kibuli Nursery", b"Deliver &lt;safely&gt; &amp; promptly"]:
            self.assertIn(text, xml)
        self.assertNotIn(b"987654", xml)
        self.assertIn(b"Manufacturer details required", xml)

    def test_proposal_document_uses_proposal_heading_and_preserves_requirements(self):
        created = self.prepare(kind='RFP', overview="Refit classrooms", deliverables=[
            {"id": str(i), "name": f"Milestone {i}", "acceptance": f"Inspection {i}", "target_date": "2026-12-02"}
            for i in range(3)
        ])
        self.assertEqual(created.status_code, 201, created.data)
        self.assertIn('/RFP/', created.data['reference'])
        response = self.client.get(f'{BASE}{created.data["id"]}/download/?file_format=docx')
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as archive:
            xml = archive.read('word/document.xml')
        self.assertIn(b'Request for proposal', xml)
        self.assertIn(b'Deliverables and milestones', xml)
        self.assertIn(b'Refit classrooms', xml)
        self.assertIn(b'Inspection 2', xml)
        self.assertIn(b'02 December 2026', xml)
        self.assertNotIn(b'{{', xml)
        self.assertNotIn(b'987654', xml)

    def test_pdf_is_a_styled_supplier_document_with_request_data(self):
        from pypdf import PdfReader
        created = self.prepare(kind='RFP', instructions='Deliver promptly')
        response = self.client.get(f'{BASE}{created.data["id"]}/download/?file_format=pdf')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        reader = PdfReader(BytesIO(response.content))
        text = '\n'.join(page.extract_text() for page in reader.pages)
        self.assertIn('PROPOSAL', text)
        self.assertIn('Kibuli Nursery', text)
        self.assertIn(self.goods_item.name, text)
        self.assertIn('Deliver promptly', text)
        self.assertNotIn('987654', text)

    def test_spreadsheet_does_not_execute_names_or_instructions_as_formulas(self):
        self.school.name = '=HYPERLINK("https://example.invalid")'
        self.school.save()
        self.goods_item.name = '=1+1'
        self.goods_item.save()
        created = self.prepare(instructions="=2+2")
        response = self.client.get(f'{BASE}{created.data["id"]}/download/')
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet["A2"].data_type, "s")
        self.assertEqual(sheet["B13"].data_type, "s")
        self.assertFalse(any(cell.data_type == 'f' and cell.column != 6 for row in sheet for cell in row))

    def test_prepared_items_cannot_be_sourced_again_through_legacy_routes(self):
        self.assertEqual(self.prepare().status_code, 201)
        self.assertEqual(self.draft().status_code, 400)
        response = self.client.post('/api/requisitions/single-source/', {"requisition": self.requisition.pk,
            "supplier": self.suppliers[0].pk, "justification": "Only supplier"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_permissions_and_audit_cover_creation_download_and_removal(self):
        created = self.prepare()
        pk = created.data["id"]
        self.client.get(f"{BASE}{pk}/download/")
        self.client.force_authenticate(self.other_user)
        self.assertEqual(self.client.get(BASE).status_code, 403)
        self.assertEqual(self.client.get(f"{BASE}{pk}/download/").status_code, 403)
        self.other_user.groups.add(Group.objects.get(name="Procurement Officer"))
        self.assertEqual(self.client.delete(f"{BASE}{pk}/").status_code, 403)
        self.client.force_authenticate(self.officer)
        self.assertEqual(self.client.delete(f"{BASE}{pk}/").status_code, 204)
        actions = set(AuditLog.objects.filter(object_id=str(pk), object_type__icontains="quotationdocument").values_list("action", flat=True))
        self.assertTrue({"create", "view", "delete"}.issubset(actions))

    def test_own_unapproved_and_archived_requests_are_unavailable(self):
        self.requisition.requester = self.officer
        self.requisition.save()
        self.assertEqual(self.prepare().status_code, 400)
        self.requisition.requester = self.user
        self.requisition.status = "DRAFT"
        self.requisition.save()
        self.assertEqual(self.prepare().status_code, 400)
        self.requisition.status = "APPROVED"
        from django.utils import timezone
        self.requisition.archived_at = timezone.now()
        self.requisition.save()
        self.assertEqual(self.prepare().status_code, 400)

    def test_only_supported_download_formats_are_accepted(self):
        pk = self.prepare().data["id"]
        self.assertEqual(self.client.get(f"{BASE}{pk}/download/?file_format=html").status_code, 400)

    @patch('requisitions.quotation_files.organisation_today', return_value=date(2027, 1, 1))
    def test_issue_date_and_reference_year_follow_the_organisation_calendar(self, today):
        created = self.prepare()
        self.assertEqual(created.data['content']['issued_on'], '2027-01-01')
        self.assertTrue(created.data['reference'].startswith('GH/RFQ/2027/'))


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locking")
class ConcurrentQuotationFilesTests(SolicitationSetup, APITransactionTestCase):
    def race(self, competitive=False):
        barrier = Barrier(2)
        item_id = self.requisition.items.first().pk

        def create(index):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(self.officer)
                barrier.wait(timeout=30)
                if competitive and index == 1:
                    return client.post(self.url, {"requisition": self.requisition.pk, "kind": "RFQ",
                        "instructions": "Supply the selected items.",
                        "closing_at": (timezone.now() + timedelta(days=7)).isoformat()}, format="json").status_code
                return client.post(BASE, {"title": "Concurrent RFQ", "items": [item_id]}, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            return sorted(executor.map(create, [0, 1]))

    def test_concurrent_files_reserve_the_item_only_once(self):
        self.assertEqual(self.race(), [201, 400])
        self.assertEqual(QuotationDocumentItem.objects.count(), 1)

    def test_preparation_and_competitive_sourcing_cannot_both_claim_a_request(self):
        self.assertEqual(self.race(competitive=True), [201, 400])
