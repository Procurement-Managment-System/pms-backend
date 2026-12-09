from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from approvals.models import ApprovalLevel
from configuration.models import ProcurementRule, WorkflowRoute, WorkflowRouteStage
from evaluations.board_access import is_board_level
from evaluations.models import BoardBallot
from requisitions.models import Requisition, RequisitionItem
from requisitions.services import resolve_workflow_route


class CollectiveBoardTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.requester = User.objects.create_user(username="requester", email="requester@test.example")
        self.members = [User.objects.create_user(username=f"member{i}", email=f"member{i}@test.example") for i in range(3)]
        group = Group.objects.create(name="Board Member")
        for member in self.members:
            member.groups.add(group)
        self.level = ApprovalLevel.objects.create(name="Board approval", role="Board Member", order=10)
        self.req = Requisition.objects.create(requester=self.requester, title="Bus", status="SUBMITTED",
                                              submitted_at=timezone.now(), current_level=self.level)
        self.client = APIClient()
        self.base = "/api/evaluations/board"
        self.client.force_authenticate(self.members[0])

    def test_permanent_member_can_review_and_vote_without_invitation(self):
        response = self.client.get(f"{self.base}/requisitions-for-review/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["results"][0]["assigned_count"], 3)
        response = self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "approved"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["closed"])
        self.assertEqual(BoardBallot.objects.get().votes.count(), 1)
        history = self.client.get(f"{self.base}/my-decisions/")
        self.assertEqual(history.data["results"][0]["my_vote"], "approved")
        self.assertEqual(self.client.get(f"{self.base}/requisitions-for-review/").data["count"], 0)
        self.assertEqual(self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "approved"}).status_code, 400)

    def test_unassigned_user_cannot_vote(self):
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "approved"}).status_code, 403)

    def test_committee_is_not_board(self):
        level = ApprovalLevel.objects.create(name="Evaluation Committee", role="Evaluation Committee", order=20)
        self.assertFalse(is_board_level(level))

    def test_board_value_band_requires_board_route_without_affecting_ordinary_route(self):
        normal = WorkflowRoute.objects.create(name="Ordinary", code="NORMAL", selection_priority=1)
        special = WorkflowRoute.objects.create(name="Board", code="BOARD", selection_priority=2)
        WorkflowRouteStage.objects.create(route=special, name="Board", approval_level=self.level, order=1)
        ProcurementRule.objects.create(name="Board value", code="B", procurement_method="open_tender",
                                       min_amount=100, requires_board_approval=True)
        self.assertEqual(resolve_workflow_route(self.req), normal)
        scenario = Requisition(requester=self.requester, title="Simulation", request_type="goods")
        self.assertEqual(resolve_workflow_route(scenario, scenario_amount=50), normal)
        self.assertEqual(resolve_workflow_route(scenario, scenario_amount=200), special)
        RequisitionItem.objects.create(requisition=self.req, custom_name="Bus", quantity=1, estimated_unit_cost=200)
        self.assertEqual(resolve_workflow_route(self.req), special)

    def test_clarification_and_deadline_are_board_scoped(self):
        from datetime import timedelta
        from evaluations.models import BoardClarification
        response = self.client.post(f"{self.base}/requisitions/{self.req.pk}/clarifications/", {"question": "Confirm the pricing."})
        self.assertEqual(response.status_code, 201, response.data)
        question = BoardClarification.objects.get()
        self.assertEqual(question.member, self.members[0])
        due = (timezone.localdate() + timedelta(days=5)).isoformat()
        self.assertEqual(self.client.post(f"{self.base}/requisitions/{self.req.pk}/deadline/", {"decision_due": due}).status_code, 403)
        cfo = get_user_model().objects.create_user(username="cfo", email="cfo@test.example")
        cfo.groups.add(Group.objects.create(name="CFO"))
        self.client.force_authenticate(cfo)
        response = self.client.post(f"{self.base}/requisitions/{self.req.pk}/deadline/", {"decision_due": due})
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(f"{self.base}/requisitions/{self.req.pk}/clarifications/{question.pk}/respond/", {"response": "Pricing confirmed."})
        self.assertEqual(response.status_code, 200, response.data)
        self.client.force_authenticate(self.members[0])
        row = self.client.get(f"{self.base}/requisitions-for-review/").data["results"][0]
        self.assertEqual(row["clarifications"][0]["response"], "Pricing confirmed.")
        self.assertEqual(str(row["decision_due"]), due)

    def test_majority_rejection_closes_only_after_second_vote(self):
        from requisitions.models import RequisitionReview
        first = self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "rejected", "comment": "Not justified"})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertFalse(first.data["closed"])
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, "SUBMITTED")
        self.client.force_authenticate(self.members[1])
        second = self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "rejected", "comment": "Not justified"})
        self.assertEqual(second.status_code, 200, second.data)
        self.assertTrue(second.data["closed"])
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, "REJECTED")
        self.assertEqual(RequisitionReview.objects.filter(requisition=self.req).count(), 1)

    def test_majority_approval_closes_after_second_vote(self):
        from requisitions.models import RequisitionReview
        RequisitionItem.objects.create(requisition=self.req, custom_name="Bus", quantity=1, estimated_unit_cost=200)
        first = self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "approved"})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertFalse(first.data["closed"])
        self.client.force_authenticate(self.members[1])
        second = self.client.post(f"{self.base}/requisitions/{self.req.pk}/decision/", {"decision": "approved"})
        self.assertEqual(second.status_code, 200, second.data)
        self.assertTrue(second.data["closed"])
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, "APPROVED")
        self.assertEqual(RequisitionReview.objects.filter(requisition=self.req).count(), 1)
