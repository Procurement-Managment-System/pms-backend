from datetime import timedelta
from hashlib import sha256
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from notifications.models import Notification, NotificationEvent
from requisitions.models import Requisition, Solicitation, SolicitationInvitation

from .models import Supplier, SupplierRegistrationInvitation
from .registration_rfq import deliver_registered_supplier_rfqs


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RegistrationRFQTests(APITestCase):
    def setUp(self):
        self.officer = get_user_model().objects.create_user(username="procurement")
        procurement, _ = Group.objects.get_or_create(name="Procurement")
        self.officer.groups.add(procurement)
        self.requester = get_user_model().objects.create_user(username="requester")
        self.client.force_authenticate(self.officer)
        self.supplier = Supplier.objects.create(
            name="Invited Supplier", email="rfq@example.test", status=Supplier.Status.PENDING,
        )
        self.now = timezone.now()

    def rfq(self, *, published=True, closed=False):
        requisition = Requisition.objects.create(
            title="Supply books", requester=self.requester, status=Requisition.Status.APPROVED,
        )
        return Solicitation.objects.create(
            requisition=requisition, kind=Solicitation.Kind.RFQ, instructions="Quote for books.",
            status=Solicitation.Status.PUBLISHED if published else Solicitation.Status.DRAFT,
            created_by=self.officer, published_by=self.officer if published else None,
            published_at=self.now - timedelta(days=2) if published else None,
            closing_at=self.now + timedelta(days=-1 if closed else 2),
        )

    def registered_invitation(self, solicitation):
        return SupplierRegistrationInvitation.objects.create(
            email=self.supplier.email, token_hash=sha256(str(solicitation.pk).encode()).hexdigest(),
            status=SupplierRegistrationInvitation.Status.REGISTERED,
            registered_supplier=self.supplier, invited_by=self.officer,
            solicitation=solicitation, expires_at=self.now + timedelta(days=14),
        )

    def approve(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("supplier-approve", args=[self.supplier.pk]))

    def test_open_rfq_delivers_once_on_approval_and_retry_is_idempotent(self):
        solicitation = self.rfq()
        self.registered_invitation(solicitation)
        self.assertEqual(self.approve().status_code, 200)
        invitation = SolicitationInvitation.objects.get(solicitation=solicitation, supplier=self.supplier)
        self.assertEqual(invitation.delivery_status, SolicitationInvitation.DeliveryStatus.SENT)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.supplier.email])
        self.assertIn("/supplier/sign-in?supplierInvitation=", mail.outbox[0].body)
        self.assertIn("?supplierInvitation=", mail.outbox[0].body)
        listing = self.client.get(reverse("supplier-invitation-list"), {"solicitation": solicitation.pk})
        self.assertEqual(listing.data["results"][0]["registered_supplier_status"], "ACTIVE")
        self.assertEqual(listing.data["results"][0]["rfq_invitation_status"], "SENT")
        self.assertEqual(self.approve().status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            deliver_registered_supplier_rfqs(self.supplier.pk, Mock(user=self.officer))
        self.assertEqual(SolicitationInvitation.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(Notification.objects.filter(
            event=NotificationEvent.SUPPLIER_INVITATION_APPROVED, recipient=self.officer,
        ).count(), 1)

    def test_closed_and_draft_rfqs_do_not_deliver(self):
        self.registered_invitation(self.rfq(closed=True))
        self.registered_invitation(self.rfq(published=False))
        self.assertEqual(self.approve().status_code, 200)
        self.assertFalse(SolicitationInvitation.objects.exists())
        self.assertEqual(len(mail.outbox), 0)
        messages = list(Notification.objects.filter(
            event=NotificationEvent.SUPPLIER_INVITATION_APPROVED, recipient=self.officer,
        ).values_list("message", flat=True))
        self.assertTrue(any("closed or archived" in message for message in messages))
        self.assertTrue(any("not yet published" in message for message in messages))

    def test_two_open_rfqs_are_delivered(self):
        for _ in range(2):
            self.registered_invitation(self.rfq())
        self.assertEqual(self.approve().status_code, 200)
        self.assertEqual(SolicitationInvitation.objects.filter(supplier=self.supplier).count(), 2)
        self.assertEqual(len(mail.outbox), 2)

    def test_no_registration_invitation_leaves_approval_behavior_as_before(self):
        self.assertEqual(self.approve().status_code, 200)
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.status, Supplier.Status.ACTIVE)
        self.assertFalse(SolicitationInvitation.objects.exists())
        self.assertFalse(Notification.objects.filter(event=NotificationEvent.SUPPLIER_INVITATION_APPROVED).exists())

    def test_only_usable_rfqs_accept_registration_invitations(self):
        invitation_list = reverse("supplier-invitation-list")
        draft = self.rfq(published=False)
        payload = {"email": "draft-supplier@example.test", "solicitation": draft.pk}
        self.assertEqual(self.client.post(invitation_list, payload).status_code, 201)
        self.assertEqual(self.client.get(invitation_list, {"solicitation": draft.pk}).data["count"], 1)
        closed = self.rfq(closed=True)
        self.assertEqual(self.client.post(invitation_list, {**payload, "solicitation": closed.pk}).status_code, 400)
        draft.requisition.archived_at = self.now
        draft.requisition.save(update_fields=["archived_at"])
        self.assertEqual(self.client.post(invitation_list, payload).status_code, 400)

    def test_restricted_tender_and_rfp_accept_registration_invitations(self):
        for index, kind in enumerate((Solicitation.Kind.RESTRICTED_TENDER, Solicitation.Kind.RFP)):
            solicitation = self.rfq(published=False)
            solicitation.kind = kind
            solicitation.save(update_fields=["kind"])
            response = self.client.post(reverse("supplier-invitation-list"), {
                "email": f"new-{index}@example.test", "solicitation": solicitation.pk,
            })
            self.assertEqual(response.status_code, 201, response.data)
