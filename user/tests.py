"""Smoke tests for the Django account model used by this project.

This app does not yet define its own user model or user API. These tests make
the current account foundation explicit and verify the configured auth model.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase


class AccountFoundationTests(TestCase):
    def test_project_uses_django_auth_user_model(self):
        User = get_user_model()
        self.assertEqual(User._meta.app_label, "auth")

    def test_account_can_be_created_with_email_and_names(self):
        User = get_user_model()
        user = User.objects.create_user(
            username="account-test",
            password="pass12345",
            email="account@example.test",
            first_name="Test",
            last_name="Account",
        )
        self.assertTrue(user.check_password("pass12345"))
        self.assertEqual(user.get_full_name(), "Test Account")
        self.assertTrue(user.is_active)
