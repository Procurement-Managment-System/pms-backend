import json

from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .models import CatalogueItem
from .services import extract_rows, normalize_rows
from .testing_helpers import create_test_reviewer_category, route_test_rows

User = get_user_model()


class CatalogueDeletionTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="delete-admin", is_staff=True)
        self.reader = User.objects.create_user(username="delete-reader")
        self.item = CatalogueItem.objects.create(name="Deletion test item")
        self.url = reverse("catalogue-item-detail", args=[self.item.pk])

    def test_admin_removes_item_from_catalogue_and_preserves_history(self):
        from audit.models import AuditLog
        from requisitions.models import Requisition, RequisitionItem
        requisition = Requisition.objects.create(requester=self.reader, title="Existing request")
        line = RequisitionItem.objects.create(requisition=requisition, catalogue_item=self.item, quantity=1)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.item.refresh_from_db(); line.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertEqual(line.catalogue_item_id, self.item.pk)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertTrue(AuditLog.objects.filter(action="delete", object_type="catalogue.CatalogueItem", object_id=str(self.item.pk), actor=self.admin).exists())

    def test_other_roles_and_anonymous_users_cannot_delete(self):
        from django.contrib.auth.models import Group
        for role in ["Finance", "Procurement Officer", "General User", "Supplier", "Budget Holder"]:
            self.reader.groups.set([Group.objects.get_or_create(name=role)[0]])
            self.client.force_authenticate(self.reader)
            self.assertEqual(self.client.delete(self.url).status_code, 403, role)
        self.client.force_authenticate(None)
        self.assertIn(self.client.delete(self.url).status_code, [401, 403])
        self.item.refresh_from_db()
        self.assertTrue(self.item.is_active)

    def test_inactive_administrator_cannot_delete(self):
        self.admin.is_active = False; self.admin.save()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(self.url).status_code, 403)


class CataloguePublicationTests(APITestCase):
    def test_return_correct_resubmit_and_approve_retains_source_and_history(self):
        from .models import CatalogueSubmission
        from core.record_codes import preview_record_code
        first = self.submit()
        saved = CatalogueSubmission.objects.get(pk=first['id'])
        saved.source_name = 'Original catalogue.xlsx'
        saved.source_file.name = 'catalogue_submissions/retained-source.xlsx'
        saved.save()
        self.client.force_authenticate(self.finance)
        url = reverse('catalogue-review', args=[saved.pk])
        self.assertEqual(self.client.post(url, {'decision': 'return'}).status_code, 400)
        response = self.client.post(url, {'decision': 'return', 'note': 'Correct the category'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'Returned')
        self.assertFalse(CatalogueItem.objects.exists())
        self.assertEqual(preview_record_code('item'), first['rows'][0]['code'])
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.url, {'rows': self.rows, 'revision_of': saved.pk}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        revision = CatalogueSubmission.objects.get(pk=response.data['id'])
        self.assertEqual(revision.revision_of_id, saved.pk)
        self.assertEqual(revision.source_file.name, saved.source_file.name)
        self.assertEqual(revision.source_name, saved.source_name)
        self.assertEqual(self.client.post(self.url, {'rows': self.rows, 'revision_of': saved.pk}, format='json').status_code, 400)
        self.client.force_authenticate(self.finance)
        self.assertEqual(self.client.post(reverse('catalogue-review', args=[revision.pk]), {'decision': 'approve'}).status_code, 200)
        self.assertEqual(CatalogueItem.objects.count(), 1)
        saved.refresh_from_db()
        self.assertEqual(saved.status, 'Returned')
        self.assertEqual(saved.review_note, 'Correct the category')

    def test_rejected_code_is_reused_but_approved_code_is_permanent(self):
        from core.record_codes import preview_record_code

        available = preview_record_code('item')
        first = self.submit()
        self.assertEqual(first['rows'][0]['code'], available)
        self.assertNotEqual(preview_record_code('item'), available)
        self.assertFalse(CatalogueItem.objects.exists())
        self.client.force_authenticate(self.finance)
        response = self.client.post(reverse('catalogue-review', args=[first['id']]),
                                    {'decision': 'reject', 'note': 'Please correct the item'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(CatalogueItem.objects.exists())
        self.assertEqual(preview_record_code('item'), available)
        self.client.force_authenticate(self.admin)
        self.rows[0]['name'] = 'Next item'
        second = self.submit()
        self.assertEqual(second['rows'][0]['code'], available)
        self.client.force_authenticate(self.finance)
        response = self.client.post(reverse('catalogue-review', args=[second['id']]), {'decision': 'approve'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(CatalogueItem.objects.get().code, available)
        self.assertNotEqual(preview_record_code('item'), available)

    def test_upload_preview_fills_codes_without_reserving_them(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from configuration.models import RecordCodeSequence
        from .models import CatalogueSubmission

        contents = b'Category,Item,Type,Code,Unit\nOffice,Pen,goods,,Each\nOffice,Paper,goods,,Each\nOffice,Ruler,goods,ITM-0001,Each\nOffice,,goods,,\n'
        before = list(RecordCodeSequence.objects.values_list('prefix', 'value'))
        previews = []
        for _ in range(2):
            response = self.client.post(self.url, {'action': 'preview', 'file': SimpleUploadedFile('items.csv', contents)})
            self.assertEqual(response.status_code, 200, response.data)
            previews.append(response.data['rows'])
        self.assertEqual(previews[0], previews[1])
        codes = [row['code'] for row in previews[0] if row['name']]
        self.assertEqual(len(set(codes)), 3)
        self.assertTrue(all(codes))
        self.assertEqual(previews[0][-1]['code'], '')
        self.assertFalse(CatalogueSubmission.objects.exists())
        self.assertEqual(list(RecordCodeSequence.objects.values_list('prefix', 'value')), before)
        response = self.client.post(
            self.url,
            {'rows': route_test_rows(previews[0], self.reviewer_category)},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([row['code'] for row in response.data['rows']], [row['code'] for row in previews[0]])

    def setUp(self):
        from django.contrib.auth.models import Group

        self.admin = User.objects.create_user(username="import-admin", is_staff=True)
        self.finance = User.objects.create_user(
            username="import-finance", first_name="Actual", last_name="Reviewer"
        )
        self.finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        self.reader = User.objects.create_user(username="import-reader")
        self.reviewer_category = create_test_reviewer_category()
        self.client.force_authenticate(self.admin)
        self.url = reverse("catalogue-submissions")
        self.rows = route_test_rows([
            {"category": "Office supplies", "name": "Blue pens", "type": "goods", "unit": "Each"}
        ], self.reviewer_category)

    def test_unit_price_is_published_with_the_item_and_must_be_a_positive_number(self):
        self.rows = [{**self.rows[0], "unit_price": "UGX 2,500"}]
        submitted = self.submit()
        self.client.force_authenticate(self.finance)
        response = self.client.post(reverse("catalogue-review", args=[submitted["id"]]), {"decision": "approve"})
        self.assertEqual(response.status_code, 200, response.data)
        item = CatalogueItem.objects.get(name="Blue pens")
        self.assertEqual(str(item.unit_price), "2500.00")
        self.client.force_authenticate(self.admin)
        for bad in ("abc", "0", "-5"):
            response = self.client.post(self.url, {"rows": route_test_rows(
                [{**self.rows[0], "name": f"Pens {bad}", "unit_price": bad}], self.reviewer_category)}, format="json")
            self.assertEqual(response.status_code, 400, (bad, response.data))
            self.assertIn("unit price", str(response.data))

    def test_django_admin_cannot_bypass_finance_publication(self):
        from django.contrib import admin
        from django.test import RequestFactory
        catalogue_admin = admin.site._registry[CatalogueItem]
        request = RequestFactory().get("/admin/catalogue/catalogueitem/")
        request.user = self.admin
        self.assertFalse(catalogue_admin.has_add_permission(request))
        self.assertFalse(catalogue_admin.has_change_permission(request))
        self.assertFalse(catalogue_admin.has_delete_permission(request))

    def submit(self):
        response = self.client.post(
            self.url,
            {"rows": route_test_rows(self.rows, self.reviewer_category)},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_submission_is_hidden_until_finance_approves(self):
        from .models import CatalogueCategory

        submission = self.submit()
        self.assertFalse(CatalogueItem.objects.exists())
        self.assertFalse(CatalogueCategory.objects.exists())
        self.client.force_authenticate(self.finance)
        response = self.client.post(
            reverse("catalogue-review", args=[submission["id"]]),
            {"decision": "approve"},
        )
        self.assertEqual(response.status_code, 200, response.data)
        item = CatalogueItem.objects.get()
        self.assertEqual(item.category_record.name, "Office supplies")
        self.assertEqual(item.code, submission["rows"][0]["code"])
        self.client.force_authenticate(self.reader)
        self.assertEqual(
            self.client.get(reverse("catalogue-item-list")).data["count"], 1
        )

    def test_unconfigured_reviewer_label_is_saved_and_can_be_mapped_later(self):
        from .models import ReviewerCategory

        row = {
            "category": "Office supplies",
            "name": "Blue pens",
            "type": "goods",
            "unit": "Each",
            "procurement_class": "academic",
            "reviewer_category": "Art and craft",
        }
        response = self.client.post(self.url, {"rows": [row]}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        submitted_row = response.data["rows"][0]
        self.assertIsNone(submitted_row["reviewer_category"])
        self.assertEqual(submitted_row["reviewer_category_label"], "Art and craft")

        self.client.force_authenticate(self.finance)
        approved = self.client.post(
            reverse("catalogue-review", args=[response.data["id"]]),
            {"decision": "approve"},
        )
        self.assertEqual(approved.status_code, 200, approved.data)
        item = CatalogueItem.objects.get(name="Blue pens")
        self.assertIsNone(item.reviewer_category_id)
        self.assertEqual(item.reviewer_category_label, "Art and craft")

        reviewer_category = ReviewerCategory.objects.create(
            name="Art and craft", department=self.reviewer_category.department,
        )
        remapped = normalize_rows([{
            **row,
            "item_id": item.pk,
            "code": item.code,
        }], require_routing=True)
        self.assertEqual(remapped[0]["reviewer_category"], reviewer_category.pk)
        self.assertEqual(remapped[0]["reviewer_category_label"], "")

    def test_admin_and_submitter_cannot_approve(self):
        submission = self.submit()
        url = reverse("catalogue-review", args=[submission["id"]])
        self.assertEqual(
            self.client.post(url, {"decision": "approve"}).status_code, 403
        )
        self.admin.groups.add(self.finance.groups.first())
        self.assertEqual(
            self.client.post(url, {"decision": "approve"}).status_code, 403
        )

    def test_rejection_requires_reason_and_releases_code(self):
        submission = self.submit()
        self.client.force_authenticate(self.finance)
        url = reverse("catalogue-review", args=[submission["id"]])
        self.assertEqual(self.client.post(url, {"decision": "reject"}).status_code, 400)
        self.assertEqual(
            self.client.post(
                url, {"decision": "reject", "note": "Wrong category"}
            ).status_code,
            200,
        )
        self.assertFalse(CatalogueItem.objects.exists())
        self.client.force_authenticate(self.admin)
        self.assertEqual(
            self.submit()["rows"][0]["code"], submission["rows"][0]["code"]
        )

    def test_duplicate_pending_items_are_rejected(self):
        self.submit()
        self.assertEqual(
            self.client.post(self.url, {"rows": self.rows}, format="json").status_code,
            400,
        )

    def test_approval_is_atomic_when_saved_catalogue_changed(self):
        from .models import CatalogueCategory

        self.rows.append(
            {"category": "Other category", "name": "Second item", "type": "goods", "unit": "Each"}
        )
        submission = self.submit()
        CatalogueItem.objects.create(name="Second item")
        self.client.force_authenticate(self.finance)
        response = self.client.post(
            reverse("catalogue-review", args=[submission["id"]]),
            {"decision": "approve"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CatalogueCategory.objects.exists())
        self.assertEqual(CatalogueItem.objects.count(), 1)

    def test_unapproved_items_are_not_public_or_requestable(self):
        from requisitions.serializers import RequisitionItemSerializer
        from rest_framework.exceptions import ValidationError

        item = CatalogueItem.objects.create(
            name="Unapproved", review_status="Submitted to Finance"
        )
        self.assertEqual(
            self.client.get(reverse("catalogue-item-list")).data["count"], 0
        )
        self.assertEqual(
            self.client.get(
                reverse("catalogue-item-detail", args=[item.pk])
            ).status_code,
            404,
        )
        with self.assertRaises(ValidationError):
            RequisitionItemSerializer().validate_catalogue_item(item)

    def test_readers_cannot_submit(self):
        self.client.force_authenticate(self.reader)
        self.assertEqual(
            self.client.post(self.url, {"rows": self.rows}, format="json").status_code,
            403,
        )

    def test_no_reviewer_does_not_consume_a_code(self):
        from core.record_codes import preview_record_code

        before = preview_record_code("item")
        self.finance.is_active = False
        self.finance.save()
        self.assertEqual(
            self.client.post(self.url, {"rows": self.rows}, format="json").status_code,
            400,
        )
        self.assertEqual(preview_record_code("item"), before)

    def test_csv_preview_does_not_save_or_reserve(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import CatalogueSubmission

        response = self.client.post(
            self.url,
            {
                "action": "preview",
                "file": SimpleUploadedFile(
                    "items.csv", b"Category,Item,Type,Unit\nOffice,Stapler,goods,Each\n"
                ),
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["rows"][0]["category"], "Office")
        self.assertFalse(CatalogueSubmission.objects.exists())

    def test_excel_and_word_tables_are_extracted(self):
        import io
        from zipfile import ZipFile
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .services import extract_rows

        workbook = Workbook()
        workbook.active.append(["Category", "Item", "Type", "Unit"])
        workbook.active.append(["Office", "Stapler", "goods", "Each"])
        content = io.BytesIO()
        workbook.save(content)
        self.assertEqual(
            extract_rows(SimpleUploadedFile("items.xlsx", content.getvalue()))[0][
                "name"
            ],
            "Stapler",
        )
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl>'
        for row in (["Category", "Item", "Type", "Unit"], ["Office", "Stapler", "goods", "Each"]):
            xml += (
                "<w:tr>"
                + "".join(
                    f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>"
                    for cell in row
                )
                + "</w:tr>"
            )
        content = io.BytesIO()
        with ZipFile(content, "w") as archive:
            archive.writestr(
                "word/document.xml", xml + "</w:tbl></w:body></w:document>"
            )
        self.assertEqual(
            extract_rows(SimpleUploadedFile("items.docx", content.getvalue()))[0][
                "name"
            ],
            "Stapler",
        )

    def test_category_type_and_required_headers_are_validated(self):
        from .services import normalize_rows, extract_rows
        from django.core.files.uploadedfile import SimpleUploadedFile
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            normalize_rows(
                self.rows
                + [
                    {
                        "category": "Office supplies",
                        "name": "Repair",
                        "type": "services",
                    }
                ]
            )
        with self.assertRaises(ValidationError):
            extract_rows(
                SimpleUploadedFile("items.csv", b"Unstructured prose\nSomething\n")
            )

    def test_item_edit_is_applied_only_after_approval(self):
        item = CatalogueItem.objects.create(
            name="Original item", code="EXISTING", category="Office supplies"
        )
        self.rows = [
            {
                "item_id": item.pk,
                "name": "Updated item",
                "code": "EXISTING",
                "category": "Office supplies",
                "type": "goods",
                "unit": "Each",
                "is_active": False,
            }
        ]
        submission = self.submit()
        item.refresh_from_db()
        self.assertEqual(item.name, "Original item")
        self.assertTrue(item.is_active)
        self.client.force_authenticate(self.finance)
        response = self.client.post(
            reverse("catalogue-review", args=[submission["id"]]),
            {"decision": "approve"},
        )
        self.assertEqual(response.status_code, 200, response.data)
        item.refresh_from_db()
        self.assertEqual(item.name, "Updated item")
        self.assertFalse(item.is_active)

    def test_stale_item_edit_cannot_overwrite_newer_changes(self):
        item = CatalogueItem.objects.create(
            name="Original item", category="Office supplies"
        )
        self.rows = [
            {"item_id": item.pk, "name": "Edited item", "category": "Office supplies", "unit": "Each"}
        ]
        submission = self.submit()
        item.description = "A newer saved change"
        item.save()
        self.client.force_authenticate(self.finance)
        response = self.client.post(
            reverse("catalogue-review", args=[submission["id"]]),
            {"decision": "approve"},
        )
        self.assertEqual(response.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.name, "Original item")

    def test_text_pdf_is_read_and_scanned_pdf_rejected(self):
        import io
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        from django.core.files.uploadedfile import SimpleUploadedFile
        from rest_framework.exceptions import ValidationError
        from .services import extract_rows

        writer = PdfWriter()
        page = writer.add_blank_page(width=600, height=800)
        content = io.BytesIO()
        writer.write(content)
        with self.assertRaises(ValidationError):
            extract_rows(SimpleUploadedFile("scan.pdf", content.getvalue()))
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {NameObject("/F1"): writer._add_object(font)}
                )
            }
        )
        stream = DecodedStreamObject()
        stream.set_data(
            b"BT /F1 12 Tf 30 750 Td (Category | Item | Type | Unit) Tj 0 -20 Td (Office | Stapler | goods | Each) Tj ET"
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
        content = io.BytesIO()
        writer.write(content)
        self.assertEqual(
            extract_rows(SimpleUploadedFile("items.pdf", content.getvalue()))[0][
                "name"
            ],
            "Stapler",
        )

    def test_import_assigns_distinct_codes_and_review_cannot_repeat(self):
        self.rows.append(
            {"category": "Office supplies", "name": "Black pens", "type": "goods", "unit": "Each"}
        )
        submission = self.submit()
        self.assertEqual(len({row["code"] for row in submission["rows"]}), 2)
        self.client.force_authenticate(self.finance)
        url = reverse("catalogue-review", args=[submission["id"]])
        self.assertEqual(
            self.client.post(url, {"decision": "approve"}).status_code, 200
        )
        self.assertEqual(
            self.client.post(url, {"decision": "approve"}).status_code, 400
        )
        self.assertEqual(CatalogueItem.objects.count(), 2)

    def test_original_upload_is_private_and_retains_real_submitter(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from django.core.files.storage import FileSystemStorage
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import CatalogueSubmission

        content = b"Category,Item,Type,Unit\nOffice,Stapler,goods,Each\n"
        with TemporaryDirectory() as directory, patch.object(
            CatalogueSubmission._meta.get_field("source_file"),
            "storage",
            FileSystemStorage(location=directory),
        ):
            upload = SimpleUploadedFile("items.csv", content)
            rows = route_test_rows(extract_rows(upload), self.reviewer_category)
            upload.seek(0)
            response = self.client.post(
                self.url,
                {"file": upload, "rows": json.dumps(rows)},
                format="multipart",
            )
            self.assertEqual(response.status_code, 201, response.data)
            submission = CatalogueSubmission.objects.get()
            self.assertEqual(submission.submitted_by_id, self.admin.pk)
            self.client.force_authenticate(self.reader)
            url = reverse("catalogue-source", args=[submission.pk])
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_authenticate(self.finance)
            download = self.client.get(url)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(b"".join(download.streaming_content), content)
            self.assertEqual(self.client.post(url, {}).status_code, 405)
            self.assertEqual(
                self.client.get(
                    reverse("catalogue-review", args=[submission.pk])
                ).status_code,
                405,
            )

    def test_shared_category_form_routes_to_finance(self):
        from core.record_codes import preview_record_code
        from django.utils import timezone
        from .models import CatalogueCategory

        response = self.client.post(
            "/api/configuration/changes/",
            {
                "tab": "Catalogue & categories",
                "reason": "New category",
                "effective": timezone.localdate().isoformat(),
                "record": {
                    "id": "new-category",
                    "name": "New shared category",
                    "code": preview_record_code("category"),
                    "scope": "All schools",
                    "owner": "Unassigned",
                    "value": "Supplies",
                    "status": "Active",
                    "details": {"type": "goods"},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(CatalogueCategory.objects.exists())
        url = f"/api/configuration/changes/{response.data['id']}/review/"
        other_admin = User.objects.create_user(
            username="other-category-admin", is_staff=True
        )
        self.client.force_authenticate(other_admin)
        self.assertEqual(self.client.post(url, {"action": "approve"}).status_code, 403)
        self.client.force_authenticate(self.finance)
        assigned = self.client.get("/api/configuration/changes/?assigned=true").data[
            "results"
        ]
        self.assertEqual(assigned[0]["approval_route"], "Finance")
        self.assertEqual(self.client.post(url, {"action": "approve"}).status_code, 200)
        self.assertTrue(
            CatalogueCategory.objects.filter(name="New shared category").exists()
        )

    def test_category_change_needs_no_effective_date_scope_or_school_limits(self):
        from core.record_codes import preview_record_code
        from configuration.services import organisation_today
        from .models import CatalogueCategory

        response = self.client.post(
            "/api/configuration/changes/",
            {
                "tab": "Catalogue & categories",
                "reason": "New category",
                "record": {
                    "id": "new-category",
                    "name": "Open category",
                    "code": preview_record_code("category"),
                    "scope": "Some school",
                    "owner": "Unassigned",
                    "value": "",
                    "status": "Active",
                    "details": {"type": "goods", "school_types": ["primary"], "availability": [{"school": 1}]},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["effective"], organisation_today().isoformat())
        self.assertEqual(response.data["record"]["scope"], "All schools")
        self.assertNotIn("school_types", response.data["record"]["details"])
        self.assertNotIn("availability", response.data["record"]["details"])
        self.client.force_authenticate(self.finance)
        url = f"/api/configuration/changes/{response.data['id']}/review/"
        self.assertEqual(self.client.post(url, {"action": "approve"}).status_code, 200)
        self.assertTrue(CatalogueCategory.objects.get(name="Open category").is_active)

    def test_other_changes_still_need_an_effective_date(self):
        response = self.client.post(
            "/api/configuration/changes/",
            {"tab": "Sourcing thresholds", "reason": "New rule",
             "record": {"id": "new-rule", "name": "Rule", "scope": "All schools", "owner": "Admin",
                        "value": "", "status": "Active", "min": 0, "quotes": 1}},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("effective", response.data)

    def test_large_upload_publishes_all_items_with_bounded_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.rows = [
            {
                "category": f"Group {index % 2}",
                "name": f"Bulk item {index}",
                "type": "goods",
                "unit": "Each",
            }
            for index in range(2000)
        ]
        submission = self.submit()
        self.client.force_authenticate(self.finance)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                reverse("catalogue-review", args=[submission["id"]]),
                {"decision": "approve"},
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(CatalogueItem.objects.count(), 2000)
        self.assertLess(
            len(queries), 100, "Bulk approval must not query separately for every item."
        )


class CatalogueItemModelTests(TestCase):
    def test_defaults_to_goods_and_active(self):
        item = CatalogueItem.objects.create(name="A4 Printing Paper")

        self.assertEqual(item.type, CatalogueItem.ItemType.GOODS)
        self.assertTrue(item.is_active)
        self.assertEqual(str(item), "A4 Printing Paper")

    def test_items_are_ordered_by_name(self):
        CatalogueItem.objects.create(name="Zebra Pens")
        CatalogueItem.objects.create(name="Air Conditioner Servicing")

        names = list(CatalogueItem.objects.values_list("name", flat=True))

        self.assertEqual(names, ["Air Conditioner Servicing", "Zebra Pens"])


class CatalogueItemAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="catalogue-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(
            username="catalogue-user", password="pass12345"
        )
        self.list_url = reverse("catalogue-item-list")
        self.paper = CatalogueItem.objects.create(
            name="A4 Printing Paper", type="goods", category="Stationery"
        )
        self.toner = CatalogueItem.objects.create(
            name="Toner Cartridge", type="goods", category="Stationery"
        )
        self.cleaning = CatalogueItem.objects.create(
            name="Office Cleaning", type="services", category="Cleaning"
        )
        self.retired = CatalogueItem.objects.create(
            name="Old Service", type="services", is_active=False
        )
        self.detail_url = reverse("catalogue-item-detail", args=[self.paper.pk])

    @requires_auth
    def test_anonymous_requests_are_rejected(self):
        responses = [
            self.client.get(self.list_url),
            self.client.post(self.list_url, {}, format="json"),
            self.client.get(self.detail_url),
            self.client.patch(self.detail_url, {}, format="json"),
        ]
        for response in responses:
            self.assertIn(
                response.status_code,
                (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
            )

    def test_authenticated_user_can_list_active_items(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 3)
        names = [item["name"] for item in response.data["results"]]
        self.assertEqual(
            names, ["A4 Printing Paper", "Office Cleaning", "Toner Cartridge"]
        )
        self.assertNotIn("Old Service", names)

    def test_search_by_name(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"search": "toner"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Toner Cartridge")

    def test_search_by_category(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"search": "cleaning"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Office Cleaning")

    def test_filter_by_type(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"type": "services"})

        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["name"], "Office Cleaning")

    def test_filter_by_category(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"category": "Stationery"})

        self.assertEqual(response.data["count"], 2)
        self.assertEqual(
            [item["name"] for item in response.data["results"]],
            ["A4 Printing Paper", "Toner Cartridge"],
        )

    def test_type_filter_is_case_insensitive(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.list_url, {"type": "Goods"})

        self.assertEqual(response.data["count"], 2)

    def test_list_does_not_expose_inactive_items(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.list_url, {"is_active": "false"})
        self.assertEqual(response.data["count"], 0)

    def test_detail_returns_item(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.detail_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.paper.pk)
        self.assertEqual(response.data["type_display"], "Goods")

    def test_detail_returns_404_for_unknown_item(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(reverse("catalogue-item-detail", args=[9999]))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @requires_auth
    def test_non_admin_cannot_write(self):
        self.client.force_authenticate(self.user)

        response = self.client.post(self.list_url, {"name": "New"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_cannot_publish_without_finance_review(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            self.list_url, {"name": "Printer Ink"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CatalogueItem.objects.filter(name="Printer Ink").exists())

    def test_manual_submission_rejects_existing_name_case_insensitively(self):
        from .services import normalize_rows
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            normalize_rows([
                {'name': 'a4 printing paper', 'category': 'Stationery', 'type': 'goods'}
            ])

    def test_upload_normalization_skips_existing_names(self):
        from .services import normalize_rows
        rows = normalize_rows(
            [
                {
                    "name": "a4 printing paper",
                    "category": "Stationery",
                    "type": "goods",
                }
            ], skip_existing=True
        )
        self.assertEqual(rows, [])

    def test_direct_patch_cannot_retire_published_item(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            self.detail_url, {"is_active": False}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.paper.refresh_from_db()
        self.assertTrue(self.paper.is_active)

    def test_direct_patch_cannot_change_published_item(self):
        admin = User.objects.create_user(
            username="catalogue-patch-admin",
            password="test-pass",
            is_staff=True,
        )
        self.client.force_authenticate(admin)

        response = self.client.patch(
            self.detail_url, {"name": "Toner Cartridge"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.paper.refresh_from_db()
        self.assertEqual(self.paper.name, "A4 Printing Paper")

    @requires_auth
    def test_non_admin_cannot_patch(self):
        self.client.force_authenticate(self.user)

        response = self.client.patch(
            self.detail_url, {"is_active": False}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class FrontendProcurementTests(APITestCase):
    def setUp(self):
        from .models import CatalogueCategory

        self.category = CatalogueCategory.objects.create(
            name="Stationery", code="STAT", type="goods"
        )
        self.item = CatalogueItem.objects.create(name="Paper", category="Stationery")
        self.client.force_authenticate(
            User.objects.create_user(username="procurement-admin", is_staff=True)
        )

    def test_ui_catalogue_and_categories_return_expected_contract(self):
        response = self.client.get("/api/frontend/catalogue/")
        self.assertEqual(response.status_code, 200)
        item = response.data["results"][0]
        self.assertEqual(item["id"], str(self.item.pk))
        self.assertEqual(item["type"], "Goods")
        self.assertEqual(item["status"], "Approved")
        response = self.client.get("/api/frontend/categories/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["itemCount"], 1)
        self.assertEqual(response.data["results"][0]["status"], "Active")

    def test_direct_category_changes_require_finance_review(self):
        url = f"/api/frontend/categories/{self.category.pk}/"
        self.assertEqual(
            self.client.patch(
                url, {"name": "Office supplies"}, format="json"
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/frontend/categories/", {"name": "Cleaning"}, format="json"
            ).status_code,
            400,
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.category, "Stationery")

    def test_frontend_contract_cannot_bypass_publication_review(self):
        self.assertEqual(
            self.client.post(
                "/api/frontend/catalogue/", {"name": "Pens"}, format="json"
            ).status_code,
            400,
        )
        url = f"/api/frontend/catalogue/{self.item.pk}/"
        self.assertEqual(
            self.client.patch(url, {"status": "Approved"}, format="json").status_code,
            400,
        )
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.item.refresh_from_db()
        self.assertTrue(self.item.is_active)
