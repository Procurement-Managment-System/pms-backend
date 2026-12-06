import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from audit.models import AuditLog
from notifications.models import Notification, NotificationEvent

from .models import Supplier, SupplierOnboardingCode, SupplierRegistrationInvitation


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="https://portal.example.test/",
    SUPPLIER_REGISTRATION_INVITATION_REQUIRED=True,
)
class SupplierRegistrationInvitationTests(APITestCase):
    email = "invited@example.test"

    def setUp(self):
        cache.clear()
        self.officer = get_user_model().objects.create_user(username="inviting-officer")
        procurement, _ = Group.objects.get_or_create(name="Procurement")
        self.officer.groups.add(procurement)
        self.client.force_authenticate(self.officer)
        self.list_url = reverse("supplier-invitation-list")
        self.request_url = reverse("supplier-register-request-code")
        self.verify_url = reverse("supplier-register-verify")

    def invite(self, **data):
        return self.client.post(self.list_url, {"email": self.email, **data}, format="json")

    def token(self, response):
        return parse_qs(urlsplit(response.data["link"]).query)["supplierOnboarding"][0]

    def lookup(self, token):
        return self.client.get(reverse("supplier-invitation-lookup", args=[token]))

    def test_create_hashes_token_emails_kampala_expiry_and_audits(self):
        now = datetime(2026, 11, 21, 21, 30, tzinfo=UTC)
        with patch("suppliers.registration_invitations.timezone.now", return_value=now):
            response = self.invite(email=" Invited@Example.Test ", company_name="Example Supplies")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["email_sent"])
        row = SupplierRegistrationInvitation.objects.get()
        self.assertEqual(row.email, self.email)
        self.assertEqual(row.token_hash, sha256(self.token(response).encode()).hexdigest())
        self.assertEqual(row.expires_at, now + timedelta(days=14))
        self.assertEqual(mail.outbox[0].to, [self.email])
        for text in ("inviting-officer", "verification code", "6 December 2026, 00:30 EAT",
                     "details and documents", "ignore this email", response.data["link"]):
            self.assertIn(text, mail.outbox[0].body)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.CREATE,
            object_type=row._meta.label, object_id=str(row.pk)).exists())
        with patch("suppliers.registration_invitations.timezone.now", return_value=now):
            listed = self.client.get(self.list_url, {"status": "PENDING", "q": "example"}).data["results"][0]
        self.assertFalse({"token_hash", "link", "email_sent"} & set(listed))
        self.assertNotIn(self.token(response), str(listed))

    def test_procurement_must_use_an_invitation_to_add_a_supplier(self):
        registry = reverse("supplier-list")
        before = self.client.get(registry)
        rejected = self.client.post(registry, {"name": "Manual supplier", "email": self.email}, format="json")

        self.assertEqual(before.status_code, 200)
        self.assertEqual(rejected.status_code, 410)
        self.assertEqual(rejected.data, {
            "detail": (
                "Suppliers can no longer be registered manually. "
                "Send a supplier invitation or invite them from an RFQ."
            ),
        })
        self.assertEqual(self.client.get(registry).data, before.data)
        self.assertFalse(Supplier.objects.filter(email=self.email).exists())
        self.assertEqual(self.invite().status_code, 201)

    def test_duplicate_and_existing_addresses_conflict(self):
        self.assertEqual(self.invite().status_code, 201)
        duplicate = self.invite(email=self.email.upper())
        self.assertEqual(duplicate.status_code, 409)
        self.assertIn("Resend", duplicate.data["detail"])
        Supplier.objects.create(name="Existing supplier", email="supplier@example.test")
        get_user_model().objects.create_user(username="existing-user", email="user@example.test")
        for email in ("supplier@example.test", "user@example.test"):
            self.assertEqual(self.invite(email=email).status_code, 409)

    def test_resend_rotates_token_and_revoke_hides_metadata(self):
        created = self.invite(company_name="Example Supplies")
        pk = created.data["id"]
        sent = self.client.post(reverse("supplier-invitation-resend", args=[pk]))
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertTrue(sent.data["email_sent"])
        self.assertNotEqual(self.token(created), self.token(sent))
        self.assertEqual(self.lookup(self.token(created)).status_code, 404)
        self.assertEqual(self.lookup(self.token(sent)).data,
                         {"email": self.email, "company_name": "Example Supplies"})
        self.assertEqual(self.client.post(reverse("supplier-invitation-revoke", args=[pk])).status_code, 200)
        revoked = self.lookup(self.token(sent))
        self.assertEqual(revoked.status_code, 404)
        self.assertEqual(revoked.data, self.lookup("not-a-valid-token").data)
        self.assertEqual(self.client.post(reverse("supplier-invitation-resend", args=[pk])).status_code, 409)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.UPDATE,
            object_type="suppliers.SupplierRegistrationInvitation", object_id=str(pk)).count(), 2)

    def test_expired_lookup_and_resend(self):
        created = self.invite()
        later = datetime.fromisoformat(created.data["expires_at"]) + timedelta(seconds=1)
        with patch("suppliers.registration_invitations.timezone.now", return_value=later):
            self.assertEqual(self.lookup(self.token(created)).status_code, 404)
            listed = self.client.get(self.list_url, {"status": "EXPIRED"})
            self.assertEqual(listed.data["results"][0]["status"], "EXPIRED")
            resent = self.client.post(reverse("supplier-invitation-resend", args=[created.data["id"]]))
            self.assertEqual(resent.status_code, 200, resent.data)
            self.assertEqual(self.lookup(self.token(resent)).status_code, 200)

    def test_transport_failures_keep_invitation(self):
        for index, send_failure in enumerate((RuntimeError("test delivery failure"), 0)):
            with patch("suppliers.registration_invitations.send_mail") as send:
                if isinstance(send_failure, Exception):
                    send.side_effect = send_failure
                else:
                    send.return_value = send_failure
                response = self.invite(email=f"failed{index}@example.test")
            self.assertEqual(response.status_code, 201, response.data)
            self.assertFalse(response.data["email_sent"])
            row = SupplierRegistrationInvitation.objects.get(pk=response.data["id"])
            self.assertEqual(row.last_error, "The invitation email could not be sent.")
            self.assertIsNone(row.email_sent_at)
            self.assertEqual(self.lookup(self.token(response)).status_code, 200)

    def test_missing_and_wrong_token_and_successful_registration(self):
        created = self.invite()
        token = self.token(created)
        self.client.force_authenticate(None)
        missing = self.client.post(self.request_url, {"email": self.email}, format="json")
        wrong_email = self.client.post(self.request_url, {
            "email": "another@example.test", "invitation_token": token}, format="json")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(wrong_email.status_code, 400)
        self.assertFalse(SupplierOnboardingCode.objects.exists())
        requested = self.client.post(self.request_url, {
            "email": self.email, "invitation_token": token}, format="json")
        self.assertEqual(requested.status_code, 200, requested.data)
        code = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()
        payload = {
            "name": "Invited Supplier Ltd", "email": self.email, "contact_person": "Example Contact",
            "phone": "+256 700 123456", "password": "Sample!SupplierPass123",
            "password_confirm": "Sample!SupplierPass123", "code": code, "invitation_token": token,
        }
        verified = self.client.post(self.verify_url, payload, format="json")
        self.assertEqual(verified.status_code, 201, verified.data)
        row = SupplierRegistrationInvitation.objects.get(pk=created.data["id"])
        self.assertEqual(row.status, "REGISTERED")
        self.assertEqual(row.registered_supplier.status, "PENDING")
        self.assertTrue(Notification.objects.filter(
            recipient=self.officer, event=NotificationEvent.SUPPLIER_INVITATION_REGISTERED,
        ).exists())
        self.assertEqual(self.lookup(token).status_code, 404)
        cache.clear()
        self.assertEqual(self.client.post(self.verify_url, payload, format="json").status_code, 400)
        self.assertEqual(Supplier.objects.filter(email=self.email).count(), 1)

    def test_procurement_writes_auditors_read_and_other_roles_are_denied(self):
        for role in ("Auditor", "Store Manager", "Supplier"):
            user = get_user_model().objects.create_user(username=role.replace(" ", "-"))
            group, _ = Group.objects.get_or_create(name=role)
            user.groups.add(group)
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(self.list_url).status_code, 200 if role == "Auditor" else 403)
            self.assertEqual(self.invite().status_code, 403)
