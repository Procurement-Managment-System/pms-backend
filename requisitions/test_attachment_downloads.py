"""P1: authorised downloads for purchase request and supplier quote attachments."""

import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APITestCase

from audit.models import AuditLog
from core.files import safe_download_filename
from core.testing import TemporaryMediaMixin
from departments.models import Department
from requisitions.models import (
    Requisition,
    RequisitionAttachment,
    Solicitation,
    SolicitationInvitation,
    SupplierQuote,
    SupplierQuoteAttachment,
)
from suppliers.models import Supplier, SupplierAccount

User = get_user_model()
PDF = b"%PDF-1.4 private p1 attachment"


def user_in(name, *groups, **extra):
    user = User.objects.create_user(username=name, **extra)
    for group in groups:
        user.groups.add(Group.objects.get_or_create(name=group)[0])
    return user


def supplier_user(name, status=Supplier.Status.ACTIVE):
    supplier = Supplier.objects.create(name=f"{name} Ltd", email=f"{name}@example.test", status=status)
    user = user_in(name, "Supplier", email=supplier.email)
    SupplierAccount.objects.create(user=user, supplier=supplier)
    return supplier, user


class P1HeaderAssertions:
    def assert_private_download(self, response, content, filename, content_type):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), content)
        self.assertEqual(response["Content-Type"], content_type)
        self.assertTrue(response["Content-Disposition"].startswith("attachment;"))
        self.assertIn(filename, response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")


class P1SafeFilenameTests(APITestCase):
    def test_p1_filename_drops_paths_quotes_and_control_characters(self):
        self.assertEqual(safe_download_filename('../../etc/pa"ss\r\nwd.pdf'), "pa_sswd.pdf")
        self.assertEqual(safe_download_filename("C:\\temp\\report.pdf"), "report.pdf")
        self.assertEqual(safe_download_filename(""), "download")


class P1RequisitionAttachmentDownloadTests(P1HeaderAssertions, TemporaryMediaMixin, APITestCase):
    def setUp(self):
        self.requester = user_in("p1-requester")
        self.head = user_in("p1-head")
        self.department = Department.objects.create(name="P1 Science", code="P1S", head=self.head)
        self.other = user_in("p1-other")

    def make(self, status=Requisition.Status.DRAFT, name="quote.pdf", content=PDF):
        requisition = Requisition.objects.create(
            requester=self.requester, title="P1 request", department=self.department, status=status,
            request_type=Requisition.RequestType.GOODS,
        )
        attachment = RequisitionAttachment.objects.create(
            requisition=requisition, file=SimpleUploadedFile(name, content), original_name=name,
            uploaded_by=self.requester,
        )
        return requisition, attachment

    def url(self, requisition, attachment_id):
        return reverse("requisition-attachment-download", kwargs={"pk": requisition.pk, "attachment_id": attachment_id})

    def detail_status(self, user, requisition):
        self.client.force_authenticate(user)
        return self.client.get(f"/api/requisitions/{requisition.pk}/").status_code

    def test_p1_requester_downloads_exact_bytes_as_attachment(self):
        requisition, attachment = self.make()
        self.client.force_authenticate(self.requester)
        response = self.client.get(self.url(requisition, attachment.pk))
        self.assert_private_download(response, PDF, "quote.pdf", "application/pdf")

    def test_p1_reviewer_of_a_submitted_request_downloads_it(self):
        requisition, attachment = self.make(status=Requisition.Status.SUBMITTED, name="scan.png", content=b"\x89PNG p1")
        self.client.force_authenticate(self.head)
        response = self.client.get(self.url(requisition, attachment.pk))
        self.assert_private_download(response, b"\x89PNG p1", "scan.png", "image/png")

    def test_p1_unknown_types_are_sent_as_octet_stream(self):
        requisition, attachment = self.make(name="notes.html", content=b"<script>x</script>")
        self.client.force_authenticate(self.requester)
        response = self.client.get(self.url(requisition, attachment.pk))
        self.assert_private_download(response, b"<script>x</script>", "notes.html", "application/octet-stream")

    def test_p1_someone_who_cannot_open_the_request_gets_the_detail_status(self):
        for status in (Requisition.Status.DRAFT, Requisition.Status.RETURNED_FOR_REVISION):
            with self.subTest(status=status):
                requisition, attachment = self.make(status=status)
                expected = self.detail_status(self.other, requisition)
                self.assertEqual(expected, 404)
                self.assertEqual(self.client.get(self.url(requisition, attachment.pk)).status_code, expected)

    def test_p1_wrong_attachment_id_for_the_request_is_404(self):
        requisition, _ = self.make()
        _, foreign = self.make()
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get(self.url(requisition, foreign.pk)).status_code, 404)
        self.assertEqual(self.client.get(self.url(requisition, 999999)).status_code, 404)

    def test_p1_missing_file_on_disk_is_404(self):
        requisition, attachment = self.make()
        attachment.file.storage.delete(attachment.file.name)
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get(self.url(requisition, attachment.pk)).status_code, 404)

    def test_p1_anonymous_supplier_and_store_manager_are_denied(self):
        requisition, attachment = self.make(status=Requisition.Status.SUBMITTED)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.url(requisition, attachment.pk)).status_code, (401, 403))
        _, supplier = supplier_user("p1-req-supplier")
        self.client.force_authenticate(supplier)
        self.assertEqual(self.client.get(self.url(requisition, attachment.pk)).status_code, 403)
        # P3: a Store Manager reaches only their own requests; another user's is not found.
        self.client.force_authenticate(user_in("p1-req-store", "Store Manager"))
        self.assertEqual(self.client.get(self.url(requisition, attachment.pk)).status_code, 404)

    def test_p1_attachment_serializer_lists_download_url_without_raw_path(self):
        requisition, attachment = self.make()
        self.client.force_authenticate(self.requester)
        data = self.client.get(f"/api/requisitions/my/{requisition.pk}/attachments/").data
        row = data[0] if isinstance(data, list) else data["results"][0]
        self.assertTrue(row["download_url"].startswith("/api/requisitions/"))
        self.assertNotIn(attachment.file.name, row["download_url"])
        self.assertNotIn(attachment.file.name, row["file"])


class P1QuoteAttachmentDownloadTests(P1HeaderAssertions, APITestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.media = tempfile.mkdtemp(prefix="pms-p1-quotes-")
        cls.addClassCleanup(shutil.rmtree, cls.media, True)
        field = SupplierQuoteAttachment._meta.get_field("file")
        cls.storage_patch = patch.object(field, "storage", FileSystemStorage(location=cls.media))
        cls.storage_patch.start()
        cls.addClassCleanup(cls.storage_patch.stop)

    def setUp(self):
        self.procurement = user_in("p1-procurement", "Procurement Officer")
        self.supplier, self.supplier_user = supplier_user("p1-supplier")
        self.other_supplier, self.other_supplier_user = supplier_user("p1-other-supplier")
        requisition = Requisition.objects.create(
            requester=self.procurement, title="P1 sourcing", status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
        )
        self.solicitation = Solicitation.objects.create(
            requisition=requisition, kind="RFQ", title="P1 RFQ", instructions="Quote",
            closing_at=timezone.now() - timedelta(hours=1), status=Solicitation.Status.PUBLISHED,
            published_at=timezone.now() - timedelta(days=2), published_by=self.procurement,
            created_by=self.procurement,
        )
        self.quote = self.quote_for(self.supplier)
        self.other_quote = self.quote_for(self.other_supplier)
        self.attachment = SupplierQuoteAttachment.objects.create(
            quote=self.quote, file=SimpleUploadedFile("offer.pdf", PDF), original_name="offer.pdf",
        )
        self.other_attachment = SupplierQuoteAttachment.objects.create(
            quote=self.other_quote, file=SimpleUploadedFile("rival.pdf", b"%PDF rival"), original_name="rival.pdf",
        )

    def quote_for(self, supplier):
        invitation = SolicitationInvitation.objects.create(
            solicitation=self.solicitation, supplier=supplier, email=supplier.email,
            delivery_status=SolicitationInvitation.DeliveryStatus.SENT,
        )
        return SupplierQuote.objects.create(invitation=invitation, amount="100.00", response="Offer", reference=f"QUO-P1-{supplier.pk}")

    def supplier_url(self, quote, attachment_id):
        return reverse("supplier-quotation-attachment-download", kwargs={"quotation_id": quote.pk, "attachment_id": attachment_id})

    def staff_url(self, quote, attachment_id):
        return reverse("solicitation-quote-attachment-download", kwargs={
            "pk": self.solicitation.pk, "quote_id": quote.pk, "attachment_id": attachment_id,
        })

    def test_p1_supplier_downloads_own_quote_attachment(self):
        self.client.force_authenticate(self.supplier_user)
        response = self.client.get(self.supplier_url(self.quote, self.attachment.pk))
        self.assert_private_download(response, PDF, "offer.pdf", "application/pdf")

    def test_p1_another_supplier_gets_404(self):
        self.client.force_authenticate(self.other_supplier_user)
        self.assertEqual(self.client.get(self.supplier_url(self.quote, self.attachment.pk)).status_code, 404)

    def test_p1_wrong_attachment_for_the_quote_is_404(self):
        self.client.force_authenticate(self.supplier_user)
        self.assertEqual(self.client.get(self.supplier_url(self.quote, self.other_attachment.pk)).status_code, 404)
        self.client.force_authenticate(self.procurement)
        self.assertEqual(self.client.get(self.staff_url(self.quote, self.other_attachment.pk)).status_code, 404)

    def test_p1_inactive_supplier_and_internal_users_are_denied_supplier_route(self):
        _, pending_user = supplier_user("p1-pending-supplier", status=Supplier.Status.PENDING)
        for user in (pending_user, self.procurement, user_in("p1-store", "Store Manager")):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.get(self.supplier_url(self.quote, self.attachment.pk)).status_code, 403)

    def test_p1_procurement_downloads_after_closing_with_audit(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.get(self.staff_url(self.quote, self.attachment.pk))
        self.assert_private_download(response, PDF, "offer.pdf", "application/pdf")
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.Action.VIEW, details__contains=f"attachment {self.attachment.pk} downloaded",
        ).exists())

    def test_p1_procurement_cannot_download_before_closing(self):
        self.solicitation.closing_at = timezone.now() + timedelta(days=1)
        self.solicitation.save(update_fields=["closing_at"])
        self.client.force_authenticate(self.procurement)
        self.assertEqual(self.client.get(self.staff_url(self.quote, self.attachment.pk)).status_code, 403)

    def test_p1_staff_route_denies_anonymous_supplier_store_manager_and_plain_user(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.staff_url(self.quote, self.attachment.pk)).status_code, (401, 403))
        for user in (self.supplier_user, user_in("p1-store-2", "Store Manager"), user_in("p1-plain")):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.get(self.staff_url(self.quote, self.attachment.pk)).status_code, 403)

    def test_p1_missing_quote_file_on_disk_is_404(self):
        self.attachment.file.storage.delete(self.attachment.file.name)
        self.client.force_authenticate(self.supplier_user)
        self.assertEqual(self.client.get(self.supplier_url(self.quote, self.attachment.pk)).status_code, 404)
        self.client.force_authenticate(self.procurement)
        self.assertEqual(self.client.get(self.staff_url(self.quote, self.attachment.pk)).status_code, 404)

    def test_p1_quote_lists_include_download_urls_without_raw_paths(self):
        self.client.force_authenticate(self.supplier_user)
        data = self.client.get(reverse("supplier-quotation-detail", args=[self.quote.pk])).data
        self.assertEqual(data["attachments"][0]["download_url"], self.supplier_url(self.quote, self.attachment.pk))
        self.client.force_authenticate(self.procurement)
        rows = self.client.get(reverse("solicitation-quotes", args=[self.solicitation.pk])).data
        rows = rows["results"] if isinstance(rows, dict) else rows
        mine = next(row for row in rows if row["id"] == self.quote.pk)
        self.assertEqual(mine["attachments"][0]["download_url"], self.staff_url(self.quote, self.attachment.pk))
        self.assertNotIn(self.attachment.file.name, str(rows))


class SupplierQuotationNegotiationPersistenceTests(APITestCase):
    def setUp(self):
        self.procurement = user_in("quotation-history-procurement", "Procurement Officer")
        self.supplier, self.supplier_user = supplier_user("quotation-history-supplier")
        requisition = Requisition.objects.create(
            requester=self.procurement,
            title="Quotation history request",
            status=Requisition.Status.APPROVED,
            request_type=Requisition.RequestType.GOODS,
        )
        now = timezone.now()
        self.solicitation = Solicitation.objects.create(
            requisition=requisition,
            kind="RFQ",
            title="Quotation history RFQ",
            instructions="Submit a quotation.",
            closing_at=now - timedelta(hours=1),
            status=Solicitation.Status.PUBLISHED,
            published_at=now - timedelta(days=2),
            published_by=self.procurement,
            created_by=self.procurement,
        )
        invitation = SolicitationInvitation.objects.create(
            solicitation=self.solicitation,
            supplier=self.supplier,
            email=self.supplier.email,
            delivery_status=SolicitationInvitation.DeliveryStatus.SENT,
        )
        self.quote = SupplierQuote.objects.create(
            invitation=invitation,
            amount="100.00",
            response="Quotation offer.",
            reference="QUO-HISTORY-001",
        )
        self.client.force_authenticate(self.supplier_user)

    def test_supplier_quotation_returns_rfq_schedule_and_persisted_negotiation_history(self):
        detail_url = reverse("supplier-quotation-detail", args=[self.quote.pk])
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["solicitation_reference"], self.solicitation.reference)
        self.assertEqual(parse_datetime(response.data["solicitation_closing_at"]), self.solicitation.closing_at)
        self.assertIsNone(response.data["solicitation_opening_at"])
        self.assertEqual(response.data["solicitation_effective_status"], "CLOSED")
        self.assertTrue(response.data["solicitation_responses_open"])
        self.assertEqual(response.data["negotiations"], [])

        negotiation_url = reverse("supplier-quotation-negotiations", kwargs={"pk": self.quote.pk})
        procurement_negotiation_url = reverse("quote-negotiations", kwargs={"pk": self.quote.pk})
        supplier_initiation = self.client.post(
            negotiation_url,
            {"action": "OFFER", "amount": "90.00", "message": "Revised price offer."},
            format="json",
        )
        self.assertEqual(supplier_initiation.status_code, 400, supplier_initiation.data)

        self.client.force_authenticate(self.procurement)
        procurement_offer = self.client.post(
            procurement_negotiation_url,
            {"action": "OFFER", "amount": "95.00", "message": "Can you improve this price?"},
            format="json",
        )
        self.assertEqual(procurement_offer.status_code, 201, procurement_offer.data)

        self.client.force_authenticate(self.supplier_user)
        offer = self.client.post(
            negotiation_url,
            {"action": "OFFER", "amount": "90.00", "message": "Revised price offer."},
            format="json",
        )
        self.assertEqual(offer.status_code, 201, offer.data)

        reopened = self.client.get(detail_url)
        self.assertEqual(reopened.status_code, 200, reopened.data)
        self.assertEqual(len(reopened.data["negotiations"]), 2)
        self.assertEqual(reopened.data["negotiations"][0]["actor"], "PROCUREMENT")
        self.assertEqual(reopened.data["negotiations"][1]["amount"], "90.00")
        self.assertEqual(reopened.data["negotiations"][1]["message"], "Revised price offer.")

        self.client.force_authenticate(self.procurement)
        procurement_history = self.client.get(procurement_negotiation_url)
        self.assertEqual(procurement_history.status_code, 200, procurement_history.data)
        self.assertEqual(procurement_history.data[0]["actor"], "PROCUREMENT")
        self.assertEqual(procurement_history.data[1]["amount"], "90.00")
        self.assertEqual(procurement_history.data[1]["actor"], "SUPPLIER")
