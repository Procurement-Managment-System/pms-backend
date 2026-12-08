from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from audit.models import AuditLog
from departments.models import Department
from suppliers.models import Supplier
from .models import (
    Contract,
    ContractChange,
    ContractDocument,
    ContractMilestone,
    ServiceEvidence,
)


@override_settings(PMS_OPEN_ACCESS=True)
class ContractWorkflowTests(APITestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.media = TemporaryDirectory()
        cls.media_setting = override_settings(MEDIA_ROOT=cls.media.name)
        cls.media_setting.enable()
        cls.storage_patches = [
            patch.object(
                model._meta.get_field("file").storage, "location", cls.media.name
            )
            for model in (ContractDocument, ServiceEvidence)
        ]
        for storage_patch in cls.storage_patches:
            storage_patch.start()

    @classmethod
    def tearDownClass(cls):
        for storage_patch in cls.storage_patches:
            storage_patch.stop()
        cls.media_setting.disable()
        cls.media.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.supplier = Supplier.objects.create(
            name="Test supplier", email="test@example.com"
        )
        self.department = Department.objects.create(name="Test department", code="TEST")
        self.today = timezone.localdate()
        self.data = {
            "title": "Maintenance agreement",
            "supplier": self.supplier.pk,
            "department": self.department.pk,
            "kind": "SERVICES",
            "value": "250000.00",
            "currency": "UGX",
            "start_date": str(self.today),
            "end_date": str(self.today + timedelta(days=90)),
            "description": "Monthly service inspections",
            "obligations": "Provide monthly inspection reports",
        }

    def create(self):
        response = self.client.post(reverse("contract-list"), self.data, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return Contract.objects.get(pk=response.data["id"])

    def upload(self, contract):
        return self.client.post(
            reverse("contract-resource", args=[contract.pk, "documents"]),
            {
                "title": "Agreement",
                "file": SimpleUploadedFile("agreement.pdf", b"%PDF-1.4 test"),
            },
            format="multipart",
        )

    def action(self, contract, action, reason="Reviewed supporting evidence"):
        return self.client.post(
            reverse("contract-action", args=[contract.pk]),
            {"action": action, "reason": reason},
            format="json",
        )

    def approved(self):
        contract = self.create()
        self.assertEqual(self.upload(contract).status_code, 201)
        self.assertEqual(self.action(contract, "SUBMIT").status_code, 200)
        self.assertEqual(self.action(contract, "APPROVE").status_code, 200)
        contract.refresh_from_db()
        return contract

    def test_empty_register_has_no_invented_contracts(self):
        response = self.client.get(reverse("contract-list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_create_uses_server_reference_and_status_and_records_history(self):
        self.data["status"] = "APPROVED"
        contract = self.create()
        self.assertEqual(contract.status, "DRAFT")
        self.assertTrue(contract.reference.endswith(f"{contract.pk:05d}"))
        self.assertEqual(contract.events.get().action, "CREATED")
        self.assertTrue(AuditLog.objects.filter(module="contracts").exists())

    def test_invalid_dates_and_value_are_rejected(self):
        for patch in [
            {"end_date": str(self.today - timedelta(days=1))},
            {"value": "0.00"},
            {"currency": "USD"},
        ]:
            response = self.client.post(
                reverse("contract-list"), {**self.data, **patch}, format="json"
            )
            self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(Contract.objects.count(), 0)

    def test_approval_requires_agreement_and_valid_state(self):
        contract = self.create()
        self.assertEqual(self.action(contract, "SUBMIT").status_code, 400)
        self.assertEqual(self.action(contract, "APPROVE").status_code, 400)
        self.upload(contract)
        self.assertEqual(self.action(contract, "SUBMIT").status_code, 200)
        self.assertEqual(self.action(contract, "APPROVE", " ").status_code, 400)
        self.assertEqual(self.action(contract, "APPROVE").status_code, 200)
        self.assertEqual(self.action(contract, "APPROVE").status_code, 400)

    def test_approved_contract_cannot_be_silently_edited(self):
        contract = self.approved()
        response = self.client.patch(
            reverse("contract-detail", args=[contract.pk]),
            {"value": "1.00", "reason": "Attempt"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        contract.refresh_from_db()
        self.assertEqual(str(contract.value), "250000.00")

    def test_returned_contract_can_be_edited_and_resubmitted(self):
        contract = self.create()
        self.upload(contract)
        self.action(contract, "SUBMIT")
        self.action(contract, "RETURN")
        response = self.client.patch(
            reverse("contract-detail", args=[contract.pk]),
            {"title": "Revised scope", "reason": "Clarified requirements"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.action(contract, "SUBMIT").status_code, 200)

    def test_renewal_does_not_apply_until_approved_and_is_audited(self):
        contract = self.approved()
        new_end = contract.end_date + timedelta(days=365)
        response = self.client.post(
            reverse("contract-resource", args=[contract.pk, "changes"]),
            {
                "kind": "RENEWAL",
                "proposed_end_date": str(new_end),
                "reason": "Continued service required",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        contract.refresh_from_db()
        self.assertNotEqual(contract.end_date, new_end)
        change = ContractChange.objects.get()
        url = reverse(
            "contract-resource-action", args=[contract.pk, "changes", change.pk]
        )
        response = self.client.post(
            url,
            {"decision": "APPROVED", "reason": "Renewal terms accepted"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        contract.refresh_from_db()
        self.assertEqual(contract.end_date, new_end)
        self.assertTrue(contract.events.filter(action="CONTRACT_CHANGED").exists())
        self.assertEqual(
            self.client.post(
                url, {"decision": "APPROVED", "reason": "Duplicate"}, format="json"
            ).status_code,
            400,
        )

    def test_change_belongs_to_the_selected_contract(self):
        first = self.approved()
        second = self.approved()
        change = ContractChange.objects.create(
            contract=first, kind="TERMINATION", reason="End service"
        )
        response = self.client.post(
            reverse("contract-resource-action", args=[second.pk, "changes", change.pk]),
            {"decision": "APPROVED", "reason": "Attempt"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_milestones_must_be_in_period_and_complete_once(self):
        contract = self.approved()
        url = reverse("contract-resource", args=[contract.pk, "milestones"])
        response = self.client.post(
            url,
            {"title": "Inspection", "due_date": str(self.today - timedelta(days=1))},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            url,
            {
                "title": "Inspection",
                "due_date": str(self.today),
                "obligation": "Signed inspection report",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        item = ContractMilestone.objects.get()
        url = reverse(
            "contract-resource-action", args=[contract.pk, "milestones", item.pk]
        )
        self.assertEqual(
            self.client.post(
                url, {"reason": "Report checked"}, format="json"
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(url, {"reason": "Repeat"}, format="json").status_code, 400
        )

    def test_evidence_is_uploaded_and_review_decision_is_preserved(self):
        contract = self.approved()
        response = self.client.post(
            reverse("contract-resource", args=[contract.pk, "evidence"]),
            {
                "title": "Inspection report",
                "description": "Service inspected and delivered",
                "delivered_on": str(self.today),
                "file": SimpleUploadedFile("report.pdf", b"%PDF report"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        evidence = ServiceEvidence.objects.get()
        url = reverse(
            "contract-resource-action", args=[contract.pk, "evidence", evidence.pk]
        )
        self.assertEqual(
            self.client.post(
                url, {"decision": "APPROVED", "reason": ""}, format="json"
            ).status_code,
            400,
        )
        response = self.client.post(
            url, {"decision": "APPROVED", "reason": "Report verified"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        evidence.refresh_from_db()
        self.assertEqual(evidence.reason, "Report verified")

    def test_file_download_is_scoped_to_contract(self):
        first = self.create()
        second = self.create()
        self.upload(first)
        document = ContractDocument.objects.get()
        self.assertEqual(
            self.client.get(
                reverse("contract-file", args=[second.pk, "documents", document.pk])
            ).status_code,
            404,
        )
        response = self.client.get(
            reverse("contract-file", args=[first.pk, "documents", document.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"%PDF", b"".join(response.streaming_content))

    def test_unsafe_document_extension_is_rejected(self):
        contract = self.create()
        response = self.client.post(
            reverse("contract-resource", args=[contract.pk, "documents"]),
            {"title": "Bad file", "file": SimpleUploadedFile("run.exe", b"no")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    def test_status_follows_approved_dates(self):
        contract = self.approved()
        self.assertEqual(contract.display_status, "Active")
        contract.end_date = self.today + timedelta(days=10)
        self.assertEqual(contract.display_status, "Expiring soon")
        contract.end_date = self.today - timedelta(days=1)
        self.assertEqual(contract.display_status, "Expired")

    def test_pending_review_counts_are_not_multiplied_by_related_joins(self):
        contract = self.approved()
        for _ in range(2):
            ContractChange.objects.create(
                contract=contract, kind="TERMINATION", reason="Review proposal"
            )
        for _ in range(3):
            ServiceEvidence.objects.create(
                contract=contract,
                title="Review evidence",
                description="Service report",
                delivered_on=self.today,
                file="unused.pdf",
            )
        response = self.client.get(reverse("contract-list"))
        self.assertEqual(response.data[0]["pending_changes"], 2)
        self.assertEqual(response.data[0]["pending_evidence"], 3)

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_auth_restores_role_restrictions_and_actual_actor(self):
        self.assertIn(self.client.get(reverse("contract-list")).status_code, [401, 403])
        user = get_user_model().objects.create_user(
            username="contract-admin",
            first_name="Actual",
            last_name="Person",
            is_staff=True,
        )
        self.client.force_authenticate(user)
        contract = self.create()
        self.assertEqual(contract.created_by, user)
        self.upload(contract)
        self.action(contract, "SUBMIT")
        self.assertEqual(self.action(contract, "APPROVE").status_code, 400)
        reviewer = get_user_model().objects.create_user(
            username="second-admin", is_staff=True
        )
        self.client.force_authenticate(reviewer)
        self.assertEqual(self.action(contract, "APPROVE").status_code, 200)

    def extraction_text(self):
        return (
            "Contract title: School maintenance agreement\n"
            "Supplier: Test supplier\nDepartment: Test department\n"
            "Contract type: SERVICES\nContract value: UGX 2,500,000.50\n"
            "Start date: 10 November 2026\nEnd date: 09/11/2027\n"
            "Renewal notice: 45 days\nScope: Monthly maintenance visits\n"
            "Supplier obligations: Provide signed service reports\n"
        )

    def test_document_extraction_suggests_reviewable_fields_without_saving(self):
        response = self.client.post(
            reverse("contract-extract"),
            {
                "file": SimpleUploadedFile(
                    "agreement.txt", self.extraction_text().encode()
                )
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        fields = response.data["fields"]
        self.assertEqual(fields["supplier"], self.supplier.pk)
        self.assertEqual(fields["department"], self.department.pk)
        self.assertEqual(fields["value"], "2500000.50")
        self.assertEqual(fields["start_date"], "2026-11-10")
        self.assertEqual(fields["end_date"], "2027-11-09")
        self.assertEqual(fields["notice_days"], 45)
        self.assertEqual(fields["description"], "Monthly maintenance visits")
        self.assertTrue(response.data["warnings"])
        self.assertEqual(Contract.objects.count(), 0)
        self.assertEqual(ContractDocument.objects.count(), 0)

    def test_word_and_text_pdf_agreements_are_read(self):
        import io
        from zipfile import ZipFile
        from xml.sax.saxutils import escape
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

        output = io.BytesIO()
        paragraphs = "".join(
            "<w:p><w:r><w:t>" + escape(line) + "</w:t></w:r></w:p>"
            for line in self.extraction_text().splitlines()
        )
        with ZipFile(output, "w") as archive:
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                + paragraphs
                + "</w:body></w:document>",
            )
        response = self.client.post(
            reverse("contract-extract"),
            {"file": SimpleUploadedFile("agreement.docx", output.getvalue())},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["fields"]["title"], "School maintenance agreement"
        )
        writer = PdfWriter()
        page = writer.add_blank_page(width=600, height=800)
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
            (
                "BT /F1 12 Tf 30 750 Td "
                + " 0 -18 Td ".join(
                    "(" + line + ") Tj" for line in self.extraction_text().splitlines()
                )
                + " ET"
            ).encode()
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
        output = io.BytesIO()
        writer.write(output)
        response = self.client.post(
            reverse("contract-extract"),
            {"file": SimpleUploadedFile("agreement.pdf", output.getvalue())},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["fields"]["value"], "2500000.50")

    def test_scans_corrupt_and_unsupported_documents_return_clear_errors(self):
        import io
        from pypdf import PdfWriter

        output = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=600, height=800)
        writer.write(output)
        response = self.client.post(
            reverse("contract-extract"),
            {"file": SimpleUploadedFile("scan.pdf", output.getvalue())},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("OCR", str(response.data))
        with self.assertLogs("pypdf._reader", level="WARNING"):
            for name in ("broken.docx", "broken.pdf", "agreement.exe"):
                response = self.client.post(
                    reverse("contract-extract"),
                    {"file": SimpleUploadedFile(name, b"invalid")},
                    format="multipart",
                )
                self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            self.client.post(
                reverse("contract-extract"), {}, format="multipart"
            ).status_code,
            400,
        )

    def test_extraction_does_not_invent_unmatched_or_ambiguous_values(self):
        text = b"Contract title: Services agreement\nSupplier: Unknown Company\nUGX 1000\nUGX 2000\nStart date: 2027-01-01\nEnd date: 2026-01-01"
        response = self.client.post(
            reverse("contract-extract"),
            {"file": SimpleUploadedFile("agreement.txt", text)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        for field in ("supplier", "value", "end_date"):
            self.assertNotIn(field, response.data["fields"])
        self.assertGreater(len(response.data["warnings"]), 1)

    def test_registration_saves_reviewed_details_and_original_agreement_together(self):
        data = {
            **self.data,
            "file": SimpleUploadedFile(
                "agreement.txt", self.extraction_text().encode()
            ),
        }
        response = self.client.post(reverse("contract-list"), data, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        contract = Contract.objects.get(pk=response.data["id"])
        document = contract.documents.get()
        self.assertEqual(document.title, "Original agreement")
        with document.file.open("rb") as saved:
            self.assertEqual(saved.read(), self.extraction_text().encode())
        self.assertEqual(contract.value, 250000)
        self.assertEqual(contract.status, Contract.Status.DRAFT)

    def test_invalid_attachment_does_not_create_a_contract(self):
        response = self.client.post(
            reverse("contract-list"),
            {**self.data, "file": SimpleUploadedFile("bad.exe", b"invalid")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Contract.objects.count(), 0)

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_document_extraction_uses_contract_permissions(self):
        response = self.client.post(
            reverse("contract-extract"),
            {
                "file": SimpleUploadedFile(
                    "agreement.txt", b"Contract title: Restricted"
                )
            },
            format="multipart",
        )
        self.assertIn(response.status_code, [401, 403])

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_contract_officer_can_load_minimal_registration_lookups(self):
        user = get_user_model().objects.create_user(username="contract-officer")
        user.groups.add(Group.objects.create(name="Contract Officer"))
        self.client.force_authenticate(user)
        for resource, instance in (("supplier", self.supplier), ("department", self.department)):
            response = self.client.get(reverse(f"contract-{resource}-lookup"))
            self.assertEqual(response.status_code, 200)
            self.assertIn({"id": instance.pk, "name": instance.name}, response.data)
            self.assertTrue(all(set(row) == {"id", "name"} for row in response.data))
        response = self.client.post(reverse("contract-list"), self.data, format="json")
        self.assertEqual(response.status_code, 403, response.data)

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_registration_lookups_deny_unrelated_roles(self):
        user = get_user_model().objects.create_user(username="unrelated-user")
        self.client.force_authenticate(user)
        for resource in ("supplier", "department"):
            self.assertEqual(self.client.get(reverse(f"contract-{resource}-lookup")).status_code, 403)
