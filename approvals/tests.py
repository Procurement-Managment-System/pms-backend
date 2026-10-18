"""API and validation tests for approval levels, rules, and delegations."""
from core.testing import requires_auth

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from .models import ApprovalLevel, Delegation

User = get_user_model()


class ApprovalAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="approval-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="approver", password="pass12345")

    @requires_auth
    def test_approval_levels_require_authentication_but_allow_read_access(self):
        response = self.client.get("/api/approval-levels/")
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        self.client.force_authenticate(self.user)
        response = self.client.get("/api/approval-levels/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/approval-levels/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_admin_can_create_approval_level(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/approval-levels/",
            {"name": "Finance", "order": 1, "role": "Finance"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(ApprovalLevel.objects.filter(name="Finance").exists())

    def test_delegation_cannot_be_created_to_self(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/delegations/",
            {
                "delegator": self.admin.id,
                "delegate": self.admin.id,
                "start_date": "2026-01-01",
                "end_date": "2026-01-10",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("delegate", response.data)

    def test_delegation_model_rejects_end_date_before_start(self):
        delegation = Delegation(
            delegator=self.admin,
            delegate=self.user,
            start_date="2026-01-10",
            end_date="2026-01-01",
        )
        with self.assertRaisesMessage(Exception, "End date cannot be before the start date."):
            delegation.full_clean()