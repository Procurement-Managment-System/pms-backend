"""Tests for emergency requisition escalation (REQ-05)."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from notifications.models import Notification, NotificationEvent

from .models import Requisition, SpecificationDelegation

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


class SpecificationDelegationTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_procurement_config")
        cls.requester = User.objects.create_user(
            username="spec-requester", password="pass12345"
        )
        cls.delegate = User.objects.create_user(
            username="spec-delegate", password="pass12345"
        )
        cls.other = User.objects.create_user(
            username="spec-other", password="pass12345"
        )
        cls.admin = User.objects.create_user(
            username="spec-admin", password="pass12345", is_staff=True
        )
        cls.inactive = User.objects.create_user(
            username="spec-inactive", password="pass12345", is_active=False
        )

    def _create_requisition(self):
        self.client.force_authenticate(self.requester)
        response = self.client.post(
            reverse("requisition-list"),
            {"title": "Compressor spares", "request_type": "GOODS"},
            format="json",
        )
        return Requisition.objects.get(pk=response.data["id"])

    def _delegate(self, requisition, delegated_to=None, **overrides):
        payload = {"delegated_to": (delegated_to or self.delegate).pk}
        payload.update(overrides)
        self.client.force_authenticate(self.requester)
        return self.client.post(
            reverse("requisition-delegate", args=[requisition.pk]),
            payload,
            format="json",
        )

    # ------------------------------------------------------------- AC 1
    def test_delegation_records_assignment_with_pending_status(self):
        requisition = self._create_requisition()
        response = self._delegate(requisition, note="Please confirm the model.")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        delegation = SpecificationDelegation.objects.get(requisition=requisition)
        self.assertEqual(delegation.delegated_by, self.requester)
        self.assertEqual(delegation.delegated_to, self.delegate)
        self.assertEqual(delegation.status, SpecificationDelegation.Status.PENDING)
        self.assertEqual(delegation.note, "Please confirm the model.")

    # ------------------------------------------------------- validations
    def test_cannot_delegate_to_self(self):
        requisition = self._create_requisition()
        response = self._delegate(requisition, delegated_to=self.requester)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("delegated_to", response.data)

    def test_cannot_delegate_to_inactive_user(self):
        requisition = self._create_requisition()
        response = self._delegate(requisition, delegated_to=self.inactive)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("delegated_to", response.data)

    def test_model_rejects_self_delegation(self):
        requisition = Requisition.objects.create(
            requester=self.requester,
            title="Model check",
            request_type=Requisition.RequestType.GOODS,
        )
        delegation = SpecificationDelegation(
            requisition=requisition,
            delegated_by=self.requester,
            delegated_to=self.requester,
        )
        with self.assertRaisesMessage(
            Exception, "A user cannot delegate to themselves."
        ):
            delegation.full_clean()

    def test_cannot_delegate_twice_while_pending(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        response = self._delegate(requisition, delegated_to=self.other)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("detail", response.data)

    def test_cannot_delegate_submitted_requisition(self):
        requisition = self._create_requisition()
        requisition.status = Requisition.Status.SUBMITTED
        requisition.save(update_fields=["status"])
        response = self._delegate(requisition)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # ------------------------------------------------------- AC 2 list
    def test_delegate_lists_only_requests_delegated_to_them(self):
        mine = self._create_requisition()
        self._delegate(mine)

        other_requisition = Requisition.objects.create(
            requester=self.other,
            title="Not mine",
            request_type=Requisition.RequestType.GOODS,
        )
        SpecificationDelegation.objects.create(
            requisition=other_requisition,
            delegated_by=self.other,
            delegated_to=self.other,
        )

        self.client.force_authenticate(self.delegate)
        response = self.client.get(reverse("specification-delegation-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["requisition"], mine.pk)

    # -------------------------------------------- AC 3 save & return
    def test_delegate_saves_specifications_and_returns_request(self):
        requisition = self._create_requisition()
        self._delegate(requisition)

        self.client.force_authenticate(self.delegate)
        response = self.client.post(
            reverse("requisition-specifications", args=[requisition.pk]),
            {"technical_specifications": "Model XR-500, 15 kW, IP55."},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(
            requisition.technical_specifications, "Model XR-500, 15 kW, IP55."
        )
        delegation = SpecificationDelegation.objects.get(requisition=requisition)
        self.assertEqual(delegation.status, SpecificationDelegation.Status.RETURNED)

    def test_blank_specifications_are_rejected(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        self.client.force_authenticate(self.delegate)
        response = self.client.post(
            reverse("requisition-specifications", args=[requisition.pk]),
            {"technical_specifications": "   "},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_delegate_cannot_save_specifications(self):
        requisition = self._create_requisition()
        self._delegate(requisition)

        for user in (self.other, self.requester):
            self.client.force_authenticate(user)
            response = self.client.post(
                reverse("requisition-specifications", args=[requisition.pk]),
                {"technical_specifications": "Should not be allowed."},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        requisition.refresh_from_db()
        self.assertEqual(requisition.technical_specifications, "")

    # ------------------------------------------------------- AC 4/6 gate
    def test_submit_is_blocked_while_specifications_are_pending(self):
        requisition = self._create_requisition()
        self._delegate(requisition)

        self.client.force_authenticate(self.requester)
        response = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DRAFT)

    def test_submit_is_allowed_after_specifications_are_returned(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        self.client.force_authenticate(self.delegate)
        self.client.post(
            reverse("requisition-specifications", args=[requisition.pk]),
            {"technical_specifications": "Model XR-500."},
            format="json",
        )

        self.client.force_authenticate(self.requester)
        response = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)

    # ------------------------------------------------------- permissions
    def test_requester_keeps_control_and_can_still_edit_draft(self):
        requisition = self._create_requisition()
        self._delegate(requisition)

        self.client.force_authenticate(self.requester)
        response = self.client.patch(
            reverse("requisition-detail", args=[requisition.pk]),
            {"title": "Compressor spares (updated)"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_specifications_field_cannot_be_edited_via_requisition_patch(self):
        requisition = self._create_requisition()
        self.client.force_authenticate(self.requester)
        self.client.patch(
            reverse("requisition-detail", args=[requisition.pk]),
            {"technical_specifications": "Injected by the requester."},
            format="json",
        )
        requisition.refresh_from_db()
        self.assertEqual(requisition.technical_specifications, "")

    def test_delegate_cannot_reach_the_draft_requisition_detail(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        self.client.force_authenticate(self.delegate)
        response = self.client.get(
            reverse("requisition-detail", args=[requisition.pk])
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_non_requester_cannot_delegate(self):
        requisition = self._create_requisition()
        self.client.force_authenticate(self.other)
        response = self.client.post(
            reverse("requisition-delegate", args=[requisition.pk]),
            {"delegated_to": self.other.pk},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_anonymous_cannot_delegate(self):
        requisition = self._create_requisition()
        self.client.force_authenticate(None)
        response = self.client.post(
            reverse("requisition-delegate", args=[requisition.pk]),
            {"delegated_to": self.delegate.pk},
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    # ---------------------------------------------------- notifications
    def test_delegate_is_notified_of_the_assignment(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.delegate,
                event=NotificationEvent.SPECIFICATION_ASSIGNED,
            ).exists()
        )

    def test_requester_is_notified_when_specifications_are_returned(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        self.client.force_authenticate(self.delegate)
        self.client.post(
            reverse("requisition-specifications", args=[requisition.pk]),
            {"technical_specifications": "Model XR-500."},
            format="json",
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.requester,
                event=NotificationEvent.SPECIFICATION_RETURNED,
            ).exists()
        )

    # ------------------------------------------------------------ audit
    def test_delegation_specification_change_and_return_are_audited(self):
        requisition = self._create_requisition()
        self._delegate(requisition)
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                action=AuditLog.Action.CREATE,
                object_type="requisitions.SpecificationDelegation",
            ).exists()
        )

        self.client.force_authenticate(self.delegate)
        self.client.post(
            reverse("requisition-specifications", args=[requisition.pk]),
            {"technical_specifications": "Model XR-500."},
            format="json",
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                object_id=str(requisition.pk),
                changes__technical_specifications__isnull=False,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="requisitions",
                action=AuditLog.Action.RETURN,
                object_type="requisitions.SpecificationDelegation",
            ).exists()
        )
