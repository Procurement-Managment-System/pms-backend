"""P7: audit rows cannot be edited or deleted through the application."""

from datetime import UTC, datetime

from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import transaction
from django.test import RequestFactory, TestCase
from rest_framework.test import APIClient

from audit.admin import AuditLogAdmin
from audit.models import AuditLog, AuditLogImmutableError
from audit.services import record_audit
from audit.testing import create_audit_log_at

User = get_user_model()


class P7AuditImmutabilityTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user(username="p7-actor", first_name="Pat", last_name="Actor")
        self.entry = AuditLog.objects.create(actor=self.actor, actor_name_snapshot="Pat Actor", module="users",
                                             action=AuditLog.Action.UPDATE, details="Original")

    def test_p7_new_rows_can_still_be_written(self):
        record_audit(action=AuditLog.Action.CREATE, module="users", details="Appended")
        AuditLog.objects.bulk_create([AuditLog(module="users", details="Bulk appended")])
        self.assertEqual(AuditLog.objects.filter(details__contains="ppended").count(), 2)

    def test_p7_saving_an_existing_row_is_refused(self):
        self.entry.details = "Rewritten"
        with self.assertRaises(AuditLogImmutableError):
            self.entry.save()
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.details, "Original")

    def test_p7_deleting_a_row_is_refused(self):
        with self.assertRaises(AuditLogImmutableError):
            self.entry.delete()
        self.assertTrue(AuditLog.objects.filter(pk=self.entry.pk).exists())

    def test_p7_queryset_update_delete_and_bulk_update_are_refused(self):
        with self.assertRaises(AuditLogImmutableError):
            AuditLog.objects.filter(pk=self.entry.pk).update(details="Rewritten")
        with self.assertRaises(AuditLogImmutableError):
            AuditLog.objects.all().delete()
        self.entry.details = "Rewritten"
        # bulk_update wraps its writes in atomic(savepoint=False); keep the test transaction usable.
        with self.assertRaises(AuditLogImmutableError), transaction.atomic():
            AuditLog.objects.bulk_update([self.entry], ["details"])
        self.assertEqual(AuditLog.objects.get(pk=self.entry.pk).details, "Original")

    def test_p7_deleting_a_user_keeps_the_row_and_clears_the_actor(self):
        self.actor.delete()
        self.entry = AuditLog.objects.get(pk=self.entry.pk)
        self.assertIsNone(self.entry.actor_id)
        self.assertEqual(self.entry.actor_name_snapshot, "Pat Actor")

    def test_p7_user_deactivation_keeps_working_and_keeps_rows(self):
        admin = User.objects.create_user(username="p7-admin", is_staff=True, is_superuser=True)
        admin.groups.add(Group.objects.get_or_create(name="System Administrator")[0])
        client = APIClient()
        client.force_authenticate(admin)
        response = client.patch(f"/api/users/{self.actor.pk}/", {"is_active": False}, format="json")
        self.assertEqual(response.status_code, 200)
        self.actor.refresh_from_db()
        self.assertFalse(self.actor.is_active)
        self.assertTrue(User.objects.filter(pk=self.actor.pk).exists())
        self.assertTrue(AuditLog.objects.filter(pk=self.entry.pk, actor=self.actor).exists())

    def test_p7_admin_is_read_only(self):
        model_admin = AuditLogAdmin(AuditLog, site)
        request = RequestFactory().get("/admin/audit/auditlog/")
        request.user = User.objects.create_superuser(username="p7-super", password="P7-Super-Strong-1!")
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, self.entry))
        self.assertFalse(model_admin.has_delete_permission(request, self.entry))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))

    def test_p7_admin_delete_page_is_forbidden(self):
        superuser = User.objects.create_superuser(username="p7-super-2", password="P7-Super-Strong-2!")
        self.client.force_login(superuser)
        response = self.client.post(f"/admin/audit/auditlog/{self.entry.pk}/delete/", {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(AuditLog.objects.filter(pk=self.entry.pk).exists())

    def test_p7_rows_can_be_created_at_a_chosen_time(self):
        for instant in (datetime(2026, 11, 21, 20, 30, tzinfo=UTC), datetime(2026, 11, 21, 21, 30, tzinfo=UTC)):
            with self.subTest(instant=instant):
                row = create_audit_log_at(instant, module="users", details="Dated")
                self.assertEqual(AuditLog.objects.get(pk=row.pk).created_at, instant)
