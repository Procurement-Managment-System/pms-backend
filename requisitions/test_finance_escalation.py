from django.contrib.auth.models import Group
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from notifications.models import Notification, NotificationEvent

from .models import FinanceEscalation, Requisition, RequisitionReview
from .tests import BudgetHolderApprovalSetup, make_user


class FinanceEscalationTests(BudgetHolderApprovalSetup, APITestCase):
    reason = "Please review the proposed allocation."

    def setUp(self):
        super().setUp()
        self.route.stages.update(is_parallel=True)
        self.cfo = self.user_with_role("manual-cfo", "CFO")
        self.chief = self.user_with_role("manual-chief", "Chief Financial Officer")
        self.inactive = self.user_with_role("manual-inactive", "CFO")
        self.inactive.is_active = False
        self.inactive.save(update_fields=["is_active"])

    def user_with_role(self, username, role):
        user = make_user(username)
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user

    def escalate(self, requisition, user, data=None):
        self.client.force_authenticate(user)
        return self.client.post(
            reverse("finance-requisition-escalate", args=[requisition.pk]),
            {"reason": self.reason} if data is None else data,
            format="json",
        )

    def test_finance_escalation_notifies_only_active_cfos_and_keeps_the_route(self):
        requisition = self.pending()
        before = (requisition.status, requisition.current_level_id, requisition.workflow_route_id)
        self.client.force_authenticate(self.finance_user)
        detail_url = reverse("finance-review-detail", args=[requisition.pk])
        before_review = self.client.get(detail_url)
        self.assertEqual(before_review.status_code, 200, before_review.data)
        self.assertTrue(before_review.data["can_escalate"])
        self.assertIsNone(before_review.data["escalation"])

        response = self.escalate(requisition, self.finance_user)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["reason"], self.reason)
        self.assertEqual(response.data["escalated_by_name"], self.finance_user.get_username())
        self.assertTrue(response.data["still_pending"])
        self.assertIn("escalated_at", response.data)

        requisition.refresh_from_db()
        self.assertEqual((requisition.status, requisition.current_level_id, requisition.workflow_route_id), before)
        self.assertFalse(requisition.reviews.exists())
        notices = Notification.objects.filter(event=NotificationEvent.FINANCE_ESCALATION)
        self.assertCountEqual(notices.values_list("recipient_id", flat=True), [self.cfo.pk, self.chief.pk])
        for notice in notices:
            self.assertEqual(notice.related_type, "requisitions.Requisition")
            self.assertEqual(notice.related_id, str(requisition.pk))
            for text in (self.reason, self.finance_user.get_username(), requisition.department.name, f"REQ-{requisition.pk:04d}", "UGX"):
                self.assertIn(text, notice.message)

        detail = self.client.get(detail_url)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["escalation"], response.data)
        self.assertFalse(detail.data["can_escalate"])
        for flag in ("can_approve", "can_return", "can_reject"):
            self.assertEqual(detail.data[flag], before_review.data[flag])
        queue = self.client.get(reverse("finance-review-list"), {"page_size": 10})
        self.assertEqual(queue.status_code, 200, queue.data)
        item = next(item for item in queue.data["results"] if item["id"] == requisition.pk)
        self.assertFalse(item["can_escalate"])
        self.assertEqual(item["escalation"], response.data)

        audit = AuditLog.objects.get(changes__has_key="finance_escalation")
        self.assertEqual(audit.actor, self.finance_user)
        self.client.force_authenticate(self.cfo)
        audit_list = self.client.get(reverse("finance-audit-log-list"))
        self.assertEqual(audit_list.status_code, 200, audit_list.data)
        self.assertIn(audit.pk, [item["id"] for item in audit_list.data["results"]])
        notification_list = self.client.get(reverse("finance-notification-list"), {"event": "finance_escalation"})
        self.assertEqual(notification_list.status_code, 200, notification_list.data)
        self.assertEqual(
            [item["id"] for item in notification_list.data["results"]],
            [notices.get(recipient=self.cfo).pk],
        )

    def test_finance_escalation_denies_anonymous_and_wrong_roles(self):
        requisition = self.pending()
        for user in (
            None, self.cfo, self.user, self.holder,
            self.user_with_role("manual-supplier", "Supplier"),
            self.user_with_role("manual-stores", "Store Manager"),
            self.user_with_role("manual-procurement", "Procurement"),
        ):
            with self.subTest(user=user):
                result = self.escalate(requisition, user)
                self.assertEqual(result.status_code, 403, result.data)
                if user == self.cfo:
                    self.assertIn("CFO users cannot", result.data["detail"])
        self.assertFalse(FinanceEscalation.objects.exists())

    def test_finance_escalation_validates_reason_and_workflow(self):
        requisition = self.pending()
        for data in ({}, {"reason": "  short  "}, {"reason": "x" * 501}):
            with self.subTest(data=data):
                response = self.escalate(requisition, self.finance_user, data)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("reason", response.data)
        draft = self.make_requisition()
        self.assertEqual(self.escalate(draft, self.finance_user).status_code, 400)
        level = requisition.current_level
        requisition.current_level = self.budget_level
        requisition.workflow_route = None
        requisition.save(update_fields=["current_level", "workflow_route"])
        self.assertEqual(self.escalate(requisition, self.finance_user).status_code, 403)
        requisition.current_level = level
        requisition.save(update_fields=["current_level"])
        RequisitionReview.objects.create(
            requisition=requisition, level=level, reviewer=self.finance_user,
            decision=RequisitionReview.Decision.APPROVED,
        )
        self.assertEqual(self.escalate(requisition, self.finance_user).status_code, 403)
        self.assertFalse(FinanceEscalation.objects.exists())
        self.assertFalse(Notification.objects.filter(event=NotificationEvent.FINANCE_ESCALATION).exists())

    def test_finance_escalation_conflicts_until_a_new_submission(self):
        requisition = self.pending()
        first = self.escalate(requisition, self.finance_user)
        self.assertEqual(first.status_code, 201, first.data)
        duplicate = self.escalate(requisition, self.finance_user)
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        self.assertEqual(FinanceEscalation.objects.count(), 1)
        self.assertEqual(Notification.objects.filter(event=NotificationEvent.FINANCE_ESCALATION).count(), 2)
        self.assertEqual(AuditLog.objects.filter(changes__has_key="finance_escalation").count(), 1)

        returned = self.client.post(
            reverse("finance-requisition-return", args=[requisition.pk]),
            {"reason": "Revise the budget lines."}, format="json",
        )
        self.assertEqual(returned.status_code, 200, returned.data)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.RETURNED_FOR_REVISION)
        self.client.force_authenticate(requisition.requester)
        submitted = self.client.post(reverse("requisition-submit", args=[requisition.pk]), format="json")
        self.assertEqual(submitted.status_code, 200, submitted.data)
        requisition.refresh_from_db()
        self.assertNotEqual(
            requisition.submitted_at,
            FinanceEscalation.objects.get(pk=first.data["id"]).submission_at,
        )
        second = self.escalate(requisition, self.finance_user)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertNotEqual(first.data["id"], second.data["id"])
        self.assertEqual(FinanceEscalation.objects.count(), 2)
