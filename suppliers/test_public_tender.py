import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from requisitions.models import Requisition, Solicitation, SolicitationInvitation
from .models import Supplier, SupplierAccount
from .public_tender import tender_token


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   SUPPLIER_REGISTRATION_INVITATION_REQUIRED=True)
class PublicTenderTests(APITestCase):
    def setUp(self):
        # Registration code requests are rate-limited per hour; earlier tests
        # share the same counter, so start each test with a clean count.
        cache.clear()
        self.officer = get_user_model().objects.create_user(username="officer")
        group, _ = Group.objects.get_or_create(name="Procurement")
        self.officer.groups.add(group)
        req = Requisition.objects.create(title="Books", requester=self.officer, status="APPROVED")
        self.tender = Solicitation.objects.create(
            requisition=req, kind="OPEN_TENDER", title="Books", instructions="Quote for books",
            status="PUBLISHED", created_by=self.officer, published_by=self.officer,
            published_at=timezone.now() - timedelta(days=1), closing_at=timezone.now() + timedelta(days=2),
        )
        self.token = tender_token(self.tender)

    def test_public_registration_requires_approval_then_receives_rfq(self):
        payload = {"email": "new@example.test", "invitation_token": self.token}
        response = self.client.post(reverse("supplier-register-request-code"), payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        code = re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()
        response = self.client.post(reverse("supplier-register-verify"), {
            **payload, "code": code, "name": "New Supplier", "contact_person": "Example Contact",
            "phone": "+256700000000", "password": "Sample!SupplierPass123",
            "password_confirm": "Sample!SupplierPass123",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        supplier = Supplier.objects.get(email=payload["email"])
        self.assertEqual(supplier.status, Supplier.Status.PENDING)
        self.assertFalse(SolicitationInvitation.objects.filter(supplier=supplier).exists())
        self.client.force_authenticate(self.officer)
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(reverse("supplier-approve", args=[supplier.pk]))
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(SolicitationInvitation.objects.filter(supplier=supplier, solicitation=self.tender).exists())

    def test_link_rejects_closed_or_restricted_tender(self):
        lookup = reverse("supplier-invitation-lookup", args=[self.token])
        self.assertEqual(self.client.get(lookup).status_code, 200)
        self.tender.kind = "RESTRICTED_TENDER"
        self.tender.save(update_fields=["kind"])
        self.assertEqual(self.client.get(lookup).status_code, 404)
        self.tender.kind = "OPEN_TENDER"
        self.tender.closing_at = timezone.now() - timedelta(seconds=1)
        self.tender.save(update_fields=["kind", "closing_at"])
        self.assertEqual(self.client.get(lookup).status_code, 404)

    def test_claim_requires_active_supplier_and_is_idempotent(self):
        user = get_user_model().objects.create_user(username="supplier")
        group, _ = Group.objects.get_or_create(name="Supplier")
        user.groups.add(group)
        supplier = Supplier.objects.create(name="Existing", email="existing@example.test", status="PENDING")
        SupplierAccount.objects.create(user=user, supplier=supplier)
        self.client.force_authenticate(user)
        url = reverse("supplier-public-tender-claim")
        self.assertEqual(self.client.post(url, {"token": self.token}, format="json").status_code, 403)
        supplier.status = "ACTIVE"
        supplier.save(update_fields=["status"])
        self.assertEqual(self.client.post(url, {"token": self.token}, format="json").status_code, 200)
        self.assertEqual(self.client.post(url, {"token": self.token}, format="json").status_code, 200)
        self.assertEqual(SolicitationInvitation.objects.filter(supplier=supplier, solicitation=self.tender).count(), 1)
