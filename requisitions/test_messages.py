from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from approvals.models import ApprovalLevel
from audit.models import AuditLog
from departments.models import Department
from notifications.models import Notification
from .models import Requisition, RequisitionMessage, RequisitionReview


class RequestMessageTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.requester = users.create_user(username="message-requester")
        self.reviewer = users.create_user(username="message-reviewer")
        self.outsider = users.create_user(username="message-outsider")
        self.department = Department.objects.create(name="Messages", code="MSG")
        self.req = Requisition.objects.create(title="Cleaning materials", requester=self.requester, department=self.department, request_type="goods", status="REJECTED")
        self.level = ApprovalLevel.objects.create(name="Department review", role="Department Head", order=1)
        RequisitionReview.objects.create(requisition=self.req, reviewer=self.reviewer, level=self.level, decision="rejected", comment="Explain the need.")
        self.url = f"/api/requisitions/{self.req.pk}/messages/"
        self.client.force_authenticate(self.requester)

    def test_requester_message_persists_notifies_reviewer_and_does_not_reopen_rejected_request(self):
        response = self.client.post(self.url, {"body": "Please clarify the reason.", "author": self.outsider.pk, "author_name": "Forged name"})
        self.assertEqual(response.status_code, 201, response.data)
        message = RequisitionMessage.objects.get()
        self.assertEqual(message.author, self.requester)
        self.assertEqual(message.author_name, self.requester.username)
        self.assertEqual(self.client.get(self.url).data[0]["body"], "Please clarify the reason.")
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, "REJECTED")
        self.assertTrue(Notification.objects.filter(recipient=self.reviewer, message=message.body).exists())
        self.assertTrue(AuditLog.objects.filter(actor=self.requester, details="Request message added.").exists())

    def test_reviewer_can_read_and_reply_to_requester(self):
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(self.url, {"body": "Please make a new request with the purpose."})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertTrue(Notification.objects.filter(recipient=self.requester, message=response.data["body"]).exists())

    def test_unrelated_user_cannot_read_or_write_request_messages(self):
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"body": "Unrelated message"}).status_code, 403)
        self.assertFalse(RequisitionMessage.objects.exists())

    def test_blank_and_oversized_messages_are_rejected(self):
        for body in ["   ", "x" * 2001]:
            self.assertEqual(self.client.post(self.url, {"body": body}).status_code, 400)
        self.assertFalse(RequisitionMessage.objects.exists())

    def test_anonymous_access_is_rejected(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.url).status_code, [401, 403])

    def test_tracking_does_not_invent_order_or_delivery_completion(self):
        response = self.client.get(f"/api/requisitions/{self.req.pk}/tracking/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["fulfilment"], {"sourcing_started": False, "order_issued_at": None, "delivered_at": None, "verified_at": None})

    def test_tracking_uses_recorded_delivery_and_acceptance_dates(self):
        from deliveries.models import Delivery
        from django.utils import timezone
        now = timezone.now()
        delivery = Delivery.objects.create(requisition=self.req, recorded_by=self.reviewer, delivered_at=now)
        response = self.client.get(f"/api/requisitions/{self.req.pk}/tracking/")
        self.assertEqual(response.data["fulfilment"]["delivered_at"], now)
        self.assertIsNone(response.data["fulfilment"]["verified_at"])
        delivery.verification = "confirmed"
        delivery.verified_at = now
        delivery.verified_by = self.requester
        delivery.save()
        response = self.client.get(f"/api/requisitions/{self.req.pk}/tracking/")
        self.assertEqual(response.data["fulfilment"]["verified_at"], now)
