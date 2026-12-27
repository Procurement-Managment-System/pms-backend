"""Tests for configuration API permissions, validation, and seeded workflows."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from requisitions.models import Requisition

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from notifications.models import Notification
from .serializers import FinancialPeriodSerializer
from .services import organisation_today
from .models import (
    FinancialPeriod,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
    FinancialYear,
    BudgetAllocation,
    ConfigurationChange,
    RetentionPolicy,
)

User = get_user_model()


class DocumentTemplateTests(APITestCase):
    def setUp(self):
        import tempfile
        from unittest.mock import patch
        from django.core.files.storage import FileSystemStorage
        from .models import DocumentTemplateFile
        from departments.models import Department
        from requisitions.models import PurchaseOrder
        from suppliers.models import Supplier

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(
            patch.object(
                DocumentTemplateFile._meta.get_field("file"),
                "storage",
                FileSystemStorage(location=directory.name),
            )
        )
        self.admin = User.objects.create_user(
            username="template-author",
            first_name="Actual",
            last_name="Author",
            is_staff=True,
        )
        self.reviewer = User.objects.create_user(
            username="template-reviewer", is_staff=True
        )
        self.client.force_authenticate(self.admin)
        department = Department.objects.create(
            name="Saved department", code="TPL", campus="Saved school"
        )
        req = Requisition.objects.create(
            title="Saved purchase",
            requester=self.reviewer,
            department=department,
            request_type="goods",
            status="APPROVED",
        )
        supplier = Supplier.objects.create(
            name="Saved supplier", email="supplier@example.com"
        )
        self.order = PurchaseOrder.objects.create(
            requisition=req,
            supplier=supplier,
            supplier_name="Saved & supplier",
            supplier_email=supplier.email,
            requisition_title=req.title,
            department_name=department.name,
            total="100.00",
            lines=[
                {
                    "name": "Saved goods",
                    "details": "",
                    "quantity": 2,
                    "unit": "each",
                    "unit_price": "50.00",
                    "total": "100.00",
                }
            ],
            delivery_address="Saved address",
            terms="Saved terms",
            generated_by=self.admin,
        )

    def word(self, text="{{reference}} {{supplier_name}} {{items}}"):
        from io import BytesIO
        from zipfile import ZipFile
        from django.core.files.uploadedfile import SimpleUploadedFile

        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr(
                "[Content_Types].xml",
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            )
            archive.writestr(
                "word/document.xml",
                f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>',
            )
        return SimpleUploadedFile("school-template.docx", output.getvalue())

    def upload(self, file=None, kind="purchase_order", **extra):
        import json
        from uuid import uuid4

        payload = {
            "record": {
                "id": str(uuid4()),
                "name": "Approved layout",
                "scope": "All schools",
                "owner": "Unassigned",
                "value": "Saved document template",
                "status": "Active",
                "details": {"document_type": kind},
            },
            "effective": str(organisation_today()),
            "reason": "",
        }
        payload.update(extra)
        return self.client.post(
            "/api/configuration/document-templates/",
            {"proposal": json.dumps(payload), "file": file or self.word()},
            format="multipart",
        )

    def saved(self, response):
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "Approved")
        self.assertFalse(ConfigurationChange.objects.get(pk=response.data["id"]).required_reviewers.exists())
        self.client.force_authenticate(self.admin)

    def generate(self, kind="purchase_order"):
        return self.client.post(
            "/api/configuration/document-templates/generate/",
            {
                "order": self.order.pk,
                "document_type": kind,
                "supplier_name": "Client cannot override",
            },
            format="json",
        )

    def test_word_approval_then_fills_saved_values_across_runs(self):
        from io import BytesIO
        from zipfile import ZipFile
        from xml.dom.minidom import parseString

        response = self.upload(
            self.word("{{ref</w:t></w:r><w:r><w:t>erence}} {{supplier_name}} {{items}}")
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["proposed_by_name"], "Actual Author")
        self.assertEqual(self.generate().status_code, 200)
        self.saved(response)
        rendered = self.generate()
        self.assertEqual(rendered.status_code, 200)
        with ZipFile(BytesIO(rendered.content)) as archive:
            xml = archive.read("word/document.xml")
            document = parseString(xml)
            text = "".join(
                node.firstChild.data
                for node in document.getElementsByTagName("w:t")
                if node.firstChild
            )
        self.assertIn(self.order.reference, text)
        self.assertIn("Saved & supplier", text)
        self.assertIn("Saved goods", text)
        self.assertNotIn("{{", text)
        self.assertNotIn("Client cannot override", text)
        records = self.client.get("/api/configuration/workspace/").data["records"][
            "Document templates"
        ]
        self.assertEqual(len(records), 1)

    def test_invalid_or_unknown_fields_are_not_saved(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import DocumentTemplateFile

        for upload in [
            self.word("{{invented_field}}"),
            self.word("No fields"),
            SimpleUploadedFile("fake.pdf", b"not a PDF"),
        ]:
            response = self.upload(upload)
            self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(DocumentTemplateFile.objects.exists())
        self.assertFalse(ConfigurationChange.objects.exists())

    def test_failed_proposal_removes_uploaded_file(self):
        from .models import DocumentTemplateFile

        response = self.upload(effective="not-a-date")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(DocumentTemplateFile.objects.exists())
        storage = DocumentTemplateFile._meta.get_field("file").storage
        self.assertEqual(storage.listdir("document_templates")[1], [])

    def test_receipt_uses_delivery_and_requires_it(self):
        from deliveries.models import Delivery
        from io import BytesIO
        from zipfile import ZipFile

        self.saved(
            self.upload(
                self.word("{{reference}} {{received_by}} {{receipt_notes}}"),
                kind="receipt",
            )
        )
        self.assertEqual(self.generate("receipt").status_code, 400)
        Delivery.objects.create(
            requisition=self.order.requisition,
            recorded_by=self.admin,
            notes="Saved receiving note",
        )
        response = self.generate("receipt")
        self.assertEqual(response.status_code, 200)
        with ZipFile(BytesIO(response.content)) as archive:
            text = archive.read("word/document.xml").decode()
        self.assertIn("Saved receiving note", text)
        self.assertIn("Actual Author", text)

    def test_pdf_form_is_filled_and_flattened(self):
        from io import BytesIO
        from pypdf import PdfWriter, PdfReader
        from pypdf.generic import (
            DictionaryObject,
            NameObject,
            TextStringObject,
            ArrayObject,
            NumberObject,
        )
        from django.core.files.uploadedfile import SimpleUploadedFile

        writer = PdfWriter()
        page = writer.add_blank_page(width=400, height=200)
        font = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                    NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
                }
            )
        )
        field = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/Widget"),
                    NameObject("/FT"): NameObject("/Tx"),
                    NameObject("/T"): TextStringObject("reference"),
                    NameObject("/Rect"): ArrayObject(
                        [NumberObject(n) for n in [10, 10, 350, 40]]
                    ),
                    NameObject("/DA"): TextStringObject("/Helv 12 Tf 0 g"),
                }
            )
        )
        page[NameObject("/Annots")] = ArrayObject([field])
        writer._root_object[NameObject("/AcroForm")] = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Fields"): ArrayObject([field]),
                    NameObject("/DR"): DictionaryObject(
                        {
                            NameObject("/Font"): DictionaryObject(
                                {NameObject("/Helv"): font}
                            )
                        }
                    ),
                }
            )
        )
        output = BytesIO()
        writer.write(output)
        self.saved(self.upload(SimpleUploadedFile("approved.pdf", output.getvalue())))
        response = self.generate()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        reader = PdfReader(BytesIO(response.content))
        self.assertIn(self.order.reference, reader.pages[0].extract_text())
        self.assertFalse(reader.pages[0].get("/Annots"))

    def test_saved_templates_do_not_wait_for_another_administrator(self):
        response = self.upload()
        self.client.force_authenticate(self.reviewer)
        result = self.client.post(
            f"/api/configuration/changes/{response.data['id']}/review/",
            {"action": "reject", "note": "Needs revision"},
            format="json",
        )
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.generate().status_code, 200)

    def test_generation_requires_procurement_access(self):
        self.client.force_authenticate(
            User.objects.create_user(username="template-general")
        )
        self.assertEqual(self.generate().status_code, 403)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_purchase_order_email_attaches_pdf_not_word_template(self):
        from django.core import mail
        from rest_framework.test import APIRequestFactory
        from requisitions.orders import deliver_purchase_order

        # A saved Word template no longer changes the emailed order.
        self.saved(self.upload())
        self.order.signing_state = "SIGNED"
        self.order.signed_document = b"Signed order"
        from django.contrib.auth.models import Group
        recipients = []
        for role in ("Store Manager", "Finance", "CFO"):
            username = role.lower().replace(" ", "-")
            user = type(self.admin).objects.create_user(username=username, email=f"{username}@example.test")
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            if role != "CFO":
                recipients.append(user.pk)
        self.order.distribution_recipient_ids = recipients
        self.order.save(update_fields=["signing_state", "signed_document", "distribution_recipient_ids"])
        request = APIRequestFactory().post("/orders/dispatch/")
        request.user = self.admin
        deliver_purchase_order(self.order.pk, request)
        self.order.refresh_from_db()
        self.assertEqual(self.order.delivery_status, "SENT")
        self.assertEqual(len(mail.outbox), 1)
        attachment = mail.outbox[0].attachments[0]
        self.assertTrue(attachment.filename.endswith(".pdf"))
        self.assertEqual(attachment.mimetype, "application/pdf")

    def test_contract_document_uses_order_without_inventing_contract_data(self):
        self.saved(self.upload(self.word("{{reference}} {{terms}}"), kind="contract"))
        self.assertEqual(self.generate("contract").status_code, 200)
        self.assertEqual(self.generate("purchase_order").status_code, 400)

    def test_template_is_available_on_its_kampala_effective_date_before_utc_midnight(self):
        with patch("django.utils.timezone.now", return_value=datetime(2026, 1, 1, 22, tzinfo=UTC)):
            self.saved(self.upload(effective="2026-01-02"))
            response = self.generate()
            self.assertEqual(response.status_code, 200, response.data if hasattr(response, "data") else "")

    def test_existing_rules_reappear_in_new_groups_without_copying(self):
        import json

        for tab in ["Requisition controls", "Purchasing policies", "Catalogue rules"]:
            SystemSetting.objects.create(
                key=f"workspace.test.{tab}",
                label=tab,
                value_type="json",
                value=json.dumps(
                    {
                        "tab": tab,
                        "record": {
                            "name": "Saved rule",
                            "scope": "All schools",
                            "owner": "Original author",
                            "value": "Original requirement",
                            "status": "Active",
                        },
                    }
                ),
            )
        response = self.client.get("/api/configuration/workspace/")
        for tab in ["Requisition controls", "Purchasing policies", "Catalogue rules"]:
            self.assertEqual(
                response.data["records"][tab][0]["value"], "Original requirement"
            )
        self.assertEqual(SystemSetting.objects.filter(key__startswith="workspace.test.").count(), 3)


class ProcurementConfigurationAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="config-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(
            username="config-clerk", password="pass12345"
        )

    @requires_auth
    def test_read_requires_authentication(self):
        response = self.client.get("/api/system-settings/")
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    def test_authenticated_non_admin_can_read(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/system-settings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @requires_auth
    def test_non_admin_cannot_write(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            "/api/procurement-rules/",
            {"name": "X", "code": "X", "procurement_method": "direct"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_creates_setting_and_records_audit_and_notification(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {
                "key": "procurement.test_flag",
                "label": "Test Flag",
                "value": "true",
                "value_type": "boolean",
                "group": "procurement",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        from audit.models import AuditLog
        from notifications.models import Notification

        self.assertTrue(
            AuditLog.objects.filter(module="configuration", action="create").exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                event="procurement_config_changed", recipient=self.admin
            ).exists()
        )

    def test_update_creates_change_diff(self):
        self.client.force_authenticate(self.admin)
        setting = SystemSetting.objects.create(
            key="procurement.foo", label="Foo", value="1", value_type="integer"
        )
        response = self.client.patch(
            f"/api/system-settings/{setting.id}/", {"value": "2"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        from audit.models import AuditLog

        log = AuditLog.objects.filter(
            module="configuration", action="update", object_id=str(setting.id)
        ).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.changes["value"]["from"], "1")
        self.assertEqual(log.changes["value"]["to"], "2")

    def test_invalid_boolean_value_is_rejected(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/system-settings/",
            {
                "key": "procurement.bad",
                "label": "Bad",
                "value": "maybe",
                "value_type": "boolean",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("value", response.data)

    def test_procurement_rule_rejects_invalid_amount_band(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/procurement-rules/",
            {
                "name": "Bad Band",
                "code": "BADBAND",
                "procurement_method": "direct",
                "min_amount": "100",
                "max_amount": "10",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("max_amount", response.data)

    @requires_auth
    def test_overview_requires_admin(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(
            self.client.get("/api/configuration/overview/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/configuration/overview/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("counts", response.data)
        self.assertIn("settings", response.data)

    def test_seed_command_is_idempotent(self):
        call_command("seed_procurement_config", verbosity=0)
        call_command("seed_procurement_config", verbosity=0)
        self.assertEqual(ApprovalLevel.objects.count(), 6)
        self.assertEqual(ProcurementRule.objects.count(), 4)
        self.assertEqual(SystemSetting.objects.count(), 21)
        self.assertCountEqual(
            SystemSetting.objects.filter(key__startswith="stores.vendor_score.weight.").values_list(
                "key", "value", "value_type",
            ),
            [
                (f"stores.vendor_score.weight.{criterion}", "1", SystemSetting.ValueType.DECIMAL)
                for criterion in ("delivery_timeliness", "quality", "quantity_accuracy", "documentation")
            ],
        )
        self.assertEqual(WorkflowRoute.objects.count(), 3)

    def test_workflow_route_contains_ordered_stages(self):
        call_command("seed_procurement_config", verbosity=0)
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/workflow-routes/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        goods = next(
            route for route in response.data["results"] if route["code"] == "GOODS"
        )
        self.assertEqual(len(goods["stages"]), 4)
        self.assertEqual(goods["stages"][0]["order"], 1)
        self.assertEqual(
            [stage["approval_level_name"] for stage in goods["stages"]],
            ["Reviewer", "Approver", "Finance", "Procurement"],
        )
        self.assertFalse(any(stage["is_parallel"] for stage in goods["stages"]))
        services = next(route for route in response.data["results"] if route["code"] == "SERVICES")
        self.assertEqual(
            [stage["approval_level_name"] for stage in services["stages"]],
            ["Reviewer", "Approver", "Finance", "Evaluation Committee", "Procurement Manager"],
        )
        emergency = next(route for route in response.data["results"] if route["code"] == "EMERGENCY")
        self.assertFalse(any(stage["is_parallel"] for stage in emergency["stages"]))

    def test_admin_deletes_a_route_unless_requests_are_waiting_on_it(self):
        call_command("seed_procurement_config", verbosity=0)
        goods = WorkflowRoute.objects.get(code="GOODS")
        services = WorkflowRoute.objects.get(code="SERVICES")
        waiting = Requisition.objects.create(title="Waiting", requester=self.user, request_type="goods",
                                             status="SUBMITTED", workflow_route=goods)
        done = Requisition.objects.create(title="Done", requester=self.user, request_type="services",
                                          status="COMPLETED", workflow_route=services)

        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.delete(f"/api/workflow-routes/{services.pk}/").status_code,
                         status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.admin)
        response = self.client.delete(f"/api/workflow-routes/{goods.pk}/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("requests in progress", str(response.data))
        self.assertTrue(WorkflowRoute.objects.filter(pk=goods.pk).exists())

        response = self.client.delete(f"/api/workflow-routes/{services.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(WorkflowRoute.objects.filter(pk=services.pk).exists())
        self.assertFalse(WorkflowRouteStage.objects.filter(route_id=services.pk).exists())
        done.refresh_from_db()
        self.assertIsNone(done.workflow_route_id)  # the request itself is kept
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.DELETE, object_id=str(services.pk)).exists())
        waiting.refresh_from_db()
        self.assertEqual(waiting.workflow_route_id, goods.pk)


class ConfigurationWorkspaceTests(APITestCase):
    def setUp(self):
        from departments.models import Campus, Department, CostCenter

        self.admin = User.objects.create_user(
            username="workspace-proposer", is_staff=True
        )
        self.reviewer = User.objects.create_user(
            username="workspace-reviewer", is_staff=True
        )
        from django.contrib.auth.models import Group
        self.reviewer.groups.add(*[Group.objects.get_or_create(name=name)[0] for name in ["Chief Financial Officer", "Budget Holder", "Finance"]])
        self.clerk = User.objects.create_user(username="workspace-clerk")
        self.client.force_authenticate(self.admin)
        self.campus = Campus.objects.create(
            name="Actual campus", code="ACT", owner=self.reviewer
        )
        self.department = Department.objects.create(
            name="Actual department", code="ACT-D", campus=self.campus.name
        )
        self.centre = CostCenter.objects.create(
            name="Actual centre",
            code="ACT-CC",
            campus=self.campus.name,
            department=self.department,
            owner=self.reviewer,
        )
        today = organisation_today()
        self.today = str(today)
        self.year = FinancialYear.objects.create(
            name=f"FY {today.year}",
            start_date=today.replace(month=1, day=1),
            end_date=today.replace(month=12, day=31),
        )

    def test_deactivated_school_is_not_returned_in_system_admin_organisation_data(self):
        from departments.models import Campus

        inactive = Campus.objects.create(name="Inactive workspace school", code="INACTIVE")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])

        response = self.client.get("/api/configuration/workspace/")

        self.assertEqual(response.status_code, 200, response.data)
        school_ids = {
            row["id"] for row in response.data["records"]["Schools & departments"]
            if row.get("kind") == "School"
        }
        self.assertNotIn(f"campus:{inactive.pk}", school_ids)
        self.assertNotIn(inactive.name, [school["name"] for school in response.data["schools"]])

    def proposal(self, tab="Schools & departments", record=None, effective=None):
        return self.client.post(
            "/api/configuration/changes/",
            {
                "tab": tab,
                "record": record
                or {
                    "id": f"campus:{self.campus.pk}",
                    "name": "Renamed campus",
                    "kind": "School",
                    "scope": self.campus.name,
                    "owner": "Administrator",
                    "value": "Main receiving store",
                    "code": self.campus.code,
                    "details": {"owner_id": self.admin.pk},
                },
                "reason": "Keep the campus directory accurate",
                "effective": str(effective or self.today),
            },
            format="json",
        )

    def submit(self, proposal):
        self.assertEqual(proposal.status_code, 201, proposal.data)
        if proposal.data["status"] in {"Pending review", "Approved"}:
            return proposal.data["id"]
        response = self.client.post(
            f"/api/configuration/changes/{proposal.data['id']}/review/",
            {"action": "submit"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return proposal.data["id"]

    def approve(self, change_id):
        self.client.force_authenticate(self.reviewer)
        change = ConfigurationChange.objects.get(pk=change_id)
        from .services import configuration_requires_approval
        if not configuration_requires_approval(change.tab):
            # Direct-save settings were already applied by the create request.
            self.assertEqual(change.status, ConfigurationChange.Status.APPROVED)
            self.assertFalse(change.required_reviewers.exists())
            from rest_framework.response import Response
            from .serializers import ConfigurationChangeSerializer
            return Response(ConfigurationChangeSerializer(change).data)
        return self.client.post(
            f"/api/configuration/changes/{change_id}/review/",
            {"action": "approve"},
            format="json",
        )

    def test_added_by_is_original_submitter_and_survives_edits(self):
        self.admin.first_name, self.admin.last_name = "Grace", "Author"
        self.admin.save()
        created = self.proposal(
            tab="Requisition controls",
            record={
                "id": "creator-test",
                "name": "Evidence rule",
                "scope": "All schools",
                "owner": "Procurement group",
                "value": "Original rule",
                "status": "Active",
                "details": {"added_by": "Untrusted supplied name"},
            },
        )
        self.assertEqual(self.approve(self.submit(created)).status_code, 200)
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Requisition controls"
        ][0]
        self.assertEqual(row["added_by"], "Grace Author")
        # Another administrator saves an edit; the original creator stays intact.
        edited = self.proposal(
            tab="Requisition controls", record={**row, "value": "Revised rule"}
        )
        edit_id = self.submit(edited)
        self.client.force_authenticate(self.admin)
        approved = self.approve(edit_id)
        self.assertEqual(approved.status_code, 200, approved.data)
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Requisition controls"
        ][0]
        self.assertEqual(row["value"], "Revised rule")
        self.assertEqual(row["added_by"], "Grace Author")

    def scheduled_rule(self):
        from .services import organisation_today

        self.client.force_authenticate(self.admin)
        tomorrow = organisation_today() + timedelta(days=1)
        proposal = self.proposal(
            tab="Sourcing thresholds",
            effective=tomorrow,
            record={
                "id": "scheduled-method",
                "name": "Scheduled sourcing method",
                "scope": "All schools",
                "owner": "Unassigned",
                "value": "Approved method",
                "status": "Active",
                "min": "0",
                "max": "100",
                "method": "direct",
                "quotes": 1,
            },
        )
        change_id = self.submit(proposal)
        self.assertEqual(self.approve(change_id).status_code, 200)
        return ProcurementRule.objects.get(name="Scheduled sourcing method"), tomorrow

    def test_future_setting_activates_without_changing_creator(self):
        from .services import activate_due_configurations, organisation_today

        tomorrow = organisation_today() + timedelta(days=1)
        proposal = self.proposal(
            tab="Contracts",
            effective=tomorrow,
            record={
                "id": "scheduled-contract-rule",
                "name": "Future contract requirement",
                "scope": "All schools",
                "owner": "Unassigned",
                "value": "Saved condition",
            },
        )
        self.assertEqual(self.approve(self.submit(proposal)).status_code, 200)
        setting = SystemSetting.objects.get(label="Future contract requirement")
        self.assertEqual(setting.cast_value()["record"]["status"], "Inactive")
        self.assertEqual(activate_due_configurations(today=tomorrow), 1)
        setting.refresh_from_db()
        self.assertEqual(setting.cast_value()["record"]["status"], "Active")
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Contracts"
        ][0]
        self.assertEqual(row["added_by"], self.admin.username)

    def test_admin_saved_rule_activates_on_its_effective_date_without_review(self):
        from .services import activate_due_configurations, organisation_today

        tomorrow = organisation_today() + timedelta(days=1)
        proposal = self.proposal(
            tab="Contracts",
            effective=tomorrow,
            record={
                "id": "pending-contract-rule",
                "name": "Unapproved requirement",
                "scope": "All schools",
                "owner": "Unassigned",
                "value": "Pending condition",
            },
        )
        self.assertEqual(proposal.status_code, 201)
        self.assertEqual(proposal.data["status"], "Approved")
        self.assertEqual(activate_due_configurations(today=tomorrow), 1)
        self.assertTrue(
            SystemSetting.objects.filter(label="Unapproved requirement").exists()
        )

    def test_future_rule_is_approved_inactive_then_activates_once(self):
        from .services import activate_due_configurations

        rule, tomorrow = self.scheduled_rule()
        self.assertFalse(rule.is_active)
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Sourcing thresholds"
        ][0]
        self.assertEqual(row["status"], "Inactive")
        self.assertEqual(row["details"]["effective_from"], str(tomorrow))
        self.assertEqual(
            activate_due_configurations(today=tomorrow - timedelta(days=1)), 0
        )
        self.assertEqual(activate_due_configurations(today=tomorrow), 1)
        self.assertEqual(activate_due_configurations(today=tomorrow), 0)
        rule.refresh_from_db()
        self.assertTrue(rule.is_active)

    def test_future_rule_activates_at_kampala_midnight_before_utc_midnight(self):
        from .services import activate_due_configurations

        with patch("django.utils.timezone.now", return_value=datetime(2026, 1, 1, 22, tzinfo=UTC)):
            self.assertEqual(organisation_today(), date(2026, 1, 2))
            rule, effective = self.scheduled_rule()
            self.assertEqual(effective, date(2026, 1, 3))
            self.assertFalse(rule.is_active)
            self.assertEqual(activate_due_configurations(), 0)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 1, 2, 21, tzinfo=UTC)):
            self.assertEqual(activate_due_configurations(), 1)
            rule.refresh_from_db()
            self.assertTrue(rule.is_active)
            self.assertEqual(activate_due_configurations(), 0)

    def test_edit_can_disable_future_rule_without_later_reactivation(self):
        from .services import activate_due_configurations

        rule, tomorrow = self.scheduled_rule()
        self.client.force_authenticate(self.admin)
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Sourcing thresholds"
        ][0]
        row["details"]["manually_inactive"] = True
        proposal = self.proposal(tab="Sourcing thresholds", record=row)
        self.assertEqual(self.approve(self.submit(proposal)).status_code, 200)
        self.assertEqual(activate_due_configurations(today=tomorrow), 0)
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)

    def test_new_rule_state_is_date_driven_not_supplied_status(self):
        proposal = self.proposal(
            tab="Contracts",
            record={
                "id": "date-driven",
                "name": "Date controlled rule",
                "scope": "All schools",
                "owner": "Unassigned",
                "value": "Saved rule",
                "status": "Inactive",
                "details": {"manually_inactive": True},
            },
        )
        self.assertEqual(self.approve(self.submit(proposal)).status_code, 200)
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Contracts"
        ][0]
        self.assertEqual(row["status"], "Active")
        self.assertFalse(row["details"]["manually_inactive"])

    def test_activation_rechecks_overlapping_sourcing_bands(self):
        from .services import activate_due_configurations

        rule, tomorrow = self.scheduled_rule()
        ProcurementRule.objects.create(
            name="Current band",
            code="CURRENT",
            min_amount=0,
            max_amount=100,
            procurement_method="direct",
        )
        self.assertEqual(activate_due_configurations(today=tomorrow), 0)
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        row = next(
            row
            for row in self.client.get("/api/configuration/workspace/").data["records"][
                "Sourcing thresholds"
            ]
            if row["id"] == f"procurement:{rule.pk}"
        )
        self.assertTrue(row["details"]["activation_error"])

    def test_api_activates_due_approved_rules_before_reads(self):
        from unittest.mock import patch

        rule, tomorrow = self.scheduled_rule()
        with patch("configuration.services.organisation_today", return_value=tomorrow):
            self.client.get("/api/procurement-rules/")
        rule.refresh_from_db()
        self.assertTrue(rule.is_active)

    def test_deleted_scheduled_rule_does_not_break_activation(self):
        from .services import activate_due_configurations

        rule, tomorrow = self.scheduled_rule()
        rule.delete()
        self.assertEqual(activate_due_configurations(today=tomorrow), 0)

    def test_legacy_setting_creation_uses_original_proposal(self):
        created = self.proposal(
            tab="Contracts",
            record={
                "id": "legacy-creator",
                "name": "Contract requirement",
                "scope": "All schools",
                "owner": "Contract owner",
                "value": "Saved requirement",
                "status": "Active",
            },
        )
        change_id = self.submit(created)
        self.assertEqual(self.approve(change_id).status_code, 200)
        change = ConfigurationChange.objects.get(pk=change_id)
        change.record.pop("_created_record_id")
        change.record.pop("_added_by")
        change.save()
        row = self.client.get("/api/configuration/workspace/").data["records"][
            "Contracts"
        ][0]
        self.assertEqual(row["added_by"], self.admin.username)

    def test_organisation_creator_is_distinct_from_head_and_missing_is_empty(self):
        self.campus.created_by = self.admin
        self.campus.save()
        rows = self.client.get("/api/configuration/workspace/").data["records"][
            "Schools & departments"
        ]
        school = next(row for row in rows if row["id"] == f"campus:{self.campus.pk}")
        department = next(
            row for row in rows if row["id"] == f"department:{self.department.pk}"
        )
        self.assertEqual(school["added_by"], self.admin.username)
        self.assertEqual(school["owner"], self.reviewer.username)
        self.assertEqual(department["added_by"], "")

    def test_shared_department_assignments_are_approved_and_appear_under_each_school(self):
        from departments.models import Campus

        second = Campus.objects.create(name="Second school", code="SECOND", owner=self.reviewer)
        proposal = self.proposal(record={
            "id": f"department:{self.department.pk}", "name": self.department.name,
            "kind": "Department", "scope": self.campus.name, "owner": "Unassigned",
            "value": "Shared department", "code": self.department.code,
            "details": {"campus_ids": [self.campus.pk, second.pk]},
        })
        change_id = self.submit(proposal)
        self.assertFalse(self.department.campuses.exists())
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        workspace = self.client.get("/api/configuration/workspace/")
        self.assertEqual(workspace.status_code, 200, workspace.data)
        for school in workspace.data["schools"]:
            self.assertEqual(school["departments"][0]["id"], f"department:{self.department.pk}")
        second_tree = next(school for school in workspace.data["schools"] if school["name"] == second.name)
        self.assertEqual(second_tree["departments"][0]["centres"], [])

    def test_preexisting_department_proposals_survive_school_assignment_backfill(self):
        proposal = self.proposal(record={
            "id": f"department:{self.department.pk}", "name": self.department.name,
            "kind": "Department", "scope": self.campus.name, "owner": "Unassigned",
            "value": "Updated description", "code": self.department.code, "details": {},
        })
        self.assertEqual(proposal.status_code, 201, proposal.data)
        change = ConfigurationChange.objects.get(pk=proposal.data["id"])
        change.before.pop("campus_ids")
        change.save(update_fields=["before"])
        self.department.campuses.add(self.campus)
        response = self.approve(self.submit(proposal))
        self.assertEqual(response.status_code, 200, response.data)

    def test_workspace_reads_existing_records_and_no_sample_financial_balances(self):
        response = self.client.get("/api/configuration/workspace/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["schools"][0]["name"], self.campus.name)
        self.assertEqual(response.data["records"]["Cost centres"][0]["budget"], None)
        self.assertEqual(response.data["records"]["Cost centres"][0]["spent"], None)
        self.assertEqual(response.data["records"]["Notifications"], [])

    def test_proposal_is_persistent_but_does_not_mutate_business_record(self):
        response = self.proposal()
        self.assertEqual(response.status_code, 201, response.data)
        self.campus.refresh_from_db()
        self.assertEqual(self.campus.name, "Actual campus")
        self.assertEqual(ConfigurationChange.objects.get().proposed_by, self.admin)
        self.assertEqual(
            self.client.get("/api/configuration/workspace/").data["summary"]["drafts"],
            0,
        )

    def test_independent_approval_applies_existing_model_and_audits(self):
        from audit.models import AuditLog

        change_id = self.submit(self.proposal())
        result = self.approve(change_id)
        self.assertEqual(result.status_code, 200, result.data)
        self.campus.refresh_from_db()
        self.department.refresh_from_db()
        self.centre.refresh_from_db()
        self.assertEqual(self.campus.name, "Renamed campus")
        self.assertEqual(self.department.campus, "Renamed campus")
        self.assertEqual(self.centre.campus, "Renamed campus")
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                object_type="departments.School",
                action="update",
            ).exists()
        )

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_self_approval_is_rejected_when_access_is_enforced(self):
        change_id = self.submit(self.proposal())
        result = self.client.post(
            f"/api/configuration/changes/{change_id}/review/",
            {"action": "approve"},
            format="json",
        )
        self.assertEqual(result.status_code, 403)
        self.assertEqual(ConfigurationChange.objects.get().status, "Pending review")

    def test_stale_proposal_cannot_overwrite_another_teams_update(self):
        change_id = self.submit(self.proposal())
        self.campus.address = "Another team's update"
        self.campus.save()
        self.assertEqual(self.approve(change_id).status_code, 400)
        self.campus.refresh_from_db()
        self.assertEqual(self.campus.address, "Another team's update")

    def test_school_creation_does_not_require_reason_and_keeps_creator_separate_from_head(self):
        from departments.models import School as Campus
        response = self.client.post('/api/configuration/changes/', {
            'tab': 'Schools & departments', 'effective': self.today,
            'record': {'id': 'new-school', 'kind': 'School', 'name': 'Created school', 'scope': 'All schools', 'owner': 'Unassigned', 'value': 'Delivery point', 'details': {'owner_id': self.reviewer.pk}},
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        result = self.approve(self.submit(response))
        self.assertEqual(result.status_code, 200, result.data)
        school = Campus.objects.get(name='Created school')
        self.assertEqual(school.created_by, self.admin)
        self.assertEqual(school.owner, self.reviewer)
        self.assertTrue(school.code.startswith('SCH-'))
        workspace = self.client.get('/api/configuration/workspace/').data
        row = next(row for row in workspace['records']['Schools & departments'] if row['name'] == school.name)
        self.assertEqual(row['details']['added_by'], self.admin.get_full_name() or self.admin.username)
        self.assertEqual(row['details']['effective_from'], self.today)

    def test_workspace_identity_is_current_account_not_record_owner(self):
        self.admin.first_name = 'Current'
        self.admin.last_name = 'Editor'
        self.admin.save(update_fields=['first_name', 'last_name'])
        self.client.force_authenticate(self.admin)
        response = self.client.get('/api/configuration/workspace/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['current_user_name'], 'Current Editor')
        change = self.proposal()
        self.assertEqual(change.status_code, 201, change.data)
        self.assertEqual(change.data['proposed_by'], self.admin.pk)
        self.assertEqual(change.data['proposed_by_name'], 'Current Editor')

    def test_school_edit_requires_reason(self):
        response = self.client.post('/api/configuration/changes/', {
            'tab': 'Schools & departments', 'effective': self.today,
            'record': {'id': f'campus:{self.campus.pk}', 'kind': 'School', 'name': self.campus.name, 'scope': self.campus.name, 'owner': 'Unassigned', 'value': '', 'code': self.campus.code},
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('reason', response.data)

    def test_approved_school_activates_with_effective_date_retained(self):
        from datetime import timedelta

        effective = organisation_today() + timedelta(days=1)
        change_id = self.submit(self.proposal())
        ConfigurationChange.objects.filter(pk=change_id).update(effective=effective)
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.campus.refresh_from_db()
        self.assertTrue(self.campus.is_active)
        self.assertFalse(self.campus.activation_pending)
        self.assertEqual(self.campus.effective_from, effective)

    def test_read_only_identity_area_cannot_create_proposals(self):
        response = self.proposal(tab="User references")
        self.assertEqual(response.status_code, 400)

    def test_cost_centre_allocation_is_written_to_the_existing_centre(self):
        result = self.proposal(
            tab="Cost centres",
            record={
                "id": f"costcenter:{self.centre.pk}",
                "name": self.centre.name,
                "scope": self.campus.name,
                "owner": "Administrator",
                "value": self.department.name,
                "code": self.centre.code,
                "budget": "2500000.00",
                "details": {
                    "department_id": self.department.pk,
                    "owner_id": self.reviewer.pk,
                    "financial_year_id": self.year.pk,
                },
            },
        )
        change_id = self.submit(result)
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            str(BudgetAllocation.objects.get(cost_center=self.centre).amount),
            "2500000.00",
        )

    def test_budget_lines_cannot_exceed_allocation(self):
        allocation = BudgetAllocation.objects.create(
            cost_center=self.centre, financial_year=self.year, amount=100
        )
        result = self.proposal(
            tab="Budget lines",
            record={
                "id": "new-line",
                "name": "Oversized line",
                "scope": self.campus.name,
                "owner": "Finance",
                "value": "Teaching materials",
                "code": "LINE-1",
                "budget": 101,
                "details": {"allocation_id": allocation.pk},
            },
        )
        self.assertEqual(result.status_code, 400, result.data)

    def test_evaluation_weights_and_credentials_are_validated_on_server(self):
        record = {
            "id": "policy",
            "name": "Evaluation",
            "scope": "All schools",
            "owner": "Procurement",
            "value": "Criteria",
            "details": {"weights": [{"name": "Quality", "weight": 90}]},
        }
        self.assertEqual(
            self.proposal(tab="Evaluation criteria", record=record).status_code, 400
        )
        record["details"] = {"password": "must-not-be-stored"}
        self.assertEqual(
            self.proposal(tab="SAGE integration", record=record).status_code, 400
        )

    def test_reject_requires_reason_and_does_not_apply(self):
        change_id = self.submit(self.proposal())
        self.client.force_authenticate(self.reviewer)
        url = f"/api/configuration/changes/{change_id}/review/"
        self.assertEqual(
            self.client.post(url, {"action": "reject"}, format="json").status_code, 400
        )
        response = self.client.post(
            url,
            {"action": "reject", "note": "Correct the receiving location first"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.campus.refresh_from_db()
        self.assertEqual(self.campus.name, "Actual campus")

    def test_simulator_uses_live_rules_and_reports_missing_routes(self):
        ProcurementRule.objects.create(
            name="Live direct rule",
            code="LIVE",
            procurement_method="direct",
            min_amount=0,
            max_amount=None,
        )
        response = self.client.post(
            "/api/configuration/simulate/",
            {"amount": 100, "available": 200},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["blocked"])
        self.assertIn("route", response.data["reason"])

    def test_simulator_uses_actual_approval_stages(self):
        from .models import WorkflowRouteStage

        ProcurementRule.objects.create(
            name="Live direct rule",
            code="LIVE",
            procurement_method="direct",
            min_amount=0,
            max_amount=None,
        )
        route = WorkflowRoute.objects.create(name="Live route", code="LIVE")
        level = ApprovalLevel.objects.create(
            name="Actual Finance", order=1, role="Finance"
        )
        WorkflowRouteStage.objects.create(
            route=route, name="Actual financial review", order=1, approval_level=level
        )
        response = self.client.post(
            "/api/configuration/simulate/",
            {"amount": 100, "available": 200},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["blocked"])
        self.assertIn("Actual financial review", response.data["steps"])

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_anonymous_configuration_never_uses_first_active_person(self):
        self.client.force_authenticate(user=None)
        workspace = self.client.get('/api/configuration/workspace/')
        self.assertIn(workspace.status_code, (401, 403), workspace.data)
        self.assertFalse(ConfigurationChange.objects.exists())

    def test_non_admin_is_blocked_when_auth_enforced(self):
        from django.test import override_settings

        self.client.force_authenticate(self.clerk)
        with override_settings(PMS_OPEN_ACCESS=False):
            self.assertEqual(
                self.client.get("/api/configuration/workspace/").status_code, 403
            )
            self.assertEqual(self.proposal().status_code, 403)

    def test_existing_open_access_behavior_is_preserved(self):
        from django.test import override_settings

        self.client.force_authenticate(self.clerk)
        with override_settings(PMS_OPEN_ACCESS=True):
            self.assertEqual(self.proposal().status_code, 403)
            self.assertFalse(ConfigurationChange.objects.exists())

    def test_notification_preview_is_persisted_only_when_explicitly_sent(self):
        from notifications.models import Notification

        payload = {
            "subject": "Hello {{recipient}}",
            "body": "Review {reference}",
            "context": {"recipient": "Reviewer", "reference": "PR-1"},
        }
        response = self.client.post(
            "/api/configuration/notification-preview/", payload, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["subject"], "Hello Reviewer")
        self.assertEqual(response.data["body"], "Review PR-1")
        self.assertFalse(
            Notification.objects.filter(related_type="configuration.preview").exists()
        )
        response = self.client.post(
            "/api/configuration/notification-preview/",
            {**payload, "send": True},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(
            Notification.objects.get(related_type="configuration.preview").recipient,
            self.admin,
        )
        self.assertEqual(
            len(self.client.get("/api/configuration/notification-preview/").data), 1
        )
        self.client.force_authenticate(self.reviewer)
        self.assertEqual(
            self.client.get("/api/configuration/notification-preview/").data, []
        )

    def test_notification_cannot_be_sent_with_unresolved_placeholders(self):
        response = self.client.post(
            "/api/configuration/notification-preview/",
            {"subject": "Test", "body": "Hello {{missing}}", "send": True},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)

    def test_each_native_configuration_area_applies_to_its_existing_model(self):
        from catalogue.models import CatalogueCategory
        from notifications.models import NotificationRule, NotificationTemplate
        from .models import BudgetLine, EscalationRule
        from approvals.models import Delegation

        allocation = BudgetAllocation.objects.create(
            cost_center=self.centre, financial_year=self.year, amount=10000
        )
        level = ApprovalLevel.objects.create(
            name="Existing Finance", order=1, role="Finance"
        )
        base = {
            "id": "new-record",
            "scope": self.campus.name,
            "owner": "Finance",
            "value": "Configuration justification",
            "status": "Active",
        }
        cases = [
            (
                "Schools & departments",
                {
                    "name": "New department",
                    "kind": "Department",
                    "code": "NEW-D",
                    "details": {},
                },
                "departments.Department",
            ),
            (
                "Catalogue & categories",
                {
                    "name": "New goods category",
                    "code": "NEW-CAT",
                    "details": {"type": "goods"},
                },
                CatalogueCategory,
            ),
            (
                "Sourcing thresholds",
                {
                    "name": "New sourcing band",
                    "code": "NEW-BAND",
                    "min": 0,
                    "max": None,
                    "method": "rfq",
                    "quotes": 3,
                },
                ProcurementRule,
            ),
            (
                "Budget lines",
                {
                    "name": "New budget line",
                    "code": "NEW-LINE",
                    "budget": 500,
                    "details": {"allocation_id": allocation.pk, "gl_code": "GL-1"},
                },
                BudgetLine,
            ),
            (
                "Approval levels",
                {
                    "name": "New board level",
                    "owner": "Evaluation Board",
                    "details": {"order": 2},
                },
                ApprovalLevel,
            ),
            (
                "Approval matrix",
                {
                    "name": "New route",
                    "code": "NEW-ROUTE",
                    "details": {
                        "requisition_type": "goods",
                        "stages": [
                            {
                                "name": "Finance review",
                                "order": 1,
                                "approval_level": level.pk,
                                "is_parallel": False,
                                "is_required": True,
                            }
                        ],
                    },
                },
                WorkflowRoute,
            ),
            (
                "Delegation",
                {
                    "name": "Finance absence cover",
                    "details": {
                        "delegator_id": self.admin.pk,
                        "delegate_id": self.reviewer.pk,
                        "start_date": self.today,
                        "end_date": self.today,
                    },
                },
                Delegation,
            ),
            (
                "Escalation",
                {
                    "name": "Finance deadline",
                    "deadline": 12,
                    "details": {"approval_level_id": level.pk},
                },
                EscalationRule,
            ),
            (
                "Notifications",
                {
                    "name": "New approval message",
                    "value": "Review {reference}",
                    "details": {
                        "event": "approval_request",
                        "channel": "in_app",
                        "subject": "Review requested",
                        "body": "Review {reference}",
                    },
                },
                NotificationTemplate,
            ),
            (
                "Budget controls",
                {
                    "name": "Budget protection",
                    "details": {"warning": 75, "blockInsufficient": True},
                },
                SystemSetting,
            ),
            (
                "Qualification",
                {
                    "name": "Qualification policy",
                    "details": {"scorePass": 80, "expiryDays": 14},
                },
                SystemSetting,
            ),
            (
                "Evaluation criteria",
                {
                    "name": "Published criteria",
                    "details": {
                        "weights": [
                            {"name": "Quality", "weight": 60},
                            {"name": "Cost", "weight": 40},
                        ]
                    },
                },
                SystemSetting,
            ),
        ]
        from django.apps import apps

        for tab, data, model in cases:
            with self.subTest(tab=tab):
                model = apps.get_model(model) if isinstance(model, str) else model
                count = model.objects.count()
                self.client.force_authenticate(self.admin)
                change_id = self.submit(self.proposal(tab=tab, record={**base, **data}))
                response = self.approve(change_id)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(model.objects.count(), count + 1)
        template = NotificationTemplate.objects.get(name="New approval message")
        self.client.force_authenticate(self.admin)
        change_id = self.submit(
            self.proposal(
                tab="Notification delivery",
                record={
                    **base,
                    "name": "Notify Finance",
                    "value": "Finance",
                    "details": {
                        "event": "approval_request",
                        "template_id": template.pk,
                    },
                },
            )
        )
        self.assertEqual(self.approve(change_id).status_code, 200)
        self.assertEqual(
            NotificationRule.objects.get(name="Notify Finance").template, template
        )
        workspace = self.client.get("/api/configuration/workspace/").data
        self.assertEqual(
            workspace["records"]["Budget controls"][0]["details"]["warning"], 75
        )

    def test_closed_year_allocations_are_rejected(self):
        self.year.is_closed = True
        self.year.save()
        response = self.proposal(
            tab="Cost centres",
            record={
                "id": f"costcenter:{self.centre.pk}",
                "name": self.centre.name,
                "scope": self.campus.name,
                "owner": "Finance",
                "value": "Budget",
                "code": self.centre.code,
                "budget": 100,
                "details": {
                    "department_id": self.department.pk,
                    "financial_year_id": self.year.pk,
                },
            },
        )
        self.assertEqual(response.status_code, 400, response.data)

    def test_malformed_stage_and_policy_payloads_return_validation_errors(self):
        base = {
            "id": "invalid-json-shape",
            "name": "Invalid configuration",
            "scope": "All schools",
            "owner": "Finance",
            "value": "Control",
            "code": "BAD-JSON",
        }
        cases = [
            ("Approval matrix", {"stages": "not-a-list"}),
            (
                "Approval matrix",
                {"stages": [{"name": "Stage", "order": "bad", "approval_level": None}]},
            ),
            ("Evaluation criteria", {"weights": ["not-an-object"]}),
            ("Budget controls", {"warning": "not-a-number"}),
            ("Qualification", {"requirements": ["not-an-object"]}),
        ]
        for tab, details in cases:
            with self.subTest(tab=tab, details=details):
                response = self.proposal(tab=tab, record={**base, "details": details})
                self.assertEqual(response.status_code, 400, response.data)

    def test_review_editor_body_change_updates_the_native_template(self):
        from notifications.models import NotificationTemplate

        template = NotificationTemplate.objects.create(
            name="Editable message", event="general", body_template="Old body"
        )
        change_id = self.submit(
            self.proposal(
                tab="Notifications",
                record={
                    "id": f"template:{template.pk}",
                    "name": template.name,
                    "scope": "All schools",
                    "owner": "System Administrator",
                    "value": "Updated message body",
                    "details": {
                        "event": "general",
                        "channel": "in_app",
                        "body": "Old body",
                        "subject": "Updated subject",
                    },
                },
            )
        )
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        template.refresh_from_db()
        self.assertEqual(template.body_template, "Updated message body")

    def test_overlapping_financial_years_are_rejected(self):
        response = self.proposal(
            tab="Financial years",
            record={
                "id": "new-year",
                "name": "Overlap",
                "scope": "All schools",
                "owner": "Finance",
                "value": "Year",
                "details": {"start_date": self.today, "end_date": self.today},
            },
        )
        self.assertEqual(response.status_code, 400, response.data)


    def test_school_is_sent_directly_to_cfo_without_creating_school(self):
        response = self.proposal(record={"id": "new-school", "kind": "School", "name": "Pending school", "scope": "All schools", "owner": "Unassigned", "value": "Delivery address"})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], "Pending review")
        self.assertTrue(response.data["record"]["code"].startswith("SCH-"))
        change = ConfigurationChange.objects.get(pk=response.data['id'])
        self.assertEqual(list(change.required_reviewers.all()), [self.reviewer])
        from departments.models import School
        self.assertFalse(School.objects.filter(name='Pending school').exists())
        from notifications.models import Notification
        self.assertTrue(Notification.objects.filter(recipient=self.reviewer, related_type='configuration.ConfigurationChange', related_id=str(change.pk)).exists())
        self.client.force_authenticate(self.reviewer)
        queue = self.client.get('/api/configuration/changes/', {'assigned':'true', 'status':'Pending review'})
        self.assertEqual(queue.status_code, 200, queue.data)
        self.assertTrue(queue.data['results'][0]['can_review'])

    def test_code_preview_is_stable_until_submission_and_released_after_rejection(self):
        from .models import RecordCodeSequence
        path = '/api/configuration/codes/?kind=school'
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['code'], 'SCH-0001')
        self.assertEqual(self.client.get(path).data, first.data)
        self.assertFalse(RecordCodeSequence.objects.exists())
        payload = {"id":"preview-school", "kind":"School", "name":"Preview school", "scope":"All schools", "owner":"Unassigned", "value":"Address", "code":first.data['code']}
        sent = self.proposal(record=payload)
        self.assertEqual(sent.status_code, 201, sent.data)
        self.assertEqual(sent.data['record']['code'], first.data['code'])
        self.assertEqual(self.client.get(path).data['code'], 'SCH-0002')
        other = self.proposal(record={**payload, 'id':'second-school', 'name':'Second submitted school', 'code':'SCH-0002'})
        self.assertEqual(other.status_code, 201, other.data)
        stale = self.proposal(record={**payload, 'id':'stale-school', 'name':'Stale form school'})
        self.assertEqual(stale.status_code, 400, stale.data)
        self.assertEqual(ConfigurationChange.objects.count(), 2)
        self.client.force_authenticate(self.reviewer)
        rejected = self.client.post(f"/api/configuration/changes/{sent.data['id']}/review/", {'action':'reject','note':'Not ready'}, format='json')
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.assertEqual(self.client.get(path).data['code'], 'SCH-0001')
        self.assertEqual(ConfigurationChange.objects.get(pk=other.data['id']).record['code'], 'SCH-0002')

    def test_submission_ignores_abandoned_form_reservations(self):
        from .models import RecordCodeSequence
        RecordCodeSequence.objects.create(prefix='SCH', value=25)
        response = self.proposal(record={"id":"new-school", "kind":"School", "name":"First saved school", "scope":"All schools", "owner":"Unassigned", "value":"Address"})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['record']['code'], 'SCH-0001')

    @override_settings(PMS_OPEN_ACCESS=False)
    def test_only_assigned_cfo_can_review_school_even_without_staff_access(self):
        response = self.proposal()
        change_id = response.data['id']
        self.client.force_authenticate(self.clerk)
        self.assertEqual(self.client.post(f'/api/configuration/changes/{change_id}/review/', {'action':'approve'}, format='json').status_code, 403)
        self.reviewer.is_staff = False
        self.reviewer.save(update_fields=['is_staff'])
        approved = self.approve(change_id)
        self.assertEqual(approved.status_code, 200, approved.data)

    def test_missing_approver_rolls_back_submission_and_code_counter(self):
        from .models import RecordCodeSequence
        self.reviewer.groups.clear()
        before = list(RecordCodeSequence.objects.values_list('prefix', 'value'))
        response = self.proposal(record={"id":"new-school", "kind":"School", "name":"Cannot send", "scope":"All schools", "owner":"Unassigned", "value":"Address"})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(ConfigurationChange.objects.exists())
        self.assertEqual(list(RecordCodeSequence.objects.values_list('prefix', 'value')), before)

    def test_rejecting_new_school_clears_code_without_creating_school(self):
        response = self.proposal(record={"id":"new-school", "kind":"School", "name":"Rejected school", "scope":"All schools", "owner":"Unassigned", "value":"Address"})
        self.assertEqual(response.status_code, 201, response.data)
        self.client.force_authenticate(self.reviewer)
        rejected = self.client.post(f"/api/configuration/changes/{response.data['id']}/review/", {'action':'reject', 'note':'School is not ready'}, format='json')
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.assertEqual(rejected.data['record']['code'], '')
        from departments.models import School
        self.assertFalse(School.objects.filter(name='Rejected school').exists())

    def test_shared_department_requires_each_assigned_school_head(self):
        from departments.models import School, Department
        second_head = User.objects.create_user(username='second-school-head')
        second = School.objects.create(name='Second school', code='SECOND', owner=second_head)
        response = self.proposal(record={"id":"new-department", "kind":"Department", "name":"New shared department", "scope":self.campus.name, "owner":"Unassigned", "value":"Description", "details":{"campus_ids":[self.campus.pk,second.pk]}})
        self.assertEqual(response.status_code, 201, response.data)
        change_id = response.data['id']
        self.assertEqual(self.approve(change_id).status_code, 200)
        self.assertEqual(ConfigurationChange.objects.get(pk=change_id).status, 'Pending review')
        self.assertFalse(Department.objects.filter(name='New shared department').exists())
        self.client.force_authenticate(self.clerk)
        denied = self.client.post(f'/api/configuration/changes/{change_id}/review/', {'action':'approve'}, format='json')
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(second_head)
        approved = self.client.post(f'/api/configuration/changes/{change_id}/review/', {'action':'approve'}, format='json')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['status'], 'Approved')
        self.assertTrue(Department.objects.get(name='New shared department').is_active)


class FinancialPeriodTests(APITestCase):
    def setUp(self):
        self.today = organisation_today()
        self.admin = User.objects.create_user(
            username="financial-period-admin", password="test-pass", is_staff=True
        )
        self.client.force_authenticate(self.admin)

    def year_payload(
        self, *, code="TEST-YEAR", start_date=None, end_date=None, parent=None
    ):
        return {
            "name": "Test financial year",
            "code": code,
            "kind": FinancialPeriod.Kind.FINANCIAL_YEAR,
            "parent": parent,
            "start_date": (start_date or self.today - timedelta(days=30)).isoformat(),
            "end_date": (end_date or self.today + timedelta(days=30)).isoformat(),
        }

    def create_year(self, *, code="TEST-YEAR", start_date=None, end_date=None):
        return FinancialPeriod.objects.create(
            name="Test financial year",
            code=code,
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=start_date or self.today - timedelta(days=30),
            end_date=end_date or self.today + timedelta(days=30),
        )

    def test_start_date_must_precede_end_date(self):
        payload = self.year_payload(
            start_date=self.today,
            end_date=self.today,
        )
        serializer = FinancialPeriodSerializer(data=payload)
        self.assertFalse(serializer.is_valid())
        self.assertIn("start_date", serializer.errors)

        period = FinancialPeriod(
            name=payload["name"],
            code=payload["code"],
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today,
            end_date=self.today,
        )
        with self.assertRaises(ValidationError):
            period.full_clean()

    def test_budget_period_and_financial_year_parent_rules(self):
        year = self.create_year(code="PARENT-YEAR")
        budget_parent = FinancialPeriod.objects.create(
            name="Nested budget period",
            code="BUDGET-PARENT",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=self.today - timedelta(days=10),
            end_date=self.today + timedelta(days=10),
        )

        missing_parent = FinancialPeriodSerializer(
            data={
                "name": "Term without parent",
                "code": "NO-PARENT-TERM",
                "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                "start_date": (self.today - timedelta(days=2)).isoformat(),
                "end_date": (self.today + timedelta(days=2)).isoformat(),
            }
        )
        self.assertFalse(missing_parent.is_valid())
        self.assertIn("parent", missing_parent.errors)

        wrong_parent = FinancialPeriodSerializer(
            data={
                "name": "Term with non-year parent",
                "code": "WRONG-PARENT-TERM",
                "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                "parent": budget_parent.pk,
                "start_date": (self.today - timedelta(days=2)).isoformat(),
                "end_date": (self.today + timedelta(days=2)).isoformat(),
            }
        )
        self.assertFalse(wrong_parent.is_valid())
        self.assertIn("parent", wrong_parent.errors)

        year_with_parent = FinancialPeriodSerializer(
            data=self.year_payload(code="YEAR-WITH-PARENT", parent=year.pk)
        )
        self.assertFalse(year_with_parent.is_valid())
        self.assertIn("parent", year_with_parent.errors)

    def test_budget_period_must_fit_inside_parent_dates(self):
        year = self.create_year(code="TERM-BOUNDARY-YEAR")
        serializer = FinancialPeriodSerializer(
            data={
                "name": "Out of range term",
                "code": "OUT-OF-RANGE-TERM",
                "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
                "parent": year.pk,
                "start_date": (year.start_date - timedelta(days=1)).isoformat(),
                "end_date": (self.today + timedelta(days=1)).isoformat(),
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("__all__", serializer.errors)

        period = FinancialPeriod(
            name="Out of range term",
            code="OUT-OF-RANGE-MODEL-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=year.start_date - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
        )
        with self.assertRaises(ValidationError):
            period.full_clean()

    def test_financial_years_and_sibling_terms_cannot_overlap(self):
        existing_year = self.create_year(code="OVERLAP-YEAR")
        overlapping_year = FinancialPeriodSerializer(
            data=self.year_payload(
                code="OVERLAPPING-YEAR",
                start_date=self.today - timedelta(days=5),
                end_date=self.today + timedelta(days=40),
            )
        )
        self.assertFalse(overlapping_year.is_valid())
        with self.assertRaises(ValidationError):
            FinancialPeriod(
                name="Overlapping financial year",
                code="OVERLAPPING-MODEL-YEAR",
                kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
                start_date=self.today - timedelta(days=5),
                end_date=self.today + timedelta(days=40),
            ).full_clean()

        term = FinancialPeriod.objects.create(
            name="Existing term",
            code="EXISTING-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=existing_year,
            start_date=self.today - timedelta(days=10),
            end_date=self.today + timedelta(days=10),
        )
        overlapping_term_data = {
            "name": "Overlapping term",
            "code": "OVERLAPPING-TERM",
            "kind": FinancialPeriod.Kind.BUDGET_PERIOD,
            "parent": existing_year.pk,
            "start_date": (self.today + timedelta(days=5)).isoformat(),
            "end_date": (self.today + timedelta(days=20)).isoformat(),
        }
        overlapping_term = FinancialPeriodSerializer(data=overlapping_term_data)
        self.assertFalse(overlapping_term.is_valid())
        with self.assertRaises(ValidationError):
            FinancialPeriod(
                name="Overlapping model term",
                code="OVERLAPPING-MODEL-TERM",
                kind=FinancialPeriod.Kind.BUDGET_PERIOD,
                parent=existing_year,
                start_date=self.today + timedelta(days=5),
                end_date=self.today + timedelta(days=20),
            ).full_clean()
        self.assertIsNotNone(term.pk)

    def test_code_must_be_unique(self):
        self.create_year(code="DUPLICATE-YEAR")
        duplicate_data = self.year_payload(code="DUPLICATE-YEAR")
        serializer = FinancialPeriodSerializer(data=duplicate_data)
        self.assertFalse(serializer.is_valid())
        self.assertIn("code", serializer.errors)

        duplicate = FinancialPeriod(
            name="Duplicate code year",
            code="DUPLICATE-YEAR",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today + timedelta(days=60),
            end_date=self.today + timedelta(days=90),
        )
        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_updating_year_dates_cannot_exclude_existing_terms(self):
        year = self.create_year(code="PATCH-YEAR")
        FinancialPeriod.objects.create(
            name="Contained term",
            code="PATCH-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=self.today - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
        )

        response = self.client.patch(
            f"/api/financial-periods/{year.pk}/",
            {"start_date": self.today.isoformat()},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("end_date", response.data)

    def test_delete_year_with_terms_is_rejected_but_empty_year_and_term_can_be_deleted(
        self,
    ):
        year_with_terms = self.create_year(code="YEAR-WITH-TERMS")
        term = FinancialPeriod.objects.create(
            name="Deletable term",
            code="DELETABLE-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year_with_terms,
            start_date=self.today - timedelta(days=2),
            end_date=self.today + timedelta(days=2),
        )

        response = self.client.delete(f"/api/financial-periods/{year_with_terms.pk}/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["detail"], "Financial years with terms cannot be deleted."
        )

        empty_year = self.create_year(
            code="EMPTY-YEAR",
            start_date=self.today + timedelta(days=60),
            end_date=self.today + timedelta(days=90),
        )
        response = self.client.delete(f"/api/financial-periods/{empty_year.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FinancialPeriod.objects.filter(pk=empty_year.pk).exists())

        response = self.client.delete(f"/api/financial-periods/{term.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(FinancialPeriod.objects.filter(pk=term.pk).exists())

    def test_status_is_derived_from_dates_and_is_closed(self):
        past = FinancialPeriod.objects.create(
            name="Past period",
            code="STATUS-PAST",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=3),
            end_date=self.today - timedelta(days=1),
        )
        manually_closed = FinancialPeriod.objects.create(
            name="Manually closed period",
            code="STATUS-CLOSED",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
            is_closed=True,
        )
        upcoming = FinancialPeriod.objects.create(
            name="Upcoming period",
            code="STATUS-UPCOMING",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=4),
        )
        active = FinancialPeriod.objects.create(
            name="Active period",
            code="STATUS-ACTIVE",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today,
            end_date=self.today + timedelta(days=1),
        )

        self.assertEqual(past.status, "closed")
        self.assertEqual(manually_closed.status, "closed")
        self.assertEqual(upcoming.status, "upcoming")
        self.assertEqual(active.status, "active")

    def test_year_filter_returns_correct_paginated_count(self):
        target_year = self.today.year - 5
        matching_date = date(target_year, 1, 1)
        FinancialPeriod.objects.create(
            name="Year filter match",
            code="FILTER-YEAR-MATCH",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=matching_date,
            end_date=date(target_year, 1, 2),
        )
        self.create_year(
            code="FILTER-YEAR-NONMATCH",
            start_date=self.today - timedelta(days=2),
            end_date=self.today + timedelta(days=2),
        )

        response = self.client.get(f"/api/financial-periods/?year={target_year}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["code"], "FILTER-YEAR-MATCH")

    def test_status_filter_returns_correct_paginated_count(self):
        FinancialPeriod.objects.create(
            name="Status active",
            code="FILTER-STATUS-ACTIVE",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=1),
            end_date=self.today + timedelta(days=1),
        )
        FinancialPeriod.objects.create(
            name="Status closed",
            code="FILTER-STATUS-CLOSED",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today - timedelta(days=3),
            end_date=self.today - timedelta(days=2),
        )
        FinancialPeriod.objects.create(
            name="Status upcoming",
            code="FILTER-STATUS-UPCOMING",
            kind=FinancialPeriod.Kind.FINANCIAL_YEAR,
            start_date=self.today + timedelta(days=2),
            end_date=self.today + timedelta(days=3),
        )

        response = self.client.get("/api/financial-periods/?status=active")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["code"], "FILTER-STATUS-ACTIVE")

    def test_kind_filter_returns_correct_paginated_count(self):
        year = self.create_year(code="FILTER-KIND-YEAR")
        term = FinancialPeriod.objects.create(
            name="Kind filter term",
            code="FILTER-KIND-TERM",
            kind=FinancialPeriod.Kind.BUDGET_PERIOD,
            parent=year,
            start_date=self.today - timedelta(days=5),
            end_date=self.today + timedelta(days=5),
        )

        response = self.client.get("/api/financial-periods/?kind=budget_period")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], term.pk)

    def test_search_filter_returns_correct_paginated_count(self):
        matching = self.create_year(code="FILTER-SEARCH-UNIQUE")
        self.create_year(code="FILTER-SEARCH-OTHER")

        response = self.client.get("/api/financial-periods/?search=UNIQUE")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], matching.pk)

    def test_create_records_audit_log_and_staff_notification(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/financial-periods/",
            self.year_payload(code="AUDIT-CREATE"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        period_id = str(response.data["id"])
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                action="create",
                object_id=period_id,
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event="procurement_config_changed",
                related_id=period_id,
            ).exists()
        )

    def test_update_records_audit_log_and_staff_notification(self):
        self.client.force_authenticate(self.admin)
        period = self.create_year(code="AUDIT-UPDATE")
        response = self.client.patch(
            f"/api/financial-periods/{period.pk}/",
            {"is_closed": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                action="update",
                object_id=str(period.pk),
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event="procurement_config_changed",
                related_id=str(period.pk),
            ).exists()
        )

    def test_delete_records_audit_log_and_staff_notification(self):
        self.client.force_authenticate(self.admin)
        period = self.create_year(
            code="AUDIT-DELETE",
            start_date=self.today + timedelta(days=60),
            end_date=self.today + timedelta(days=90),
        )
        response = self.client.delete(f"/api/financial-periods/{period.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                action="delete",
                object_id=str(period.pk),
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event="procurement_config_changed",
                related_id=str(period.pk),
            ).exists()
        )

    def test_seed_command_creates_periods_and_is_idempotent(self):
        call_command("seed_procurement_config", verbosity=0)
        call_command("seed_procurement_config", verbosity=0)

        expected = {
            "FY-2026": ("financial_year", None, "Financial year 2026"),
            "FY-2027": ("financial_year", None, "Financial year 2027"),
            "TERM-1-FY-2026": ("budget_period", "FY-2026", "Term 1"),
            "TERM-2-FY-2026": ("budget_period", "FY-2026", "Term 2"),
            "TERM-3-FY-2026": ("budget_period", "FY-2026", "Term 3"),
        }
        self.assertEqual(FinancialPeriod.objects.count(), len(expected))
        for code, (kind, parent_code, name) in expected.items():
            period = FinancialPeriod.objects.get(code=code)
            self.assertEqual(period.kind, kind)
            self.assertEqual(period.name, name)
            self.assertEqual(period.parent.code if period.parent else None, parent_code)


class RequisitionArchiveTests(APITestCase):
    def test_admin_can_set_and_update_retention_period(self):
        self.policy.delete()
        created = self.client.post(
            "/api/retention-policies/", {"retention_years": "1.500"}, format="json"
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        updated = self.client.patch(
            f"/api/retention-policies/{created.data['id']}/",
            {"retention_years": "2.500"}, format="json",
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)
        self.assertEqual(RetentionPolicy.objects.get().retention_years, Decimal("2.500"))
        invalid = self.client.patch(
            f"/api/retention-policies/{created.data['id']}/",
            {"retention_years": 0}, format="json",
        )
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)

    def test_archive_filters_use_saved_status_and_legal_hold(self):
        requisition = self._requisition()
        self.client.post(f"/api/archive/requisitions/{requisition.pk}/archive/")
        for query, expected in [
            ("status=VERIFIED", [requisition.pk]),
            ("status=REJECTED", []),
            ("is_legal_hold=true", []),
            ("is_legal_hold=false", [requisition.pk]),
        ]:
            response = self.client.get(f"/api/archive/requisitions/?{query}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual([row["id"] for row in response.data["results"]], expected)

    def test_archive_access_stays_admin_only_when_open_access_is_enabled(self):
        self.client.force_authenticate(self.clerk)
        with self.settings(PMS_OPEN_ACCESS=True):
            for path in ["/api/archive/requisitions/", "/api/archive/requisitions/eligible/", "/api/archive/documents/", "/api/retention-policies/"]:
                self.assertEqual(self.client.get(path).status_code, status.HTTP_403_FORBIDDEN)

    def setUp(self):
        self.admin = User.objects.create_user(
            username="archive-admin", password="pass12345", is_staff=True
        )
        self.clerk = User.objects.create_user(
            username="archive-clerk", password="pass12345"
        )
        self.requester = User.objects.create_user(
            username="archive-requester", password="pass12345"
        )
        self.policy = RetentionPolicy.objects.create(
            record_type=RetentionPolicy.RecordType.REQUISITION,
            retention_years=Decimal("1.000"),
        )
        self.client.force_authenticate(self.admin)

    def _requisition(
        self,
        *,
        status=Requisition.Status.VERIFIED,
        payment_status=Requisition.PaymentStatus.PAID,
        age_days=400,
        **kwargs,
    ):
        requisition = Requisition.objects.create(
            requester=self.requester,
            title=f"Archive candidate {Requisition.objects.count() + 1}",
            status=status,
            payment_status=payment_status,
            **kwargs,
        )
        Requisition.objects.filter(pk=requisition.pk).update(
            updated_at=timezone.now() - timedelta(days=age_days)
        )
        requisition.refresh_from_db()
        return requisition

    def test_eligible_closed_paid_record_can_be_archived_and_audited(self):
        requisition = self._requisition()

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/",
            {"reason": "Retention period elapsed"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        requisition.refresh_from_db()
        self.assertIsNotNone(requisition.archived_at)
        self.assertEqual(requisition.archived_by, self.admin)
        self.assertEqual(requisition.archive_reason, "Retention period elapsed")
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                object_type="requisitions.Requisition",
                object_id=str(requisition.pk),
                details__icontains="Archived requisition",
            ).exists()
        )

    def test_archived_record_leaves_the_active_requisition_list(self):
        requisition = self._requisition()
        self.client.post(f"/api/archive/requisitions/{requisition.pk}/archive/")

        response = self.client.get("/api/requisitions/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(
            requisition.pk, [row["id"] for row in response.data["results"]]
        )

        archived = self.client.get("/api/archive/requisitions/")
        self.assertEqual(archived.status_code, status.HTTP_200_OK)
        self.assertIn(
            requisition.pk, [row["id"] for row in archived.data["results"]]
        )

    def test_archive_blocks_records_still_in_workflow(self):
        requisition = self._requisition(status=Requisition.Status.SUBMITTED)

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.archived_at)
        self.assertIn("still required by workflow", str(response.data))

    def test_archive_blocks_legally_held_records(self):
        requisition = self._requisition(
            is_legal_hold=True, legal_hold_reason="Court order"
        )

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("legal hold", str(response.data))

    def test_archive_waits_for_the_retention_period(self):
        requisition = self._requisition(age_days=5)

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("retention period not reached", str(response.data))

    def test_archive_blocks_unpaid_delivered_records(self):
        requisition = self._requisition(
            status=Requisition.Status.DELIVERED,
            payment_status=Requisition.PaymentStatus.UNPAID,
        )

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("outstanding payment", str(response.data))

    def test_rejected_records_do_not_require_payment(self):
        requisition = self._requisition(
            status=Requisition.Status.REJECTED,
            payment_status=Requisition.PaymentStatus.UNPAID,
        )

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_archive_preserves_linked_records_and_history(self):
        from deliveries.models import Delivery
        from requisitions.models import RequisitionReview

        requisition = self._requisition()
        delivery = Delivery.objects.create(
            requisition=requisition, recorded_by=self.admin
        )
        review = RequisitionReview.objects.create(
            requisition=requisition,
            reviewer=self.admin,
            decision=RequisitionReview.Decision.APPROVED,
            comment="Reviewed before closure",
        )

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.delivery.pk, delivery.pk)
        self.assertEqual(requisition.reviews.get(pk=review.pk).comment, "Reviewed before closure")

    def test_restore_returns_the_record_to_the_active_workspace(self):
        requisition = self._requisition()
        self.client.post(f"/api/archive/requisitions/{requisition.pk}/archive/")

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/restore/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        requisition.refresh_from_db()
        self.assertIsNone(requisition.archived_at)
        self.assertIsNone(requisition.archived_by)
        self.assertEqual(requisition.archive_reason, "")
        self.assertTrue(
            AuditLog.objects.filter(
                module="configuration",
                object_id=str(requisition.pk),
                details__icontains="Restored an archived requisition",
            ).exists()
        )

    def test_restore_requires_an_archived_record(self):
        requisition = self._requisition()

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/restore/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_admin_cannot_archive_or_restore(self):
        requisition = self._requisition()
        self.client.force_authenticate(self.clerk)

        archive = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )
        restore = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/restore/"
        )

        self.assertEqual(archive.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(restore.status_code, status.HTTP_403_FORBIDDEN)

    def test_eligible_endpoint_shows_only_archive_ready_records(self):
        eligible = self._requisition()
        blocked = self._requisition(status=Requisition.Status.DRAFT)

        response = self.client.get("/api/archive/requisitions/eligible/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [row["id"] for row in response.data["results"]]
        self.assertIn(eligible.pk, ids)
        self.assertNotIn(blocked.pk, ids)

    def test_archive_requires_an_active_retention_policy(self):
        self.policy.is_active = False
        self.policy.save(update_fields=["is_active"])
        requisition = self._requisition()

        response = self.client.post(
            f"/api/archive/requisitions/{requisition.pk}/archive/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No active requisition retention policy", str(response.data))


@override_settings(PMS_OPEN_ACCESS=False)
class BudgetSubmissionTests(APITestCase):
    def setUp(self):
        import tempfile
        from unittest.mock import patch
        from django.core.files.storage import FileSystemStorage
        from django.contrib.auth.models import Group
        from departments.models import Department, CostCenter
        from .models import BudgetSubmission
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(BudgetSubmission._meta.get_field("source_file"), "storage", FileSystemStorage(location=directory.name)))
        self.holder = User.objects.create_user(username="budget-author", first_name="Budget", last_name="Author")
        self.holder.groups.add(Group.objects.get_or_create(name="Budget Holder")[0])
        self.finance = User.objects.create_user(username="budget-finance")
        self.finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        self.cfo = User.objects.create_user(username="budget-cfo")
        self.cfo.groups.add(Group.objects.get_or_create(name="Chief Financial Officer")[0])
        self.other = User.objects.create_user(username="budget-other")
        self.department = Department.objects.create(name="Import Department", code="IMP", head=self.other)
        self.center = CostCenter.objects.create(name="Import Centre", code="IMP-CC", department=self.department, owner=self.holder)
        self.year = FinancialYear.objects.create(name="Import year", start_date="2026-01-01", end_date="2026-12-31")
        self.rows = [{"cost_center_code": "IMP-CC", "name": "Learning materials", "amount": "1250.50"}, {"cost_center_code": "IMP-CC", "name": "Repairs", "amount": "250"}]
        self.client.force_authenticate(self.holder)

    def submit(self, **extra):
        return self.client.post("/api/budget-submissions/", {"title": "Department budget", "financial_year": self.year.pk, "rows": self.rows, **extra}, format="json")

    def test_finance_then_cfo_publishes_once_into_existing_budget_snapshots(self):
        from .models import BudgetSubmission, BudgetLine
        from requisitions.budget import department_budget
        result = self.submit()
        self.assertEqual(result.status_code, 201, result.data)
        pk = result.data["id"]
        self.assertEqual(result.data["submitted_by"], "Budget Author")
        self.assertFalse(BudgetAllocation.objects.exists())
        self.client.force_authenticate(self.cfo)
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 403)
        self.client.force_authenticate(self.finance)
        self.assertTrue(self.client.get("/api/budget-submissions/").data[0]["can_decide"])
        review = self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"})
        self.assertEqual(review.data["status"], "Pending CFO")
        self.assertFalse(BudgetAllocation.objects.exists())
        self.client.force_authenticate(self.cfo)
        review = self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"})
        self.assertEqual(review.status_code, 200, review.data)
        self.assertEqual(review.data["status"], "Approved")
        self.assertEqual(BudgetLine.objects.count(), 2)
        self.assertEqual(str(department_budget(self.department, self.year)["allocated"]), "1500.50")
        self.assertEqual(len(BudgetSubmission.objects.get(pk=pk).decisions), 2)
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 403)
        self.assertEqual(BudgetAllocation.objects.count(), 1)
        self.assertTrue(Notification.objects.filter(recipient=self.cfo, related_id=str(pk)).exists())
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.submit().status_code, 400)
        snapshot = self.client.get(f"/api/requisitions/budget/?department={self.department.pk}&financial_year={self.year.pk}")
        self.assertEqual(snapshot.status_code, 200, snapshot.data)
        self.assertEqual(snapshot.data["allocated"], "1500.50")

    def test_permissions_rejection_and_duplicate_pending_allocations(self):
        result = self.submit()
        pk = result.data["id"]
        self.assertEqual(self.submit().status_code, 400)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get("/api/budget-submissions/").status_code, 403)
        self.assertEqual(self.submit().status_code, 403)
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 403)
        self.client.force_authenticate(self.finance)
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "reject"}).status_code, 400)
        rejected = self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "reject", "note": "Correct the amounts"})
        self.assertEqual(rejected.data["status"], "Rejected")
        self.assertFalse(BudgetAllocation.objects.exists())
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.submit().status_code, 201)

    def test_self_review_and_same_person_at_both_stages_are_blocked(self):
        from django.contrib.auth.models import Group
        self.holder.groups.add(Group.objects.get(name="Finance"))
        pk = self.submit().data["id"]
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 403)
        self.finance.groups.add(Group.objects.get(name="Chief Financial Officer"))
        self.client.force_authenticate(self.finance)
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 403)

    def test_preview_formats_and_private_original_document(self):
        import io
        import json
        from zipfile import ZipFile
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        csv = b"Cost centre code,Budget line,Amount\nIMP-CC,Materials,1250.50\n"
        result = self.client.post("/api/budget-submissions/extract/", {"file": SimpleUploadedFile("budget.csv", csv)}, format="multipart")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(BudgetAllocation.objects.exists())
        self.assertEqual(result.data["rows"][0]["amount"], "1250.50")
        workbook = Workbook()
        workbook.active.append(["Cost centre code", "Budget line", "Amount"])
        workbook.active.append(["IMP-CC", "Materials", 1250.50])
        buffer = io.BytesIO(); workbook.save(buffer)
        xlsx = self.client.post("/api/budget-submissions/extract/", {"file": SimpleUploadedFile("budget.xlsx", buffer.getvalue())}, format="multipart")
        self.assertEqual(xlsx.status_code, 200, xlsx.data)
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as archive:
            cells = lambda values: "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{v}</w:t></w:r></w:p></w:tc>" for v in values) + "</w:tr>"
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl>' + cells(["Cost centre code", "Budget line", "Amount"]) + cells(["IMP-CC", "Materials", "1250.50"]) + '</w:tbl></w:body></w:document>')
        docx = self.client.post("/api/budget-submissions/extract/", {"file": SimpleUploadedFile("budget.docx", buffer.getvalue())}, format="multipart")
        self.assertEqual(docx.status_code, 200, docx.data)
        saved = self.client.post("/api/budget-submissions/", {"title": "Uploaded budget", "financial_year": self.year.pk, "rows": json.dumps(result.data["rows"]), "file": SimpleUploadedFile("budget.csv", csv)}, format="multipart")
        self.assertEqual(saved.status_code, 201, saved.data)
        pk = saved.data["id"]
        download = self.client.get(f"/api/budget-submissions/{pk}/download/")
        self.assertEqual(b"".join(download.streaming_content), csv)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f"/api/budget-submissions/{pk}/download/").status_code, 403)

    def test_missing_original_document_returns_explanation(self):
        import json
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import BudgetSubmission
        content = b"Cost centre code,Budget line,Amount\nIMP-CC,Materials,1250.50\n"
        result = self.client.post("/api/budget-submissions/", {"title": "Uploaded budget", "financial_year": self.year.pk,
            "rows": json.dumps(self.rows), "file": SimpleUploadedFile("budget.csv", content)}, format="multipart")
        self.assertEqual(result.status_code, 201, result.data)
        item = BudgetSubmission.objects.get(pk=result.data["id"])
        item.source_file.storage.delete(item.source_file.name)
        self.client.force_authenticate(self.finance)
        response = self.client.get(f"/api/budget-submissions/{item.pk}/download/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("no longer available", str(response.data["detail"]))

    def test_invalid_amounts_files_and_inactive_or_unassigned_centers(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        for amount in ["NaN", "Infinity", "-1", "0", "0.001", "100000000000000"]:
            self.rows[0]["amount"] = amount
            self.assertEqual(self.submit().status_code, 400, amount)
        self.rows[0]["amount"] = "10"
        self.center.is_active = False; self.center.save()
        self.assertEqual(self.submit().status_code, 400)
        with self.assertLogs("pypdf._reader", level="WARNING"):
            response = self.client.post(
                "/api/budget-submissions/extract/",
                {"file": SimpleUploadedFile("bad.pdf", b"invalid")},
                format="multipart",
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.post("/api/budget-submissions/extract/", {}, format="multipart").status_code, 400)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/api/budget-submissions/").status_code, 403)

    def test_closed_year_blocks_publication_but_changed_ownership_does_not(self):
        pk = self.submit().data["id"]
        self.client.force_authenticate(self.finance)
        self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"})
        self.center.owner = self.other; self.center.save()
        self.client.force_authenticate(self.cfo)
        self.year.is_closed = True; self.year.save()
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 400)
        self.assertFalse(BudgetAllocation.objects.exists())
        self.year.is_closed = False; self.year.save()
        self.assertEqual(self.client.post(f"/api/budget-submissions/{pk}/review/", {"decision": "approve"}).status_code, 200)
        self.assertTrue(BudgetAllocation.objects.exists())


    def test_budget_holder_reports_and_request_lookups_use_scoped_reads(self):
        types = self.client.get("/api/reports/types/")
        self.assertEqual(types.status_code, 200)
        self.assertTrue(types.data)
        self.assertTrue(all(t["audience"] == "department_head" for t in types.data))
        report = self.client.post("/api/reports/", {"report_type": "department_spending", "department": self.department.pk, "financial_year": self.year.pk}, format="json")
        self.assertEqual(report.status_code, 201, report.data)
        from departments.models import Department
        other = Department.objects.create(name="Unassigned report department", code="UNASSIGNED-REPORT")
        forbidden = self.client.post("/api/reports/", {"report_type": "department_spending", "department": other.pk}, format="json")
        self.assertEqual(forbidden.status_code, 403)
        for kind in ["schools", "departments", "cost-centers", "people"]:
            response = self.client.get(f"/api/requisition-lookups/{kind}/")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertIsInstance(response.data, list)
            if kind == "people":
                self.assertTrue(all(set(p) == {"id", "full_name", "username", "is_active"} for p in response.data))
        self.assertEqual(self.client.get("/api/cost-centers/").status_code, 403)
        self.assertEqual(self.client.post("/api/requisition-lookups/departments/", {"name": "Injected"}).status_code, 405)

    def test_text_pdf_table_is_read_and_scanned_pdf_is_rejected(self):
        import io
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        from django.core.files.uploadedfile import SimpleUploadedFile
        writer = PdfWriter()
        page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Courier")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 10 Tf 30 750 Td (Cost centre code | Budget line | Amount) Tj 0 -18 Td (IMP-CC | Materials | 1250.50) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        output = io.BytesIO(); writer.write(output)
        response = self.client.post("/api/budget-submissions/extract/", {"file": SimpleUploadedFile("budget.pdf", output.getvalue())}, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["rows"][0]["amount"], "1250.50")
        writer = PdfWriter(); writer.add_blank_page(width=600, height=800)
        output = io.BytesIO(); writer.write(output)
        scan = self.client.post("/api/budget-submissions/extract/", {"file": SimpleUploadedFile("scan.pdf", output.getvalue())}, format="multipart")
        self.assertEqual(scan.status_code, 400)
