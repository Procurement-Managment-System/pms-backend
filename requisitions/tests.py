"""Tests for emergency requisition escalation (REQ-05)."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from notifications.models import Notification, NotificationEvent

from .models import Requisition

User = get_user_model()


class EmergencyRequisitionTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_procurement_config")
        finance_group = Group.objects.create(name="Finance")
        Group.objects.create(name="Procurement Manager")
        cls.requester = User.objects.create_user(
            username="requester", password="pass12345"
        )
        cls.other = User.objects.create_user(
            username="other-user", password="pass12345"
        )
        cls.admin = User.objects.create_user(
            username="req-admin", password="pass12345", is_staff=True
        )
        cls.finance = User.objects.create_user(
            username="finance-officer", password="pass12345"
        )
        cls.finance.groups.add(finance_group)

    def _create(self, **overrides):
        payload = {"title": "Generator fuel", "request_type": "GOODS"}
        payload.update(overrides)
        self.client.force_authenticate(self.requester)
        return self.client.post(reverse("requisition-list"), payload, format="json")

    # ------------------------------------------------------------- AC 1
    def test_emergency_without_justification_is_rejected_on_create(self):
        response = self._create(is_emergency=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("emergency_justification", response.data)

    def test_emergency_with_blank_justification_is_rejected_on_create(self):
        response = self._create(is_emergency=True, emergency_justification="   ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("emergency_justification", response.data)

    # ------------------------------------------------------------- AC 3
    def test_emergency_with_justification_routes_to_expedited_path(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Operating theatre has no power.",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(response.data["is_emergency"])
        self.assertEqual(
            response.data["emergency_justification"],
            "Operating theatre has no power.",
        )

        requisition = Requisition.objects.get(pk=response.data["id"])
        submit = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(submit.status_code, status.HTTP_200_OK, submit.data)
        self.assertEqual(submit.data["status"], Requisition.Status.SUBMITTED)

        requisition.refresh_from_db()
        self.assertIsNotNone(requisition.workflow_route)
        self.assertTrue(requisition.workflow_route.is_emergency_path)
        self.assertIsNotNone(requisition.submitted_at)

    # ------------------------------------------------------------- AC 2
    def test_emergency_submit_without_justification_is_blocked(self):
        requisition = Requisition.objects.create(
            requester=self.requester,
            title="Emergency water",
            request_type=Requisition.RequestType.SERVICES,
            is_emergency=True,
            emergency_justification="",
        )
        self.client.force_authenticate(self.requester)
        response = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("emergency_justification", response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DRAFT)

    # ------------------------------------------------------------- AC 4
    def test_approvers_see_emergency_marking_and_justification(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Critical medical stock-out.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )

        self.client.force_authenticate(self.finance)
        detail = self.client.get(reverse("requisition-detail", args=[requisition.pk]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.data)
        self.assertTrue(detail.data["is_emergency"])
        self.assertEqual(
            detail.data["emergency_justification"], "Critical medical stock-out."
        )
        self.assertTrue(
            Requisition.objects.get(pk=requisition.pk).workflow_route.is_emergency_path
        )

    # ------------------------------------------------------- permissions
    def test_general_user_can_raise_and_list_own_requisitions(self):
        self._create(is_emergency=False)
        Requisition.objects.create(
            requester=self.other,
            title="Someone else's",
            request_type=Requisition.RequestType.GOODS,
        )
        self.client.force_authenticate(self.requester)
        response = self.client.get(reverse("requisition-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["title"], "Generator fuel")

    def test_general_user_cannot_access_another_users_requisition(self):
        foreign = Requisition.objects.create(
            requester=self.other,
            title="Private",
            request_type=Requisition.RequestType.GOODS,
        )
        self.client.force_authenticate(self.requester)
        response = self.client.get(
            reverse("requisition-detail", args=[foreign.pk])
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_anonymous_cannot_create_requisition(self):
        response = self.client.post(
            reverse("requisition-list"),
            {"title": "Anonymous", "request_type": "GOODS"},
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    # ---------------------------------------------------- notifications
    def test_emergency_submission_alerts_route_approvers(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Urgent repair needed.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.finance,
                event=NotificationEvent.APPROVAL_REQUEST,
            ).exists()
        )

    def test_emergency_submission_falls_back_to_staff_when_no_approvers(self):
        Group.objects.get(name="Finance").user_set.clear()
        response = self._create(
            is_emergency=True,
            emergency_justification="Urgent repair needed.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin,
                event=NotificationEvent.APPROVAL_REQUEST,
            ).exists()
        )

    # ------------------------------------------------------------ audit
    def test_emergency_flag_and_routing_are_audited(self):
        response = self._create(
            is_emergency=True,
            emergency_justification="Audit trail check.",
        )
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                changes__is_emergency__isnull=False,
            ).exists()
        )
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                details__icontains="expedited",
            ).exists()
        )

    # ------------------------------------------------------- non-emergency
    def test_standard_requisition_routes_to_non_emergency_route(self):
        response = self._create(is_emergency=False)
        requisition = Requisition.objects.get(pk=response.data["id"])
        self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        requisition.refresh_from_db()
        self.assertIsNotNone(requisition.workflow_route)
        self.assertFalse(requisition.workflow_route.is_emergency_path)
