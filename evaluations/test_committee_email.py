"""Committee invitation and reminder emails: delivery status and wording."""
from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from django.utils import timezone

from configuration.services import format_kampala_datetime
from notifications.models import Notification, NotificationEvent
from requisitions.models import Solicitation, SolicitationRequisition, SupplierQuote
from requisitions.tests import RequisitionTestBase, SolicitationSetup

from . import committee_api
from .models import CommitteeAssignment, EvaluationAccessToken

CONSOLE = "django.core.mail.backends.console.EmailBackend"
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
NOT_SET_UP = "Email is not set up on this server."


class CommitteeSetup(SolicitationSetup):
    def setUp(self):
        super().setUp()
        self.solicitation = self.published()
        # Close the solicitation; it must still have closed after it was published.
        Solicitation.objects.filter(pk=self.solicitation.pk).update(
            published_at=timezone.now() - timedelta(hours=2),
            closing_at=timezone.now() - timedelta(hours=1),
        )
        self.base = f"/api/requisitions/solicitations/{self.solicitation.pk}/committee/"
        criteria = self.client.put(f"{self.base}criteria/", {
            "technical_weight": 100, "commercial_weight": 0,
            "criteria": [{"section": "technical", "name": "Quality", "weight": 100}],
        }, format="json")
        self.assertEqual(criteria.status_code, 200, criteria.data)
        mail.outbox = []

    def invite(self):
        return self.client.post(f"{self.base}assignments/", {
            "full_name": "Grace Member", "email": "grace.member@example.test",
        }, format="json")


@override_settings(EMAIL_BACKEND=LOCMEM, FRONTEND_URL="https://pms.example.test/")
class CommitteeEmailTests(CommitteeSetup, RequisitionTestBase):

    def test_invited_supplier_email_cannot_be_used_for_committee(self):
        email = self.solicitation.invitations.first().email
        result = self.client.post(f"{self.base}assignments/", {"full_name": "Supplier", "email": email}, format="json")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(len(mail.outbox), 0)

    def test_member_sees_bidder_names_and_request_dates_before_declaration(self):
        self.requisition.required_date = date(2027, 1, 18)
        self.requisition.save(update_fields=["required_date"])
        second_request = self.make_requisition()
        second_request.required_date = date(2027, 1, 23)
        second_request.save(update_fields=["required_date"])
        SolicitationRequisition.objects.create(solicitation=self.solicitation, requisition=second_request)
        invitation = self.solicitation.invitations.first()
        SupplierQuote.objects.create(
            invitation=invitation, amount=120000, response="Detailed offer",
            delivery_days=7, delivery_date=date(2027, 1, 16),
        )
        self.assertEqual(self.invite().status_code, 201)
        token = mail.outbox[0].body.split("/committee-evaluation/")[1].split()[0]
        url = f"/api/evaluations/committee/{token}/"
        self.client.force_authenticate(user=None)

        preview = self.client.get(url)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["bidders"], [{"id": invitation.supplier_id, "name": invitation.supplier.name}])
        self.assertEqual(preview.data["quotes"], [])
        self.assertEqual(preview.data["requisition"]["required_date"], "2027-01-18")
        self.assertEqual([row["required_date"] for row in preview.data["delivery_requirements"]], [
            "2027-01-18", "2027-01-23",
        ])

        declared = self.client.post(f"{url}declaration/", {"status": "none"}, format="json")
        self.assertEqual(declared.status_code, 200, declared.data)
        self.assertEqual(declared.data["quotes"][0]["delivery_days"], 7)
        self.assertEqual(declared.data["quotes"][0]["delivery_date"], "2027-01-16")

    def failure_notices(self):
        return Notification.objects.filter(
            recipient=self.officer, event=NotificationEvent.COMMITTEE_INVITATION_FAILED,
        )

    def invitation_lines(self, assignment):
        reference = self.solicitation.reference
        committee = assignment.committee
        return [
            f"You have been invited to evaluate bids for {reference}.",
            f"Deadline: {format_kampala_datetime(committee.deadline)}",
            f"Link expires: {format_kampala_datetime(assignment.link_expires_at)}",
            "https://pms.example.test/committee-evaluation/",
        ]

    def test_not_configured_marks_failed_notifies_and_sends_nothing(self):
        with override_settings(EMAIL_BACKEND=CONSOLE), patch.object(committee_api, "send_mail") as send:
            response = self.invite()
        self.assertEqual(response.status_code, 201, response.data)
        send.assert_not_called()
        self.assertEqual(mail.outbox, [])
        row = response.data["assignments"][0]
        self.assertEqual(row["delivery_status"], "FAILED")
        self.assertEqual(set(row), {
            "id", "member_name", "member_email", "status", "invited_at", "last_sent_at",
            "link_expires_at", "delivery_status", "declaration", "submitted_at",
            "recommendation", "scores",
        })
        assignment = CommitteeAssignment.objects.get(pk=row["id"])
        self.assertEqual(assignment.delivery_status, CommitteeAssignment.DeliveryStatus.FAILED)
        self.assertEqual(assignment.last_error, NOT_SET_UP)
        self.assertEqual(assignment.status, CommitteeAssignment.Status.INVITED)
        self.assertTrue(EvaluationAccessToken.objects.filter(assignment=assignment, revoked_at__isnull=True).exists())
        notice = self.failure_notices().get()
        self.assertEqual(notice.title, "Committee invitation failed")
        self.assertIn(NOT_SET_UP, notice.message)

    def test_configured_sends_invitation_as_before(self):
        response = self.invite()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        assignment = CommitteeAssignment.objects.get()
        self.assertEqual(message.to, ["grace.member@example.test"])
        self.assertEqual(message.subject, f"Evaluation committee invitation: {self.solicitation.reference}")
        for line in self.invitation_lines(assignment):
            self.assertIn(line, message.body)
        self.assertEqual(assignment.delivery_status, CommitteeAssignment.DeliveryStatus.SENT)
        self.assertEqual(assignment.last_error, "")
        self.assertFalse(self.failure_notices().exists())

    def test_resend_after_configuring_email_works(self):
        with override_settings(EMAIL_BACKEND=CONSOLE):
            created = self.invite()
        assignment = CommitteeAssignment.objects.get(pk=created.data["assignments"][0]["id"])
        first_token = EvaluationAccessToken.objects.get(assignment=assignment)
        response = self.client.post(f"{self.base}assignments/{assignment.pk}/resend/", format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["assignments"][0]["delivery_status"], "SENT")
        assignment.refresh_from_db()
        self.assertEqual(assignment.last_error, "")
        self.assertEqual(len(mail.outbox), 1)
        first_token.refresh_from_db()
        self.assertIsNotNone(first_token.revoked_at)
        token = mail.outbox[0].body.split("/committee-evaluation/")[1].split()[0]
        opened = self.client.get(f"/api/evaluations/committee/{token}/")
        self.assertEqual(opened.status_code, 200, opened.data)

    def due_assignment(self):
        self.invite()
        assignment = CommitteeAssignment.objects.select_related("committee").get()
        committee = assignment.committee
        committee.deadline = timezone.now() + timedelta(days=2)
        committee.save(update_fields=["deadline"])
        mail.outbox = []
        return assignment

    def test_reminder_not_configured_marks_failed_and_sends_nothing(self):
        assignment = self.due_assignment()
        with override_settings(EMAIL_BACKEND=CONSOLE), patch.object(committee_api, "send_mail") as send:
            self.assertEqual(committee_api.process_committee_reminders(), 0)
            # The job repeats; Procurement is told only once.
            self.assertEqual(committee_api.process_committee_reminders(), 0)
        send.assert_not_called()
        self.assertEqual(mail.outbox, [])
        assignment.refresh_from_db()
        self.assertEqual(assignment.delivery_status, CommitteeAssignment.DeliveryStatus.FAILED)
        self.assertEqual(assignment.last_error, NOT_SET_UP)
        self.assertIsNone(assignment.reminder_sent_at)
        notice = self.failure_notices().get()
        self.assertEqual(notice.title, "Committee reminder failed")
        self.assertIn(NOT_SET_UP, notice.message)

    def test_reminder_configured_sends_once(self):
        assignment = self.due_assignment()
        self.assertEqual(committee_api.process_committee_reminders(), 1)
        self.assertEqual(committee_api.process_committee_reminders(), 0)
        self.assertEqual(len(mail.outbox), 1)
        assignment.refresh_from_db()
        self.assertIsNotNone(assignment.reminder_sent_at)
        self.assertEqual(assignment.delivery_status, CommitteeAssignment.DeliveryStatus.SENT)

    def test_invitation_text_keeps_old_lines_and_adds_guidance(self):
        self.invite()
        assignment = CommitteeAssignment.objects.select_related("committee").get()
        body = mail.outbox[0].body
        token = body.split("/committee-evaluation/")[1].split()[0]
        reference = self.solicitation.reference
        old_text = (
            f"You have been invited to evaluate bids for {reference}.\n"
            f"Deadline: {format_kampala_datetime(assignment.committee.deadline)}\n"
            f"Link expires: {format_kampala_datetime(assignment.link_expires_at)}\n\n"
            f"https://pms.example.test/committee-evaluation/{token}"
        )
        self.assertIn(old_text, body)
        self.assertTrue(body.startswith("Dear Grace Member,\n"))
        for line in [
            "Open the link, review the supplier list, state any conflict of interest, then score the bids.",
            "This link is personal. Please do not forward it.",
            "If you were not expecting this invitation, you can ignore this email or contact the procurement office.",
        ]:
            self.assertIn(line, body.splitlines())
        self.assertEqual(body.splitlines()[-1], "GreenHill Procurement")
        self.assertEqual(mail.outbox[0].subject, f"Evaluation committee invitation: {reference}")

    def test_reminder_text_keeps_old_lines_and_adds_resend_hint(self):
        assignment = self.due_assignment()
        committee_api.process_committee_reminders()
        body = mail.outbox[0].body
        reference = self.solicitation.reference
        old_text = (
            f"Please complete your evaluation for {reference}. "
            f"Your existing secure link remains valid until {format_kampala_datetime(assignment.link_expires_at)}.\n"
            f"Evaluation deadline: {format_kampala_datetime(assignment.committee.deadline)}\n"
            "Use the secure link in your earlier invitation email."
        )
        self.assertIn(old_text, body)
        self.assertEqual(
            body.splitlines()[-1],
            "If you cannot find your invitation email, ask the procurement office to resend it.",
        )
        self.assertEqual(mail.outbox[0].subject, f"Reminder: committee evaluation due {reference}")


@override_settings(EMAIL_BACKEND=LOCMEM, FRONTEND_URL="https://pms.example.test/")
class CommitteeJustificationTests(CommitteeSetup, RequisitionTestBase):
    """UAT 22 Dec: members score quality by hand and justify each technical score."""

    def test_technical_scores_need_a_justification_before_submission(self):
        quote = SupplierQuote.objects.create(invitation=self.solicitation.invitations.first(), amount=100, response="Offer")
        self.assertEqual(self.invite().status_code, 201)
        token = mail.outbox[0].body.split("/committee-evaluation/")[1].split()[0]
        url = f"/api/evaluations/committee/{token}/"
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.post(f"{url}declaration/", {"status": "none"}, format="json").status_code, 200)
        committee = self.solicitation.evaluation_committee
        committee.minimum_members = 1
        committee.save(update_fields=["minimum_members"])
        criterion = committee.criteria.get()
        recommendation = {"recommendation": {"decision": "award", "quote": quote.pk, "justification": "Best quality"}}

        saved = self.client.put(f"{url}scores/", {"scores": [{"quote": quote.pk, "criterion": criterion.pk, "score": 80, "comment": " "}]}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        refused = self.client.post(f"{url}submit/", recommendation, format="json")
        self.assertEqual((refused.status_code, refused.data["code"]), (409, "justification_required"))

        self.client.put(f"{url}scores/", {"scores": [{"quote": quote.pk, "criterion": criterion.pk, "score": 80,
                                                     "comment": "Sturdy frames, matches the sample."}]}, format="json")
        self.assertEqual(self.client.post(f"{url}submit/", recommendation, format="json").status_code, 200)
        committee.refresh_from_db()
        bid = committee.recommendation.bid_evaluation
        self.assertEqual(bid.recommended_quote_id, quote.pk)
        self.assertEqual(bid.source, "COMMITTEE")
        self.assertFalse(self.solicitation.awards.exists())
        from requisitions.serializers import BidEvaluationSerializer
        self.assertEqual(BidEvaluationSerializer(bid).data["committee_members"],
                         [committee.assignments.get().member.full_name])

    def test_split_results_exclude_recused_member_and_go_to_cfo_once(self):
        quote = SupplierQuote.objects.create(invitation=self.solicitation.invitations.first(), amount=100, response="Offer")
        committee = self.solicitation.evaluation_committee
        committee.minimum_members = 2
        committee.save(update_fields=["minimum_members"])
        criterion = committee.criteria.get()
        for name in ("Ann", "Ben", "Chris"):
            response = self.client.post(f"{self.base}assignments/", {
                "full_name": name, "email": f"{name.lower()}@example.test",
            }, format="json")
            self.assertEqual(response.status_code, 201, response.data)
        urls = ["/api/evaluations/committee/" + message.body.split("/committee-evaluation/")[1].split()[0] + "/"
                for message in mail.outbox if "/committee-evaluation/" in message.body]
        self.assertEqual(len(urls), 3)
        self.client.force_authenticate(user=None)
        for url, decision in zip(urls, ("award", "rebid", "recused")):
            scores = {"scores": [{"quote": quote.pk, "criterion": criterion.pk, "score": 85, "comment": "Fits"}]}
            self.assertEqual(self.client.put(f"{url}scores/", scores, format="json").status_code, 409)
            declaration = self.client.post(f"{url}declaration/", {
                "status": "recused" if decision == "recused" else "none", "details": "Supplier is a relative",
            }, format="json")
            self.assertEqual(declaration.status_code, 200, declaration.data)
            if decision == "recused":
                self.assertNotEqual(self.client.put(f"{url}scores/", scores, format="json").status_code, 200)
                continue
            self.assertEqual(self.client.put(f"{url}scores/", scores, format="json").status_code, 200)
            result = self.client.post(f"{url}submit/", {"recommendation": {
                "decision": decision, "quote": quote.pk if decision == "award" else None, "justification": "Review",
            }}, format="json")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertFalse(self.solicitation.bid_evaluations.exists())
        bid = self.solicitation.bid_evaluations.get()
        self.assertEqual(bid.recommendation, "review")
        self.assertIsNone(bid.recommended_quote_id)
        self.assertEqual(bid.member_count, 2)
        self.assertNotIn("Chris", bid.notes)
