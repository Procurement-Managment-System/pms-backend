"""Tests for delivery notifications (Sprint 02): record, notify, verify."""
from decimal import Decimal

from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from catalogue.models import CatalogueItem
from departments.models import Department, ReviewerAssignment
from notifications.models import Notification, NotificationEvent
from requisitions.models import Requisition, RequisitionItem

from .models import Delivery

User = get_user_model()


def make_user(name):
    """Create a user using whatever field your User model logs in with."""
    field = User.USERNAME_FIELD
    value = f"{name}@example.com" if field == "email" else name
    return User.objects.create_user(**{field: value}, password="pass12345")


class DeliveryTestBase(APITestCase):
    def setUp(self):
        self.requester = make_user("rita")
        self.other = make_user("stranger")
        self.officer = make_user("procurement")
        self.officer.is_staff = True
        self.officer.save()
        self.head = make_user("depthead")

        self.department = Department.objects.create(
            name="Stores", code="STR", head=self.head
        )
        self.item = CatalogueItem.objects.create(
            name="Office chair", type=CatalogueItem.ItemType.GOODS
        )

        ApprovalLevel.objects.all().delete()
        ApprovalLevel.objects.create(name="Reviewer", order=1, role="Approver")

    def make_requisition(self, requisition_status=Requisition.Status.DRAFT, requester=None):
        requisition = Requisition.objects.create(
            requester=requester or self.requester,
            department=self.department,
            title="Test delivery",
            request_type=Requisition.RequestType.GOODS,
            status=requisition_status,
        )
        # Submitting a purchase request needs an estimated cost on every item
        # (DH-002).
        RequisitionItem.objects.create(
            requisition=requisition,
            catalogue_item=self.item,
            quantity=2,
            estimated_unit_cost=Decimal("10.00"),
        )
        return requisition

    def deliver(self, requisition, **payload):
        """Record a delivery through the API as the procurement officer."""
        self.client.force_authenticate(self.officer)
        response = self.client.post(
            reverse("requisition-delivery-record", args=[requisition.pk]),
            payload,
            format="json",
        )
        self.assertEqual(
            response.status_code, status.HTTP_201_CREATED, response.data
        )
        return response

    def delivered_requisition(self, requester=None):
        requisition = self.make_requisition(
            Requisition.Status.RECEIVED, requester=requester
        )
        self.deliver(requisition)
        return requisition


class RecordDeliveryTests(DeliveryTestBase):
    """AC 1 and AC 4: recording a delivery notifies and updates the status."""

    def test_recording_a_delivery_notifies_the_requester(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)

        notification = Notification.objects.get(
            recipient=self.requester, event=NotificationEvent.DELIVERED
        )
        self.assertEqual(notification.related_type, "requisitions.Requisition")
        self.assertEqual(notification.related_id, str(requisition.pk))
        self.assertIn("delivered", notification.message.lower())

    def test_recording_a_delivery_marks_the_requisition_delivered(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition, notes="3 boxes")

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DELIVERED)
        delivery = Delivery.objects.get(requisition=requisition)
        self.assertEqual(delivery.recorded_by, self.officer)
        self.assertEqual(delivery.verification, Delivery.Verification.PENDING)
        self.assertEqual(delivery.notes, "3 boxes")

    def test_delivery_record_is_audited(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)
        self.assertTrue(
            AuditLog.objects.filter(
                module="deliveries",
                object_type="deliveries.Delivery",
                details__icontains="Delivery recorded",
            ).exists()
        )

    @requires_auth
    def test_only_administrators_can_record_a_delivery(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.client.force_authenticate(self.requester)
        response = self.client.post(
            reverse("requisition-delivery-record", args=[requisition.pk]),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Delivery.objects.exists())
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.RECEIVED)

    def test_delivery_requires_a_received_requisition(self):
        requisition = self.make_requisition(Requisition.Status.SUBMITTED)
        self.client.force_authenticate(self.officer)
        response = self.client.post(
            reverse("requisition-delivery-record", args=[requisition.pk]),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Delivery.objects.exists())

    def test_a_delivery_can_only_be_recorded_once(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)

        self.client.force_authenticate(self.officer)
        response = self.client.post(
            reverse("requisition-delivery-record", args=[requisition.pk]),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Delivery.objects.count(), 1)


class DeliveryListTests(DeliveryTestBase):
    """AC 1: the logged-in user lists their delivery notifications."""

    def test_list_returns_only_my_deliveries(self):
        mine = self.make_requisition(Requisition.Status.RECEIVED)
        theirs = self.make_requisition(
            Requisition.Status.RECEIVED, requester=self.other
        )
        self.deliver(mine)
        self.deliver(theirs)

        self.client.force_authenticate(self.requester)
        response = self.client.get(reverse("delivery-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["requisition"], mine.pk)

    def test_administrators_see_every_delivery(self):
        mine = self.make_requisition(Requisition.Status.RECEIVED)
        theirs = self.make_requisition(
            Requisition.Status.RECEIVED, requester=self.other
        )
        self.deliver(mine)
        self.deliver(theirs)

        self.client.force_authenticate(self.officer)
        response = self.client.get(reverse("delivery-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)

    @requires_auth
    def test_list_requires_login(self):
        response = self.client.get(reverse("delivery-list"))
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    def test_notifications_can_be_filtered_to_the_delivered_event(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)

        self.client.force_authenticate(self.requester)
        response = self.client.get(
            reverse("notification-list"), {"event": "delivered"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        titles = [row["title"] for row in response.data["results"]]
        self.assertEqual(titles, ["Delivery recorded"])


class DeliveryDetailTests(DeliveryTestBase):
    """AC 2: the notification leads to the requisition's delivery details."""

    def test_requester_can_read_the_delivery_of_their_requisition(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)

        self.client.force_authenticate(self.requester)
        response = self.client.get(
            reverse("requisition-delivery-detail", args=[requisition.pk])
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["requisition"], requisition.pk)
        self.assertEqual(response.data["requisition_status"], "DELIVERED")
        self.assertEqual(response.data["requisition_status_display"], "Delivered")

    def test_delivery_is_hidden_from_other_users(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)

        self.client.force_authenticate(self.other)
        response = self.client.get(
            reverse("requisition-delivery-detail", args=[requisition.pk])
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @requires_auth
    def test_delivery_detail_requires_login(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.deliver(requisition)

        self.client.force_authenticate(None)
        response = self.client.get(
            reverse("requisition-delivery-detail", args=[requisition.pk])
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
        )

    def test_missing_delivery_returns_not_found(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        self.client.force_authenticate(self.requester)
        response = self.client.get(
            reverse("requisition-delivery-detail", args=[requisition.pk])
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class VerifyDeliveryTests(DeliveryTestBase):
    """AC 3 and AC 4: confirm the delivery or report a problem."""

    def confirm(self, requisition, as_user=None):
        self.client.force_authenticate(as_user or self.requester)
        return self.client.post(
            reverse("requisition-delivery-confirm", args=[requisition.pk]),
            format="json",
        )

    def report(self, requisition, as_user=None, **payload):
        self.client.force_authenticate(as_user or self.requester)
        return self.client.post(
            reverse("requisition-delivery-report", args=[requisition.pk]),
            payload,
            format="json",
        )

    def test_confirming_a_delivery_verifies_it(self):
        requisition = self.delivered_requisition()
        response = self.confirm(requisition)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.VERIFIED)
        delivery = Delivery.objects.get(requisition=requisition)
        self.assertEqual(delivery.verification, Delivery.Verification.CONFIRMED)
        self.assertEqual(delivery.verified_by, self.requester)
        self.assertIsNotNone(delivery.verified_at)
        self.assertTrue(
            AuditLog.objects.filter(
                module="deliveries",
                object_type="deliveries.Delivery",
                details__icontains="confirmed",
            ).exists()
        )

    def test_reporting_a_problem_disputes_the_delivery(self):
        requisition = self.delivered_requisition()
        response = self.report(
            requisition, problem="Two of the five chairs were damaged."
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DISPUTED)
        delivery = Delivery.objects.get(requisition=requisition)
        self.assertEqual(delivery.verification, Delivery.Verification.DISPUTED)
        self.assertIn("damaged", delivery.problem_report)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.officer,
                title="Delivery problem reported",
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                module="deliveries",
                object_type="deliveries.Delivery",
                details__icontains="Problem reported",
            ).exists()
        )

    def test_reporting_a_problem_requires_the_problem_text(self):
        requisition = self.delivered_requisition()
        response = self.report(requisition)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("problem", response.data)

    def test_only_the_requester_can_verify_a_delivery(self):
        requisition = self.delivered_requisition()
        response = self.confirm(requisition, as_user=self.other)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.DELIVERED)

    def test_only_a_delivered_requisition_can_be_verified(self):
        requisition = self.make_requisition(Requisition.Status.RECEIVED)
        response = self.confirm(requisition)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_delivery_can_only_be_verified_once(self):
        requisition = self.delivered_requisition()
        self.confirm(requisition)

        response = self.report(requisition, problem="Actually, one is missing.")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.VERIFIED)


class FullWorkflowTests(DeliveryTestBase):
    """End to end: submit, approve, receive, deliver, verify."""

    def setUp(self):
        super().setUp()
        reviewer_group, _ = Group.objects.get_or_create(name="Reviewer")
        self.head.groups.add(reviewer_group)
        ReviewerAssignment.objects.create(
            user=self.head, title="Stores reviewer", department=self.department
        )

    def test_submission_to_verification_flow(self):
        requisition = self.make_requisition()

        self.client.force_authenticate(self.requester)
        submit = self.client.post(
            reverse("requisition-submit", args=[requisition.pk]), format="json"
        )
        self.assertEqual(submit.status_code, status.HTTP_200_OK, submit.data)

        self.client.force_authenticate(self.head)
        approve = self.client.post(
            reverse("requisition-approve", args=[requisition.pk]), format="json"
        )
        self.assertEqual(approve.status_code, status.HTTP_200_OK, approve.data)

        self.client.force_authenticate(self.officer)
        receive = self.client.post(
            reverse("requisition-receive", args=[requisition.pk]), format="json"
        )
        self.assertEqual(receive.status_code, status.HTTP_200_OK, receive.data)

        record = self.client.post(
            reverse("requisition-delivery-record", args=[requisition.pk]),
            {"notes": "Delivered in full."},
            format="json",
        )
        self.assertEqual(record.status_code, status.HTTP_201_CREATED, record.data)

        self.assertTrue(
            Notification.objects.filter(
                recipient=self.requester, event=NotificationEvent.DELIVERED
            ).exists()
        )

        self.client.force_authenticate(self.requester)
        detail = self.client.get(
            reverse("requisition-detail", args=[requisition.pk])
        )
        self.assertEqual(detail.data["status"], Requisition.Status.DELIVERED)
        self.assertEqual(detail.data["status_display"], "Delivered")

        confirm = self.client.post(
            reverse("requisition-delivery-confirm", args=[requisition.pk]),
            format="json",
        )
        self.assertEqual(confirm.status_code, status.HTTP_200_OK, confirm.data)

        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.VERIFIED)
