from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from approvals.models import ApprovalLevel
from configuration.models import WorkflowRoute, WorkflowRouteStage
from requisitions.models import Requisition, RequisitionReview

from .board_api import token_for
from .models import BoardInvitation, BoardVote


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="https://frontend.example",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class BoardInvitationTests(TestCase):
    password = "Strong!Test-Password942"
    root = "/api/evaluations/"
    queue = root + "board/requisitions-for-review/"

    def setUp(self):
        users = get_user_model().objects
        self.cfo = users.create_user(username="cfo")
        self.cfo.groups.add(Group.objects.get_or_create(name="CFO")[0])
        self.requester = users.create_user(username="requester")
        self.level = ApprovalLevel.objects.create(name="Board review", role="Board")
        self.requisition = self.create_request()
        self.other = self.create_request()
        self.manage = self.root + f"board/requisitions/{self.requisition.pk}/invitations/"
        self.payload = {
            "invitees": [{"full_name": "Board Reviewer", "email": "reviewer@example.com"}],
            "expires_in_days": 7, "decision_due": None, "message": "Please review.",
        }
        self.client = APIClient()
        self.client.force_login(self.cfo)

    def create_request(self):
        request = Requisition.objects.create(
            requester=self.requester, title="Classroom desks", current_level=self.level,
            status=Requisition.Status.SUBMITTED, submitted_at=timezone.now(),
        )
        request.items.create(custom_name="Desk", quantity=2, estimated_unit_cost=100)
        return request

    def invite(self):
        response = self.client.post(self.manage, self.payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return BoardInvitation.objects.get()

    def add_reviewers(self, path, requisition):
        invitees = [
            {"full_name": f"Reviewer {number}", "email": f"reviewer{number}@example.com"}
            for number in (2, 3)
        ]
        response = self.client.post(path, {**self.payload, "invitees": invitees}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return [
            self.accept(BoardInvitation.objects.get(requisition=requisition, email=item["email"]))
            for item in invitees
        ]

    def cast(self, guest, requisition, decision, comment=""):
        csrf = guest.get("/api/auth/session/").json()["csrfToken"]
        return guest.post(self.root + f"board/requisitions/{requisition.pk}/decision/",
                          {"decision": decision, "comment": comment}, format="json", HTTP_X_CSRFTOKEN=csrf)

    def link(self, invitation):
        return self.root + f"board-invitations/{token_for(invitation.nonce)}/"

    def acceptance(self):
        return {"full_name": "Board Reviewer", "phone": "", "password": self.password,
                "password_confirm": self.password, "confidentiality": True}

    def accept(self, invitation):
        guest = APIClient(enforce_csrf_checks=True)
        csrf = guest.get("/api/auth/session/").json()["csrfToken"]
        response = guest.post(self.link(invitation), self.acceptance(), format="json", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["authenticated"])
        return guest

    def test_link_replacement_and_delivery_retry(self):
        with (
            patch("evaluations.board_api.send_mail", side_effect=RuntimeError),
            self.assertLogs("evaluations.board_api", level="WARNING"),
        ):
            invitation = self.invite()
        self.assertEqual(invitation.delivery_status, "FAILED")
        old = self.link(invitation)
        response = self.client.post(f"{self.manage}{invitation.pk}/link/")
        self.assertEqual(response.status_code, 200)
        invitation.refresh_from_db()
        self.assertTrue(response.data["link"].endswith(token_for(invitation.nonce)))
        self.assertEqual(self.client.get(old).status_code, 404)
        self.assertEqual(self.client.post(f"{self.manage}{invitation.pk}/resend/").status_code, 200)
        self.assertIn("Please review.", mail.outbox[0].body)
        self.assertIn(response.data["link"], mail.outbox[0].body)

    def test_acceptance_is_single_use_and_scope_is_enforced(self):
        invitation = self.invite()
        self.assertFalse(self.client.get(self.link(invitation)).data["account_exists"])
        guest = self.accept(invitation)
        self.assertEqual(guest.post(self.link(invitation), self.acceptance(), format="json").status_code, 403)
        csrf = guest.get("/api/auth/session/").json()["csrfToken"]
        self.assertEqual(guest.post(self.link(invitation), self.acceptance(), format="json",
                                    HTTP_X_CSRFTOKEN=csrf).status_code, 400)
        self.assertEqual([row["id"] for row in guest.get(self.queue).data["results"]], [self.requisition.pk])
        self.assertEqual(guest.get(f"/api/requisitions/{self.requisition.pk}/").status_code, 200)
        self.assertEqual(guest.get(f"/api/requisitions/{self.other.pk}/").status_code, 404)
        self.assertEqual(guest.get("/api/requisitions/").status_code, 403)
        self.assertEqual(guest.get(self.manage).status_code, 403)
        def decision(pk):
            return self.root + f"board/requisitions/{pk}/decision/"

        self.assertEqual(guest.post(decision(self.other.pk), {"decision": "approved"}, format="json",
                                    HTTP_X_CSRFTOKEN=csrf).status_code, 403)
        second, third = self.add_reviewers(self.manage, self.requisition)
        procurement = APIClient()
        officer = get_user_model().objects.create_user(username="procurement")
        officer.groups.add(Group.objects.get_or_create(name="Procurement")[0])
        procurement.force_login(officer)
        rfq = {
            "requisition": self.requisition.pk, "kind": "RFQ", "title": "Desks RFQ",
            "closing_at": (timezone.now() + timedelta(days=3)).isoformat(),
            "instructions": "Quote for two classroom desks.",
        }
        rfq_path = "/api/requisitions/solicitations/"

        first = self.cast(guest, self.requisition, "approved", "Agreed")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertFalse(first.data["closed"])
        self.assertEqual(first.data["status"], Requisition.Status.SUBMITTED)
        self.assertTrue(first.data["receipt"])
        self.assertEqual(self.cast(guest, self.requisition, "approved").status_code, 400)
        premature = procurement.post(rfq_path, rfq, format="json")
        self.assertEqual(premature.status_code, 400, premature.data)
        self.assertIn("approved, unarchived", str(premature.data))
        self.assertFalse(RequisitionReview.objects.filter(requisition=self.requisition).exists())

        final = self.cast(second, self.requisition, "approved")
        self.assertEqual(final.status_code, 200, final.data)
        self.assertTrue(final.data["closed"])
        self.assertEqual(final.data["status"], Requisition.Status.APPROVED)
        self.assertEqual(self.cast(third, self.requisition, "rejected", "Too costly").status_code, 403)
        self.assertEqual(third.get(self.queue).data["results"], [])
        self.assertEqual(BoardVote.objects.count(), 2)
        self.assertEqual(RequisitionReview.objects.get(requisition=self.requisition).decision, "approved")
        draft = procurement.post(rfq_path, rfq, format="json")
        self.assertEqual(draft.status_code, 201, draft.data)
        self.assertEqual(draft.data["status"], "DRAFT")

    def test_revoking_accepted_invitation_removes_access(self):
        invitation = self.invite()
        guest = self.accept(invitation)
        self.assertEqual(self.client.post(f"{self.manage}{invitation.pk}/revoke/").status_code, 200)
        self.assertEqual(guest.get(self.queue).data["results"], [])
        self.assertEqual(guest.get(f"/api/requisitions/{self.requisition.pk}/").status_code, 404)

    def test_upcoming_stage_and_expired_invitation(self):
        prior = ApprovalLevel.objects.create(name="CFO", role="CFO")
        route = WorkflowRoute.objects.create(name="Board route", code="board-route")
        WorkflowRouteStage.objects.create(route=route, name="CFO", order=1, approval_level=prior)
        WorkflowRouteStage.objects.create(route=route, name="Board", order=2, approval_level=self.level)
        self.requisition.current_level = prior
        self.requisition.workflow_route = route
        self.requisition.save()
        invitation = self.invite()
        guest = self.accept(invitation)
        self.assertEqual(guest.get(self.queue).data["results"], [])
        self.assertEqual(guest.get(f"/api/requisitions/{self.requisition.pk}/").status_code, 403)
        self.requisition.current_level = self.level
        self.requisition.save()
        self.assertEqual(len(guest.get(self.queue).data["results"]), 1)
        BoardInvitation.objects.filter(pk=invitation.pk).update(
            accepted_at=None, accepted_by=None, expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(self.client.get(self.link(invitation)).data["status"], "EXPIRED")

    def test_non_cfo_cannot_manage_invitations(self):
        self.client.force_login(self.requester)
        self.assertEqual(self.client.get(self.manage).status_code, 403)
        self.assertEqual(self.client.post(self.manage, self.payload, format="json").status_code, 403)

    def test_existing_invited_account_can_add_a_request_and_reject(self):
        original = self.invite()
        guest = self.accept(original)
        second_path = self.root + f"board/requisitions/{self.other.pk}/invitations/"
        self.assertEqual(self.client.post(second_path, self.payload, format="json").status_code, 201)
        second = BoardInvitation.objects.get(requisition=self.other)
        self.assertTrue(self.client.get(self.link(second)).data["account_exists"])
        self.accept(second)
        original.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(original.accepted_by_id, second.accepted_by_id)

        second_reviewer, _ = self.add_reviewers(second_path, self.other)
        self.assertEqual(self.cast(guest, self.other, "rejected").status_code, 400)
        first = self.cast(guest, self.other, "rejected", "Insufficient evidence")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertFalse(first.data["closed"])
        response = self.cast(second_reviewer, self.other, "rejected", "Too costly")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["closed"])
        self.assertEqual(response.data["status"], Requisition.Status.REJECTED)
        self.assertEqual(RequisitionReview.objects.get(requisition=self.other).decision, "rejected")
