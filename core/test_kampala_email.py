from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core import mail
from django.test import TestCase, override_settings
from pypdf import PdfReader

from configuration.services import format_kampala_datetime
from evaluations import committee_api
from requisitions import sourcing
from requisitions.sourcing_documents import generate_document


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class KampalaEmailTests(TestCase):
    closing = datetime(2026, 11, 21, 21, 30, tzinfo=UTC)
    local_closing = "22 November 2026, 00:30 EAT"

    def test_formats_aware_datetime_and_iso_string(self):
        self.assertEqual(format_kampala_datetime(self.closing), self.local_closing)
        self.assertEqual(format_kampala_datetime(self.closing.isoformat()), self.local_closing)

    def test_solicitation_email_and_pdf_show_same_kampala_closing(self):
        requisition = SimpleNamespace(is_archived=False)
        solicitation = SimpleNamespace(
            reference="RFQ-SAMPLE", title="Sample", instructions="Submit a quote.",
            kind="RFQ", get_kind_display=lambda: "Request for quotation",
            closing_at=self.closing, status="PUBLISHED", effective_status="PUBLISHED",
            requisition=requisition, request_links=Mock(), prepared_quotation_id=None,
            kind="RFQ", published_at=self.closing - timedelta(days=1), published_pdf=None,
        )
        solicitation.request_links.select_related.return_value.prefetch_related.return_value = []
        solicitation.requirements = {
            "kind": "Request for quotation", "title": solicitation.title,
            "reference": solicitation.reference, "closing_at": self.closing.isoformat(),
            "instructions": solicitation.instructions, "lots": [],
        }
        invitation = SimpleNamespace(
            solicitation=solicitation, supplier=SimpleNamespace(status="ACTIVE", name="Sample supplier"),
            supplier_id=1, email="supplier@example.test", delivery_status="PENDING",
            delivery_attempts=0, save=Mock(),
        )
        with patch.object(sourcing.SolicitationInvitation, "objects") as records, patch.object(sourcing, "record_audit"):
            records.select_for_update.return_value.select_related.return_value.get.return_value = invitation
            sourcing.deliver_invitation(1, "https://portal.example.test/", Mock())
        self.assertIn(f"Closing date: {self.local_closing}", mail.outbox[0].body)
        html = mail.outbox[0].alternatives[0].content
        self.assertIn(self.local_closing, html)
        self.assertIn('href="https://portal.example.test/"', html)
        self.assertIn("View RFQ and submit quote", html)
        self.assertEqual(mail.outbox[0].attachments[0].filename, "RFQ-SAMPLE.pdf")
        pdf, _ = generate_document(solicitation)
        self.assertIn(f"Closing: {self.local_closing}", PdfReader(BytesIO(pdf)).pages[0].extract_text())

    def test_committee_invitation_and_reminder_show_kampala_time(self):
        assignment = SimpleNamespace(
            committee=SimpleNamespace(solicitation=SimpleNamespace(reference="RFQ-SAMPLE"), deadline=None),
            member=SimpleNamespace(email="member@example.test"),
            link_expires_at=self.closing, save=Mock(),
        )
        with patch.object(committee_api.EvaluationAccessToken, "objects"), patch.object(committee_api, "_audit"):
            committee_api._send_invite(assignment, Mock())
            assignment.committee.deadline = self.closing
            committee_api._send_invite(assignment, Mock())
        self.assertIn("Deadline: Not specified", mail.outbox[0].body)
        self.assertIn(f"Deadline: {self.local_closing}", mail.outbox[1].body)
        self.assertIn(f"Link expires: {self.local_closing}", mail.outbox[1].body)

        with patch.object(committee_api.CommitteeAssignment, "objects") as records:
            records.filter.return_value.exclude.return_value.select_related.return_value = [assignment]
            committee_api.process_committee_reminders(now=self.closing - timedelta(days=2))
        self.assertIn(f"valid until {self.local_closing}.", mail.outbox[2].body)
        self.assertIn(f"Evaluation deadline: {self.local_closing}", mail.outbox[2].body)
        self.assertIn("Use the secure link in your earlier invitation email.", mail.outbox[2].body)
