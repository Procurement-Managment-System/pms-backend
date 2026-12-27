import shutil
import tempfile
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from configuration.services import organisation_today
from departments.models import Department
from notifications.models import Notification, NotificationEvent
from requisitions.models import (
    PurchaseOrder,
    QuotationDocument,
    Requisition,
    RequisitionAttachment,
    RequisitionPayment,
    Solicitation,
    SolicitationRequisition,
    SupplierQuote,
)
from suppliers.models import Supplier

from .models import AuditEvidence, AuditFinding, AuditIssueReply, AuditLog
from .services import record_audit

User = get_user_model()


def make_user(username, role=None, **extra):
    user = User.objects.create_user(username=username, **extra)
    if role:
        user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def make_requisition(requester, department, title="Audit request"):
    return Requisition.objects.create(
        requester=requester,
        department=department,
        title=title,
        request_type=Requisition.RequestType.GOODS,
        status=Requisition.Status.SUBMITTED,
    )


def make_order(requisition, supplier, user):
    return PurchaseOrder.objects.create(
        requisition=requisition,
        supplier=supplier,
        supplier_name=supplier.name,
        supplier_email=supplier.email,
        requisition_title=requisition.title,
        department_name=requisition.department.name,
        lines=[],
        total=Decimal("50.00"),
        delivery_address="Main store",
        terms="On delivery",
        generated_by=user,
    )


def make_issue(created_by, owner, *, status="awaiting_reply", severity="medium", **extra):
    return AuditFinding.objects.create(
        title=extra.pop("title", "Missing approval evidence"),
        description=extra.pop("description", "The approval trail has a gap."),
        severity=severity,
        status=status,
        responsible=owner,
        created_by=created_by,
        **extra,
    )


class AuditActivityTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("activity-admin", is_staff=True)
        cls.auditor = make_user("activity-auditor", "Auditor")
        cls.finance = make_user("activity-finance", "Finance")
        cls.budget = make_user("activity-budget", "Budget Holder")
        cls.procurement = make_user("activity-procurement", "Procurement Officer")

    def record(self, user, **extra):
        request = RequestFactory().get("/")
        request.user = user
        return record_audit(
            action=AuditLog.Action.UPDATE,
            module=extra.pop("module", "audit"),
            request=request,
            **extra,
        )

    def test_record_audit_stores_primary_role_and_group_snapshot(self):
        self.finance.groups.add(Group.objects.get_or_create(name="Budget Holder")[0])
        entry = self.record(self.finance)
        self.assertEqual(entry.actor_role, "finance")
        self.assertEqual(entry.actor_roles, ["Budget Holder", "Finance"])
        self.assertEqual(entry.actor_name_snapshot, "activity-finance")

    def test_record_audit_without_actor_is_system_and_has_no_roles(self):
        entry = record_audit(action=AuditLog.Action.OTHER, module="audit")
        self.assertEqual(entry.actor_role, "system")
        self.assertEqual(entry.actor_roles, [])
        self.assertIsNone(entry.actor)

    def test_role_filter_accepts_keys_and_unknown(self):
        AuditLog.objects.create(module="audit", action="other", actor_role="finance")
        AuditLog.objects.create(module="audit", action="other", actor_role="procurement")
        AuditLog.objects.create(module="audit", action="other", actor_role="")

        self.client.force_authenticate(self.admin)
        url = reverse("audit-log-list")
        self.assertEqual(self.client.get(url, {"role": "finance"}).data["count"], 1)
        self.assertEqual(self.client.get(url, {"role": "unknown"}).data["count"], 1)
        self.assertEqual(
            self.client.get(url, {"role": "finance,procurement"}).data["count"], 2
        )
        invalid = self.client.get(url, {"role": "nope"})
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Unknown role: nope.", str(invalid.data))

    def test_object_type_filter_accepts_comma_separated_values(self):
        AuditLog.objects.create(module="audit", action="other", object_type="requisitions.Requisition", object_id="1")
        AuditLog.objects.create(module="audit", action="other", object_type="stores.GoodsReceipt", object_id="2")
        AuditLog.objects.create(module="audit", action="other", object_type="audit.AuditFinding", object_id="3")

        self.client.force_authenticate(self.admin)
        response = self.client.get(reverse("audit-log-list"), {
            "object_type": "requisitions.Requisition,stores.GoodsReceipt",
        })
        self.assertEqual(response.data["count"], 2)

    def test_role_counts_include_zero_counts_and_respect_filters(self):
        AuditLog.objects.create(module="audit", action="other", actor_role="finance")
        AuditLog.objects.create(module="audit", action="other", actor_role="procurement")
        AuditLog.objects.create(module="audit", action="other", actor_role="")

        self.client.force_authenticate(self.auditor)
        response = self.client.get(reverse("audit-role-counts"), {"module": "audit"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["total"], 3)
        counts = {row["role"]: row["count"] for row in response.data["counts"]}
        self.assertEqual(counts["finance"], 1)
        self.assertEqual(counts["procurement"], 1)
        self.assertEqual(counts["unknown"], 1)
        self.assertEqual(counts["requester"], 0)

        self.client.force_authenticate(self.procurement)
        self.assertEqual(
            self.client.get(reverse("audit-role-counts")).status_code,
            status.HTTP_403_FORBIDDEN,
        )


class AuditRequestWorkspaceTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.auditor = make_user("requests-auditor", "Auditor")
        cls.requester = make_user("requests-requester")
        cls.department = Department.objects.create(name="Audit Requests", code="AUD-REQ")
        cls.requisition = make_requisition(cls.requester, cls.department)
        cls.supplier = Supplier.objects.create(
            name="Audit Supplier", email="audit-supplier@example.test"
        )
        cls.order = make_order(cls.requisition, cls.supplier, cls.requester)
        cls.receipt = cls.order.goods_receipts.create(
            number="GRN-9001",
            delivery_type="FULL",
            status="VERIFIED",
            received_by=cls.requester,
            verified_by=cls.requester,
            verified_at=timezone.now(),
        )
        cls.invoice = cls.requisition.invoices.create(
            number="INV-9001",
            invoice_number="SUP-INV-9001",
            purchase_order=cls.order,
            supplier=cls.supplier,
            invoice_date=organisation_today(),
            currency="UGX",
            amount=Decimal("50.00"),
            document="invoices/test.pdf",
            recorded_by=cls.requester,
        )
        cls.payment = RequisitionPayment.objects.create(
            requisition=cls.requisition,
            supplier_name=cls.supplier.name,
            amount=Decimal("50.00"),
            payment_date=organisation_today(),
            payment_method=RequisitionPayment.Method.BANK_TRANSFER,
            transaction_reference="PAY-9001",
            evidence="payments/test.pdf",
            evidence_original_name="test.pdf",
            evidence_sha256="a" * 64,
            confirmed_by=cls.requester,
        )
        cls.attachment = RequisitionAttachment.objects.create(
            requisition=cls.requisition,
            file="requisitions/test.pdf",
            original_name="specification.pdf",
            uploaded_by=cls.requester,
        )
        cls.issue = make_issue(
            cls.auditor,
            cls.requester,
            record_type="requisition",
            record_id=str(cls.requisition.pk),
            record_reference=f"REQ-{cls.requisition.pk:04d}",
        )

    def setUp(self):
        self.client.force_authenticate(self.auditor)

    def test_panel_lists_links_files_and_open_issues(self):
        response = self.client.get(reverse("audit-request-panel", args=[self.requisition.pk]))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["reference"], f"REQ-{self.requisition.pk:04d}")
        kinds = {row["type"] for row in response.data["links"]}
        self.assertTrue({"purchase_order", "goods_receipt", "invoice", "payment"} <= kinds)
        self.assertEqual(response.data["files"][0]["name"], "specification.pdf")
        self.assertEqual(response.data["open_issues"][0]["id"], self.issue.pk)

    def test_panel_hides_drafts_from_auditors(self):
        draft = make_requisition(self.requester, self.department, title="Private draft")
        draft.status = Requisition.Status.DRAFT
        draft.save(update_fields=["status"])
        response = self.client.get(reverse("audit-request-panel", args=[draft.pk]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_requisition_search_finds_linked_references(self):
        url = reverse("requisition-list")
        searches = {
            f"PO-{self.order.pk:06d}": self.order.reference,
            "GRN-9001": self.receipt.number,
            "SUP-INV-9001": self.invoice.invoice_number,
            "PAY-9001": self.payment.transaction_reference,
            f"REQ-{self.requisition.pk:04d}": f"REQ-{self.requisition.pk:04d}",
            "Audit request": self.requisition.title,
        }
        for search, expected in searches.items():
            with self.subTest(search=search):
                response = self.client.get(url, {"search": search})
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assertEqual(response.data["count"], 1)
                self.assertEqual(response.data["results"][0]["id"], self.requisition.pk)
                self.assertTrue(expected)

    def test_search_matches_sourcing_links_and_correct_reference_prefix(self):
        lead = make_requisition(self.requester, self.department, title="Lead request")
        document = QuotationDocument.objects.create(title="Prepared RFQ", created_by=self.requester)
        solicitation = Solicitation.objects.create(
            requisition=lead, prepared_quotation=document, kind=Solicitation.Kind.RFQ,
            instructions="Submit a quote.", closing_at=timezone.now(), created_by=self.requester,
        )
        SolicitationRequisition.objects.create(requisition=self.requisition, solicitation=solicitation)
        invitation = solicitation.invitations.create(supplier=self.supplier, email=self.supplier.email)
        quote = SupplierQuote.objects.create(
            invitation=invitation, amount=Decimal("25.00"), response="Quote", reference="QUO-AUD-01",
        )
        url = reverse("requisition-list")
        for reference in (solicitation.reference, document.reference, quote.reference):
            with self.subTest(reference=reference):
                response = self.client.get(url, {"search": reference})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual({row["id"] for row in response.data["results"]}, {lead.pk, self.requisition.pk})

        wrong_prefix = solicitation.reference.replace("RFQ-", "RFP-", 1)
        response = self.client.get(url, {"search": wrong_prefix})
        self.assertEqual(response.data["count"], 0)
        response = self.client.get(reverse("audit-record-list"), {"type": "rfq"})
        self.assertIn(solicitation.pk, {row["id"] for row in response.data["results"]})

    def test_history_contains_linked_records_and_their_audit_logs(self):
        linked = [
            (self.requisition._meta.label, self.requisition.pk),
            (self.order._meta.label, self.order.pk),
            (self.receipt._meta.label, self.receipt.pk),
            (self.invoice._meta.label, self.invoice.pk),
            (self.payment._meta.label, self.payment.pk),
        ]
        entries = []
        for label, pk in linked + [
            (self.attachment._meta.label, self.attachment.pk),
        ]:
            entries.append(AuditLog.objects.create(
                module="audit", action="other", object_type=label, object_id=str(pk),
            ))
        issue_entry = AuditLog.objects.create(
            module="audit", action="other",
            object_type=self.issue._meta.label, object_id=str(self.issue.pk),
        )
        unrelated = make_requisition(self.requester, self.department, title="Unrelated")
        AuditLog.objects.create(
            module="audit", action="other",
            object_type=unrelated._meta.label, object_id=str(unrelated.pk),
        )

        response = self.client.get(reverse("audit-request-history", args=[self.requisition.pk]))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        ids = {row["id"] for row in response.data["results"]}
        self.assertEqual(ids, {entry.pk for entry in entries})
        self.assertNotIn(issue_entry.pk, ids)


    def test_history_exports_as_csv_oldest_first_with_follow_on_requests(self):
        child = make_requisition(self.requester, self.department, title="Fulfilment")
        child.catalogue_parent = self.requisition
        child.save(update_fields=["catalogue_parent"])
        AuditLog.objects.create(module="requisitions", action="create", details="Request raised",
                                object_type=self.requisition._meta.label, object_id=str(self.requisition.pk))
        AuditLog.objects.create(module="requisitions", action="approve", details="Child ordered",
                                object_type=child._meta.label, object_id=str(child.pk))
        response = self.client.get(reverse("audit-request-history-export", args=[self.requisition.pk]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("attachment", response["Content-Disposition"])
        text = response.content.decode()
        self.assertIn(f"REQ-{self.requisition.pk:04d}", text)
        self.assertLess(text.index("Request raised"), text.index("Child ordered"))

class AuditIssueTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.auditor = make_user("issues-auditor", "Auditor")
        cls.other_auditor = make_user("issues-other-auditor", "Auditor")
        cls.cfo = make_user("issues-cfo", "Chief Financial Officer")
        cls.board = make_user("issues-board", "Board")
        cls.procurement = make_user("issues-procurement", "Procurement Officer")
        cls.owner = make_user("issues-owner")
        cls.other = make_user("issues-other")
        cls.supplier_user = make_user("issues-supplier", "Supplier")
        cls.department = Department.objects.create(name="Audit Issues", code="AUD-ISS")
        cls.requisition = make_requisition(cls.owner, cls.department, title="Issue source")

    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.media_override = override_settings(MEDIA_ROOT=self.media_root)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

    def create_issue_via_api(self, **extra):
        self.client.force_authenticate(self.auditor)
        data = {
            "title": "Missing approval evidence",
            "description": "The approval trail has a gap.",
            "severity": "medium",
            "owner_id": self.owner.pk,
            "due_date": organisation_today().isoformat(),
            "record_type": "requisition",
            "record_id": str(self.requisition.pk),
        }
        data.update(extra)
        return self.client.post(reverse("audit-issue-list"), data, format="json")

    def test_auditor_can_create_issue_with_linked_record_and_assignment_notification(self):
        response = self.create_issue_via_api(recommendation="Upload the signed approval.")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        issue = AuditFinding.objects.get()
        self.assertEqual(issue.record_reference, f"REQ-{self.requisition.pk:04d}")
        self.assertEqual(issue.status, AuditFinding.Status.AWAITING_REPLY)
        self.assertTrue(
            AuditLog.objects.filter(
                module="audit", action="create", object_type="audit.AuditFinding",
                object_id=str(issue.pk),
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner, event=NotificationEvent.AUDIT_ISSUE_ASSIGNED,
            ).exists()
        )

    def test_issue_requires_due_date_and_eligible_owner(self):
        for changes, field in [
            ({"due_date": ""}, "due_date"),
            ({"due_date": "2027-02-30"}, "due_date"),
            ({"owner_id": self.supplier_user.pk}, "owner_id"),
            ({"owner_id": self.other_auditor.pk}, "owner_id"),
        ]:
            with self.subTest(changes=changes):
                response = self.create_issue_via_api(**changes)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)

    def test_legacy_finding_cannot_close_an_issue(self):
        issue = make_issue(self.auditor, self.owner, status="to_review")
        self.client.force_authenticate(self.auditor)
        response = self.client.patch(
            reverse("audit-finding-detail", args=[issue.pk]), {"status": "closed"}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        issue.refresh_from_db()
        self.assertEqual(issue.status, "to_review")

    def test_non_auditor_cannot_create_issue(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.post(reverse("audit-issue-list"), {
            "title": "No", "description": "No", "owner_id": self.owner.pk,
            "record_type": "requisition", "record_id": str(self.requisition.pk),
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_issue_visibility_for_owner_and_observers(self):
        own = make_issue(self.auditor, self.owner, title="Owner issue")
        other = make_issue(self.auditor, self.other, title="Other issue")
        escalated = make_issue(
            self.auditor, self.other, title="Escalated issue", severity="critical",
            escalated_at=timezone.now(),
        )

        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get(reverse("audit-issue-detail", args=[own.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("audit-issue-detail", args=[other.pk])).status_code, 404)

        self.client.force_authenticate(self.cfo)
        self.assertEqual(self.client.get(reverse("audit-issue-detail", args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("audit-issue-detail", args=[escalated.pk])).status_code, 200)

        self.client.force_authenticate(self.board)
        self.assertEqual(self.client.get(reverse("audit-issue-detail", args=[escalated.pk])).status_code, 200)

    def test_owner_reply_moves_issue_to_review_and_notifies_creator(self):
        issue = make_issue(self.auditor, self.owner)
        self.client.force_authenticate(self.owner)
        response = self.client.post(reverse("audit-issue-reply", args=[issue.pk]), {
            "message": "The signed approval is attached now.",
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        issue.refresh_from_db()
        self.assertEqual(issue.status, AuditFinding.Status.TO_REVIEW)
        self.assertIsNotNone(issue.replied_at)
        self.assertTrue(issue.replies.filter(kind=AuditIssueReply.Kind.OWNER_REPLY).exists())
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.auditor, event=NotificationEvent.AUDIT_ISSUE_REPLIED,
            ).exists()
        )
        again = self.client.post(reverse("audit-issue-reply", args=[issue.pk]), {
            "message": "A second reply is not allowed.",
        }, format="json")
        self.assertEqual(again.status_code, status.HTTP_409_CONFLICT)

    def test_follow_up_requires_due_date_and_returns_issue_to_owner(self):
        issue = make_issue(self.auditor, self.owner, status=AuditFinding.Status.TO_REVIEW)
        self.client.force_authenticate(self.auditor)
        missing = self.client.post(reverse("audit-issue-follow-up", args=[issue.pk]), {
            "message": "Please provide the missing page.",
        }, format="json")
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(reverse("audit-issue-follow-up", args=[issue.pk]), {
            "message": "Please provide the missing page.",
            "due_date": organisation_today().isoformat(),
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        issue.refresh_from_db()
        self.assertEqual(issue.status, AuditFinding.Status.AWAITING_REPLY)
        self.assertEqual(issue.follow_up_count, 1)
        self.assertTrue(issue.replies.filter(kind=AuditIssueReply.Kind.FOLLOW_UP_REQUEST).exists())
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner, event=NotificationEvent.AUDIT_ISSUE_FOLLOW_UP,
            ).exists()
        )

    def test_each_follow_up_on_the_same_day_notifies_owner(self):
        issue = make_issue(self.auditor, self.owner, status=AuditFinding.Status.TO_REVIEW)
        for _ in range(2):
            self.client.force_authenticate(self.auditor)
            response = self.client.post(reverse("audit-issue-follow-up", args=[issue.pk]), {
                "message": "Please provide more evidence.",
                "due_date": organisation_today().isoformat(),
            }, format="json")
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.client.force_authenticate(self.owner)
            response = self.client.post(reverse("audit-issue-reply", args=[issue.pk]), {
                "message": "I have provided the requested information.",
            }, format="json")
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        for recipient, event in (
            (self.owner, NotificationEvent.AUDIT_ISSUE_FOLLOW_UP),
            (self.auditor, NotificationEvent.AUDIT_ISSUE_REPLIED),
        ):
            self.assertEqual(Notification.objects.filter(recipient=recipient, event=event).count(), 2)

    def test_close_requires_evidence_and_records_closing_note(self):
        issue = make_issue(self.auditor, self.owner, status=AuditFinding.Status.TO_REVIEW)
        self.client.force_authenticate(self.auditor)
        blocked = self.client.post(reverse("audit-issue-close", args=[issue.pk]), {}, format="json")
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(blocked.data["evidence"], "Attach evidence before closing.")

        response = self.client.post(
            reverse("audit-issue-close", args=[issue.pk]),
            {
                "message": "Evidence checked and accepted.",
                "evidence_files": SimpleUploadedFile("proof.pdf", b"proof", content_type="application/pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        issue.refresh_from_db()
        self.assertEqual(issue.status, AuditFinding.Status.CLOSED)
        self.assertEqual(issue.closed_by, self.auditor)
        self.assertIsNotNone(issue.closed_at)
        self.assertTrue(issue.replies.filter(kind=AuditIssueReply.Kind.CLOSING_NOTE).exists())
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.owner, event=NotificationEvent.AUDIT_ISSUE_CLOSED,
            ).exists()
        )

    def test_critical_issue_escalates_to_cfo_and_board(self):
        response = self.create_issue_via_api(severity="critical")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        issue = AuditFinding.objects.get()
        self.assertIsNotNone(issue.escalated_at)
        recipients = set(
            Notification.objects.filter(
                event=NotificationEvent.AUDIT_ISSUE_ESCALATED,
            ).values_list("recipient_id", flat=True)
        )
        self.assertEqual(recipients, {self.cfo.pk, self.board.pk})

    def test_form_options_excludes_suppliers_and_auditors(self):
        self.client.force_authenticate(self.auditor)
        response = self.client.get(reverse("audit-form-options"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("exception_types", response.data)
        self.assertIn("finding_areas", response.data)
        owner_ids = {row["id"] for row in response.data["owners"]}
        self.assertIn(self.owner.pk, owner_ids)
        self.assertNotIn(self.auditor.pk, owner_ids)
        self.assertNotIn(self.supplier_user.pk, owner_ids)

    def test_evidence_upload_accepts_reply_owner(self):
        issue = make_issue(self.auditor, self.owner, status=AuditFinding.Status.TO_REVIEW)
        reply = AuditIssueReply.objects.create(
            issue=issue, author=self.owner, kind=AuditIssueReply.Kind.OWNER_REPLY,
            message="Evidence attached.",
        )
        self.client.force_authenticate(self.auditor)
        response = self.client.post(reverse("audit-evidence-upload"), {
            "owner_type": "reply",
            "owner_id": reply.pk,
            "file": SimpleUploadedFile("reply.pdf", b"reply", content_type="application/pdf"),
        }, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(reply.evidence.exists())

    def test_evidence_download_allows_observers_only_for_escalated_issues(self):
        issue = make_issue(self.auditor, self.owner)
        evidence = AuditEvidence.objects.create(
            content_type=ContentType.objects.get_for_model(issue),
            object_id=issue.pk,
            file=SimpleUploadedFile("evidence.pdf", b"evidence", content_type="application/pdf"),
            original_name="evidence.pdf",
            uploaded_by=self.auditor,
        )
        url = reverse("audit-evidence-download", args=[evidence.pk])

        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.client.force_authenticate(self.cfo)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(self.auditor)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

        issue.escalated_at = timezone.now()
        issue.save(update_fields=["escalated_at"])
        self.client.force_authenticate(self.cfo)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.client.force_authenticate(self.board)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.client.force_authenticate(self.procurement)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)
