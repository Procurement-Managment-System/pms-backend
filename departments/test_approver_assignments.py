from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from shared_auth.models import AuthIdentity

from .models import School, Shop
from .structure import OrganisationApproversView, OrganisationStructureView


@override_settings(OIDC_ISSUER="https://auth.example.test")
class ApproverAssignmentTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_superuser("admin")
        self.approver = users.create_user("approver")
        self.reviewer = users.create_user("reviewer")
        self.expired = users.create_user("expired-approver")
        for person in (self.approver, self.reviewer, self.expired):
            AuthIdentity.objects.create(
                user=person,
                issuer="https://auth.example.test",
                subject=person.username,
                can_approve_requests=person != self.reviewer,
                can_review_requests=True,
                grants_checked_at=timezone.now() - (timedelta(days=2) if person == self.expired else timedelta()),
            )
        self.school = School.objects.create(name="Primary", code="PRI", owner=self.admin)
        self.shop = Shop.objects.create(name="Uniform Shop")
        self.factory = APIRequestFactory()

    def patch(self, kind, pk, data, user=None):
        request = self.factory.patch("/", data, format="json")
        force_authenticate(request, user=user or self.admin)
        return OrganisationApproversView.as_view()(request, kind=kind, pk=pk)

    def test_picker_and_save_require_a_current_approver_grant(self):
        request = self.factory.get("/")
        force_authenticate(request, user=self.admin)
        picker = OrganisationStructureView.as_view()(request, kind="approver-candidates")
        self.assertEqual(picker.data, [{"id": self.approver.pk, "name": "approver"}])

        payload = {"academic_approver": self.approver.pk, "non_academic_approver": self.reviewer.pk}
        response = self.patch("schools", self.school.pk, payload)
        self.assertEqual(response.status_code, 400)
        self.school.refresh_from_db()
        self.assertIsNone(self.school.academic_approver_id)

        payload["non_academic_approver"] = self.approver.pk
        self.assertEqual(self.patch("schools", self.school.pk, payload).status_code, 200)
        self.school.refresh_from_db()
        self.assertEqual(self.school.academic_approver, self.approver)
        self.assertEqual(self.school.non_academic_approver, self.approver)
        self.assertEqual(self.school.owner, self.admin)

        self.assertEqual(self.patch("shops", self.shop.pk, {"services_approver": self.expired.pk}).status_code, 400)
        self.assertEqual(self.patch("shops", self.shop.pk, {"services_approver": self.approver.pk}).status_code, 200)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.services_approver, self.approver)

    def test_non_admin_cannot_edit_and_admin_can_clear_assignment(self):
        self.shop.services_approver = self.approver
        self.shop.save(update_fields=["services_approver"])
        self.assertEqual(self.patch("shops", self.shop.pk, {"services_approver": None}, self.approver).status_code, 403)
        self.assertEqual(self.patch("shops", self.shop.pk, {"services_approver": None}).status_code, 200)
        self.shop.refresh_from_db()
        self.assertIsNone(self.shop.services_approver_id)
