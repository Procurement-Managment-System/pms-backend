"""Tests for notification privacy and read actions."""
from datetime import timedelta
from importlib import import_module
from io import StringIO
from unittest.mock import patch
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase
from django.core.management.base import CommandError

from audit.models import AuditLog
from approvals.models import ApprovalLevel
from configuration.models import EscalationRule, WorkflowRoute, WorkflowRouteStage
from requisitions.models import Requisition
from requisitions.services import alert_approvers, notify_emergency_approvers
from requisitions.tests import BudgetHolderApprovalSetup

from .models import Notification, NotificationChannel, NotificationEvent
from .services import approval_deadline, deliver_notification, notify_user, process_finance_notifications

User = get_user_model()


class NotificationAPITests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="notice-user", password="pass12345")
        self.other = User.objects.create_user(username="other-user", password="pass12345")

    def test_user_only_sees_own_notifications(self):
        Notification.objects.create(recipient=self.other, title="Private", message="secret")
        Notification.objects.create(recipient=self.user, title="Mine", message="hello")
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/notifications/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["title"] for row in response.data["results"]], ["Mine"])

    def test_user_can_mark_own_notification_read(self):
        item = Notification.objects.create(recipient=self.user, title="Hello", message="World")
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/notifications/{item.id}/read/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertTrue(item.is_read)
        self.assertIsNotNone(item.read_at)

    def test_user_cannot_mark_another_users_notification_read(self):
        item = Notification.objects.create(recipient=self.other, title="Private", message="secret")
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/notifications/{item.id}/read/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_anonymous_never_falls_back_to_the_first_user(self):
        notification = Notification.objects.create(recipient=self.user, title="Private", message="Hidden")
        for suffix, method in (("", "get"), (f"{notification.pk}/", "get"),
                               (f"{notification.pk}/read/", "post"), ("read-all/", "post"),
                               (f"{notification.pk}/open/", "post")):
            response = getattr(self.client, method)(f"/api/notifications/{suffix}")
            self.assertIn(response.status_code, (401, 403))
        notification.refresh_from_db()
        self.assertFalse(notification.is_read)

    def test_inactive_user_cannot_read_or_change_notifications(self):
        self.user.is_active = False
        self.user.save()
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get("/api/notifications/").status_code, 403)
        self.assertEqual(self.client.post("/api/notifications/read-all/").status_code, 403)


class NotificationDeliveryTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="delivery-user")

    def test_delivery_failure_can_retry_without_creating_another_alert(self):
        self.user.is_active = False
        self.user.save()
        notification = notify_user(self.user, title="Review", message="Action needed", deduplication_key="stage-1")
        self.assertEqual(notification.delivery_status, "failed")
        self.assertEqual(notification.delivery_attempts, 1)
        self.assertIsNone(notification.delivered_at)
        self.user.is_active = True
        self.user.save()
        delivered = deliver_notification(notification.pk)
        self.assertEqual(delivered.delivery_status, "delivered")
        self.assertEqual(delivered.delivery_attempts, 2)
        self.assertIsNotNone(delivered.delivered_at)
        self.assertEqual(deliver_notification(notification.pk).delivery_attempts, 2)
        self.assertEqual(Notification.objects.count(), 1)

    def test_unconfigured_external_channel_is_not_reported_as_delivered(self):
        notification = notify_user(self.user, title="Email", message="Queued", channel=NotificationChannel.EMAIL)
        self.assertEqual(notification.delivery_status, "pending")
        attempted = deliver_notification(notification.pk)
        self.assertEqual(attempted.delivery_status, "failed")
        self.assertIsNone(attempted.delivered_at)

    def test_migration_preserves_existing_inbox_delivery_and_read_state(self):
        from django.apps import apps

        old = Notification.objects.create(recipient=self.user, title="Old", message="Inbox", is_read=True)
        email = Notification.objects.create(recipient=self.user, title="Email", message="Pending", channel="email")
        migration = import_module("notifications.migrations.0004_finance_workflow_notifications")
        migration.record_existing_in_app_delivery(apps, connection.schema_editor())
        old.refresh_from_db()
        email.refresh_from_db()
        self.assertEqual(old.delivered_at, old.created_at)
        self.assertEqual(old.delivery_status, "delivered")
        self.assertTrue(old.is_read)
        self.assertEqual(email.delivery_status, "pending")


class FinanceNotificationTests(BudgetHolderApprovalSetup, APITestCase):
    url = "/api/finance/notifications/"

    def setUp(self):
        super().setUp()
        self.route.stages.update(is_parallel=True)

    def alert(self, requisition, event=NotificationEvent.APPROVAL_REQUEST):
        return Notification.objects.get(
            recipient=self.finance_user, related_id=str(requisition.pk), event=event,
            submission_at=requisition.submitted_at, approval_level=self.finance_level,
        )

    def inbox(self, **params):
        self.client.force_authenticate(self.finance_user)
        return self.client.get(self.url, params)

    def test_workflow_alert_has_delivery_deadline_and_request_link(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        self.assertEqual(alert.delivery_status, "delivered")
        self.assertEqual(alert.delivery_attempts, 1)
        self.assertIsNotNone(alert.delivered_at)
        self.assertEqual(alert.due_at, requisition.submitted_at + timedelta(days=2))
        response = self.inbox()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["results"][0]["request_url"], f"http://testserver/api/finance/review/{requisition.pk}/")
        self.assertTrue(response.data["results"][0]["action_required"])

    def test_inbox_loads_each_route_once_however_many_alerts(self):
        from requisitions import services

        for _ in range(4):
            self.pending()
        self.client.force_authenticate(self.finance_user)
        with patch.object(services, "_load_approval_stages", wraps=services._load_approval_stages) as load:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["results"]), 4)
        self.assertTrue(all(item["action_required"] for item in response.data["results"]))
        # All four requests share one route, so it is validated once, not per alert.
        self.assertEqual(load.call_count, 1)

    def test_repeated_workflow_alerts_preserve_read_state_and_delivery(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        self.client.force_authenticate(self.finance_user)
        self.client.post(f"{self.url}{alert.pk}/read/")
        alert_approvers(self.finance_level, requisition)
        process_finance_notifications(now=requisition.submitted_at + timedelta(hours=1))
        self.assertEqual(Notification.objects.filter(recipient=self.finance_user).count(), 1)

        alert.refresh_from_db()
        self.assertTrue(alert.is_read)
        self.assertEqual(alert.delivery_attempts, 1)

    def test_overdue_generation_is_idempotent_and_uses_the_stage_sla(self):
        EscalationRule.objects.create(name="Global SLA", escalate_after_hours=1)
        EscalationRule.objects.create(
            name="Finance SLA", route=self.route, approval_level=self.finance_level, escalate_after_hours=6,
        )
        requisition = self.pending()
        self.assertEqual(self.alert(requisition).due_at, requisition.submitted_at + timedelta(hours=6))
        # The global SLA expires for Budget Holder before the Finance-specific SLA.
        self.assertEqual(process_finance_notifications(now=requisition.submitted_at + timedelta(hours=2))["created"], 1)
        self.assertEqual(Notification.objects.filter(
            recipient=self.holder, approval_level=self.budget_level,
            event=NotificationEvent.APPROVAL_OVERDUE,
        ).count(), 1)
        self.assertFalse(Notification.objects.filter(
            recipient=self.finance_user, event=NotificationEvent.APPROVAL_OVERDUE,
        ).exists())
        self.assertEqual(process_finance_notifications(now=requisition.submitted_at + timedelta(hours=7))["created"], 1)
        self.assertEqual(process_finance_notifications(now=requisition.submitted_at + timedelta(hours=8))["created"], 0)
        self.assertEqual(self.alert(requisition, NotificationEvent.APPROVAL_OVERDUE).delivery_status, "delivered")

    def test_parallel_budget_decision_does_not_reset_finance_deadline(self):
        requisition = self.pending()
        due_at = self.alert(requisition).due_at
        self.assertEqual(self.decide(requisition).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(approval_deadline(requisition, self.finance_level), due_at)
        process_finance_notifications(now=due_at + timedelta(minutes=1))
        self.assertIsNotNone(self.alert(requisition, NotificationEvent.APPROVAL_OVERDUE))

    def test_completed_finance_branch_resolves_alerts_and_stops_overdue_generation(self):
        requisition = self.pending()
        process_finance_notifications(now=self.alert(requisition).due_at + timedelta(minutes=1))
        self.assertEqual(self.decide(requisition, self.finance_user).status_code, 200)
        requisition.refresh_from_db()
        self.assertEqual(requisition.status, Requisition.Status.SUBMITTED)
        self.assertFalse(Notification.objects.filter(recipient=self.finance_user, resolved_at__isnull=True).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.holder, resolved_at__isnull=True).exists())
        self.assertEqual(process_finance_notifications(now=timezone.now() + timedelta(days=10))["created"], 0)
        self.assertFalse(self.inbox().data["results"][0]["action_required"])

    def test_return_and_resubmission_generate_a_new_round_without_reviving_old_alerts(self):
        requisition = self.pending()
        old = self.alert(requisition)
        self.assertEqual(self.decide(requisition, action="return", reason="Revise costs.").status_code, 200)
        old.refresh_from_db()
        self.assertIsNotNone(old.resolved_at)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(f"/api/requisitions/{requisition.pk}/submit/").status_code, 200)
        requisition.refresh_from_db()
        new = self.alert(requisition)
        self.assertNotEqual(new.deduplication_key, old.deduplication_key)
        self.assertIsNone(new.resolved_at)

    def test_existing_unkeyed_alert_is_adopted_instead_of_duplicated(self):
        requisition = self.pending()
        old = self.alert(requisition)
        Notification.objects.filter(pk=old.pk).update(
            deduplication_key=None, approval_level=None, submission_at=None, due_at=None, is_read=True,
        )
        result = process_finance_notifications()
        self.assertEqual(result["created"], 0)
        self.assertEqual(self.alert(requisition).pk, old.pk)
        self.assertTrue(self.alert(requisition).is_read)
        self.assertTrue(self.inbox().data["results"][0]["action_required"])

    def test_exception_rerouting_replaces_old_alerts_without_reusing_their_read_state(self):
        requisition = self.pending()
        old = self.alert(requisition)
        exception = WorkflowRoute.objects.create(name="Exception", code="EXC-NOTICE", is_exception_path=True)
        WorkflowRouteStage.objects.create(route=exception, name="Budget", order=1, approval_level=self.budget_level)
        WorkflowRouteStage.objects.create(route=exception, name="Finance", order=2, approval_level=self.finance_level)
        self.client.force_authenticate(self.finance_user)
        response = self.client.post(
            f"/api/requisitions/{requisition.pk}/authorize-exception/",
            {"workflow_route": exception.pk, "reason": "Use the controlled exception route."}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        old.refresh_from_db()
        self.assertIsNotNone(old.resolved_at)
        self.assertEqual(self.client.post(
            f"/api/requisitions/{requisition.pk}/authorize-exception/",
            {"workflow_route": exception.pk, "reason": "Updated explanation on the same route."}, format="json",
        ).status_code, 200)
        self.assertEqual(Notification.objects.filter(
            recipient=self.holder, approval_level=self.budget_level, resolved_at__isnull=True,
        ).count(), 1)
        self.assertEqual(self.decide(requisition).status_code, 200)
        alerts = Notification.objects.filter(recipient=self.finance_user, resolved_at__isnull=True)
        self.assertEqual(alerts.count(), 1)
        self.assertNotEqual(alerts.get().deduplication_key, old.deduplication_key)

    def test_failed_delivery_is_retried_with_backoff_and_attempt_limit(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        Notification.objects.filter(pk=alert.pk).update(
            delivery_status="failed", delivery_attempts=1, last_attempt_at=timezone.now(), delivered_at=None,
        )
        self.assertEqual(process_finance_notifications()["retried"], 0)
        Notification.objects.filter(pk=alert.pk).update(last_attempt_at=timezone.now() - timedelta(minutes=6))
        self.assertEqual(process_finance_notifications()["retried"], 1)
        alert.refresh_from_db()
        self.assertEqual(alert.delivery_attempts, 2)
        self.assertEqual(alert.delivery_status, "delivered")
        Notification.objects.filter(pk=alert.pk).update(
            delivery_status="failed", delivery_attempts=3, last_attempt_at=timezone.now() - timedelta(minutes=6),
        )
        self.assertEqual(process_finance_notifications()["retried"], 0)

    def test_read_and_open_actions_are_audited_and_read_is_idempotent(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        self.client.force_authenticate(self.finance_user)
        for _ in range(2):
            self.assertEqual(self.client.post(f"{self.url}{alert.pk}/read/").status_code, 200)
        self.assertEqual(AuditLog.objects.filter(module="notifications", action="update").count(), 1)
        response = self.client.post(f"{self.url}{alert.pk}/open/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["is_read"])
        self.assertTrue(AuditLog.objects.filter(
            module="notifications", actor=self.finance_user, action="view", details__icontains="link opened",
        ).exists())

    def test_bulk_read_only_changes_the_current_users_finance_alerts(self):
        self.pending()
        general = Notification.objects.create(recipient=self.finance_user, title="General", message="Other")
        other = Notification.objects.create(recipient=self.other_user, title="Private", message="Other")
        self.client.force_authenticate(self.finance_user)
        self.assertEqual(self.client.post(f"{self.url}read-all/").data["updated"], 1)
        self.assertEqual(self.client.post(f"{self.url}read-all/").data["updated"], 0)
        general.refresh_from_db()
        other.refresh_from_db()
        self.assertFalse(general.is_read)
        self.assertFalse(other.is_read)

    @override_settings(PMS_OPEN_ACCESS=True)
    def test_finance_role_and_recipient_permissions_are_enforced(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        for user in (None, self.other_user, self.holder):
            self.client.force_authenticate(user)
            for suffix, method in (("", "get"), (f"{alert.pk}/", "get"),
                                   (f"{alert.pk}/read/", "post"), (f"{alert.pk}/open/", "post"), ("read-all/", "post")):
                self.assertIn(getattr(self.client, method)(self.url + suffix).status_code, (401, 403))
        other_finance = User.objects.create_user(username="another-finance")
        other_finance.groups.add(self.finance_user.groups.get())
        self.client.force_authenticate(other_finance)
        self.assertEqual(self.client.get(self.url).data["results"], [])
        self.assertEqual(self.client.post(f"{self.url}{alert.pk}/read/").status_code, 404)

    def test_inactive_and_removed_finance_roles_are_denied(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        self.finance_user.is_active = False
        self.finance_user.save()
        self.assertEqual(self.inbox().status_code, 403)
        self.finance_user.is_active = True
        self.finance_user.save()
        self.finance_user.groups.clear()
        self.assertEqual(self.inbox().status_code, 403)
        self.assertEqual(self.client.get("/api/notifications/").data["count"], 0)
        self.assertEqual(self.client.post(f"/api/notifications/{alert.pk}/read/").status_code, 404)

    def test_finance_role_aliases_share_the_existing_access_policy(self):
        self.pending()
        self.finance_user.groups.clear()
        self.finance_user.groups.add(Group.objects.create(name="CFO"))
        self.assertEqual(self.inbox().data["count"], 1)

    def test_filters_read_age_department_status_urgency_and_overdue(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        Notification.objects.filter(pk=alert.pk).update(
            due_at=timezone.now() - timedelta(hours=1), created_at=timezone.now() - timedelta(days=3),
        )
        response = self.inbox(
            department=self.department.pk, status="SUBMITTED", urgency="high", overdue="true",
            min_age_days=2, max_age_days=4, unread="true",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertTrue(response.data["results"][0]["is_overdue"])
        self.assertEqual(self.inbox(urgency="normal").data["count"], 0)
        self.assertEqual(self.inbox(status="APPROVED").data["count"], 0)
        self.assertEqual(self.inbox(department=99999).data["count"], 0)
        self.assertEqual(self.inbox(overdue="false").data["count"], 0)

    def test_invalid_filters_are_rejected_and_an_empty_inbox_is_paginated(self):
        self.assertEqual(self.inbox().data["results"], [])
        for params in ({"unread": "invalid"}, {"min_age_days": -1}, {"department": "invalid"},
                       {"min_age_days": 4, "max_age_days": 1}, {"status": "invalid"}):
            self.assertEqual(self.inbox(**params).status_code, 400, params)

    def test_read_rolls_back_if_its_audit_cannot_be_saved(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        self.client.force_authenticate(self.finance_user)
        with patch("audit.services.record_audit", side_effect=RuntimeError("Audit unavailable")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.client.post(f"{self.url}{alert.pk}/read/")
        alert.refresh_from_db()
        self.assertFalse(alert.is_read)

    def test_command_reconciles_once_and_reports_invalid_workflows(self):
        requisition = self.pending()
        self.finance_level.is_active = False
        self.finance_level.save()
        output = StringIO()
        with self.assertLogs("notifications.services", level="WARNING"):
            call_command("process_finance_notifications", stdout=output)
        self.assertIn("1 invalid workflows skipped", output.getvalue())
        self.assertEqual(Notification.objects.filter(recipient=self.finance_user).count(), 1)

    def test_reading_an_alert_does_not_complete_the_workflow_or_suppress_overdue_alerts(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        self.client.force_authenticate(self.finance_user)
        self.client.post(f"{self.url}{alert.pk}/read/")
        process_finance_notifications(now=alert.due_at + timedelta(minutes=1))
        overdue = self.alert(requisition, NotificationEvent.APPROVAL_OVERDUE)
        self.assertFalse(overdue.is_read)
        self.assertIsNone(overdue.resolved_at)

    def test_losing_finance_access_prevents_pending_delivery_retries(self):
        requisition = self.pending()
        alert = self.alert(requisition)
        Notification.objects.filter(pk=alert.pk).update(
            delivery_status="failed", delivery_attempts=1, delivered_at=None,
            last_attempt_at=timezone.now() - timedelta(minutes=6),
        )
        group = self.finance_user.groups.get()
        self.finance_user.groups.clear()
        self.assertEqual(process_finance_notifications()["retried"], 0)
        self.finance_user.groups.add(group)
        self.assertEqual(process_finance_notifications()["retried"], 1)

    def test_sequential_finance_sla_starts_when_finance_is_reached(self):
        self.route.stages.update(is_parallel=False)
        # Cover the backdated submission even during the first days of January.
        self.year.start_date -= timedelta(days=3)
        self.year.save(update_fields=["start_date"])
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(days=3)):
            requisition = self.pending()
        self.assertFalse(Notification.objects.filter(recipient=self.finance_user).exists())
        self.assertEqual(self.decide(requisition).status_code, 200)
        requisition.refresh_from_db()
        review = requisition.reviews.get(level=self.budget_level)
        self.assertEqual(self.alert(requisition).due_at, review.created_at + timedelta(days=2))
        self.assertEqual(process_finance_notifications()["created"], 0)

    def test_emergency_broadcast_does_not_duplicate_the_current_finance_alert(self):
        emergency = WorkflowRoute.objects.create(name="Emergency", code="NOTICE-URGENT", is_emergency_path=True)
        level = ApprovalLevel.objects.create(name="Procurement", role="Procurement", order=20)
        WorkflowRouteStage.objects.create(route=emergency, name="Finance", order=1, approval_level=self.finance_level)
        WorkflowRouteStage.objects.create(route=emergency, name="Procurement", order=2, approval_level=level)
        procurement = User.objects.create_user(username="urgent-procurement")
        procurement.groups.add(Group.objects.create(name="Procurement"))
        requisition = self.make_requisition()
        requisition.is_emergency = True
        requisition.emergency_justification = "Critical equipment replacement."
        requisition.save()
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/requisitions/{requisition.pk}/submit/")
        self.assertEqual(response.status_code, 200, response.data)
        requisition.refresh_from_db()
        notify_emergency_approvers(requisition, emergency)
        for user in (self.finance_user, procurement):
            self.assertEqual(Notification.objects.filter(recipient=user, event=NotificationEvent.APPROVAL_REQUEST).count(), 1)

    def test_unrelated_objects_with_the_same_id_do_not_get_a_request_link(self):
        requisition = self.pending()
        other = Notification.objects.create(
            recipient=self.finance_user, title="Supplier event", message="Unrelated object",
            related_type="suppliers.Supplier", related_id=str(requisition.pk),
        )
        self.client.force_authenticate(self.finance_user)
        rows = {row["id"]: row for row in self.client.get("/api/notifications/").data["results"]}
        self.assertIsNone(rows[other.pk]["request_url"])
        self.assertFalse(rows[other.pk]["action_required"])

class NotificationWorkerTests(SimpleTestCase):
    def test_watch_mode_recovers_after_a_failed_cycle(self):
        command_module = "notifications.management.commands.process_finance_notifications"
        result = {"created": 0, "retried": 0, "skipped": 0}
        with patch(f"{command_module}.Event") as event, patch(
            f"{command_module}.process_finance_notifications", side_effect=[RuntimeError("Database unavailable"), result],
        ) as process:
            event.return_value.is_set.return_value = False
            event.return_value.wait.side_effect = [False, True]
            with self.assertLogs(command_module, level="ERROR"):
                call_command("process_finance_notifications", watch=True, interval=5, stdout=StringIO())
            self.assertEqual(process.call_count, 2)

    def test_worker_rejects_invalid_operational_limits(self):
        for options in ({"max_attempts": 0}, {"interval": 0}):
            with self.assertRaises(CommandError):
                call_command("process_finance_notifications", **options)


@unittest.skipUnless(connection.vendor == "postgresql", "Verifies PostgreSQL notification locks and unique keys.")
class ConcurrentFinanceNotificationTests(BudgetHolderApprovalSetup, APITransactionTestCase):
    def setUp(self):
        super().setUp()
        self.route.stages.update(is_parallel=True)

    def together(self, action):
        barrier = Barrier(2)

        def run():
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                return action()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            return [future.result(timeout=60) for future in futures]

    def test_two_workers_emit_one_overdue_alert_per_pending_stage(self):
        requisition = self.pending()
        results = self.together(lambda: process_finance_notifications(now=requisition.submitted_at + timedelta(days=3)))
        self.assertEqual(sorted(result["created"] for result in results), [0, 2])
        alerts = Notification.objects.filter(event=NotificationEvent.APPROVAL_OVERDUE)
        self.assertEqual(alerts.count(), 2)
        self.assertCountEqual(alerts.values_list("recipient_id", "approval_level_id"), [
            (self.finance_user.pk, self.finance_level.pk),
            (self.holder.pk, self.budget_level.pk),
        ])
        self.assertEqual(process_finance_notifications(
            now=requisition.submitted_at + timedelta(days=4),
        )["created"], 0)

    def test_concurrent_producers_deliver_a_keyed_alert_once(self):
        ids = self.together(lambda: notify_user(
            self.finance_user, title="Finance action", message="Review required", deduplication_key="concurrent-delivery",
        ).pk)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(Notification.objects.get(pk=ids[0]).delivery_attempts, 1)

    def test_concurrent_reads_record_one_read_transition(self):
        notification = notify_user(self.finance_user, title="Read", message="Action", deduplication_key="concurrent-read")

        def read():
            client = APIClient()
            client.force_authenticate(User.objects.get(pk=self.finance_user.pk))
            return client.post(f"/api/notifications/{notification.pk}/read/").status_code

        self.assertEqual(self.together(read), [200, 200])
        self.assertEqual(AuditLog.objects.filter(
            module="notifications", action="update", object_id=str(notification.pk),
        ).count(), 1)


class BudgetAlertEventMigrationTests(APITestCase):
    def test_existing_budget_alerts_move_to_the_budget_exhaustion_event(self):
        from django.apps import apps
        migration = import_module("notifications.migrations.0015_budget_alert_event")
        user = User.objects.create_user(username="holder-migration")
        alert = Notification.objects.create(recipient=user, title="Out of budget", message="Rice",
            related_type="configuration.BudgetItem", related_id="1")
        already = Notification.objects.create(recipient=user, title="High budget usage", message="Rice",
            related_type="configuration.BudgetItem", related_id="2", event=NotificationEvent.LOW_STOCK)
        other = Notification.objects.create(recipient=user, title="Hello", message="General",
            related_type="requisitions.Requisition", related_id="1")
        migration.mark_budget_alerts(apps, connection.schema_editor())

        alert.refresh_from_db(); already.refresh_from_db(); other.refresh_from_db()
        self.assertEqual(alert.event, NotificationEvent.BUDGET_EXHAUSTION)
        self.assertEqual(already.event, NotificationEvent.LOW_STOCK)
        self.assertEqual(other.event, NotificationEvent.GENERAL)
