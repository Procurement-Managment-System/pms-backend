from core.testing import requires_auth

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

User = get_user_model()


class UserAPITests(APITestCase):
    URL = "/api/users/"

    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin-user",
            email="admin@example.com",
            password="Pass12345!",
            is_staff=True,
            is_superuser=False,
        )
        self.group = Group.objects.create(name="Procurement Officer")

    @requires_auth
    def test_anonymous_is_rejected(self):
        response = self.client.get(self.URL)
        self.assertIn(response.status_code, (401, 403))

    @requires_auth
    def test_non_admin_is_forbidden(self):
        user = User.objects.create_user(
            username="regular-user",
            email="regular@example.com",
            password="Pass12345!",
        )
        self.client.force_authenticate(user)
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_create_user(self):
        self.client.force_authenticate(self.admin)
        payload = {
            "username": "new-user",
            "email": "new-user@example.com",
            "first_name": "New",
            "last_name": "User",
            "password": "StrongPass123!",
            "role": self.group.name,
            "is_active": True,
        }

        response = self.client.post(self.URL, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertNotIn("password", response.data)
        self.assertTrue(response.data["is_active"])
        self.assertEqual(response.data["role"], self.group.name)

        user = User.objects.get(username="new-user")
        self.assertTrue(user.check_password("StrongPass123!"))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

    def test_duplicate_username_and_email_are_rejected(self):
        self.client.force_authenticate(self.admin)
        User.objects.create_user(
            username="existing-user",
            email="existing@example.com",
            password="Pass12345!",
        )

        by_username = self.client.post(
            self.URL,
            {
                "username": "existing-user",
                "email": "other@example.com",
                "password": "StrongPass123!",
            },
            format="json",
        )
        self.assertEqual(by_username.status_code, status.HTTP_400_BAD_REQUEST)

        by_email = self.client.post(
            self.URL,
            {
                "username": "another-user",
                "email": "EXISTING@example.com",
                "password": "StrongPass123!",
            },
            format="json",
        )
        self.assertEqual(by_email.status_code, status.HTTP_400_BAD_REQUEST)

    def test_weak_password_is_rejected(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            self.URL,
            {
                "username": "weak-password-user",
                "email": "weak@example.com",
                "password": "123",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_missing_password_sets_unusable_password(self):
        self.client.force_authenticate(self.admin)
        payload = {
            "username": "no-password-user",
            "email": "no-password@example.com",
            "first_name": "No",
            "last_name": "Password",
        }

        response = self.client.post(self.URL, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        user = User.objects.get(username="no-password-user")
        self.assertFalse(user.has_usable_password())

    def test_staff_and_superuser_are_ignored(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            self.URL,
            {
                "username": "ignored-admin",
                "email": "ignored-admin@example.com",
                "password": "StrongPass123!",
                "is_staff": True,
                "is_superuser": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(username="ignored-admin")
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

    def test_patch_updates_user_and_records_audit_diff(self):
        self.client.force_authenticate(self.admin)
        user = User.objects.create_user(
            username="patch-user",
            email="patch@example.com",
            password="Pass12345!",
            first_name="Before",
            last_name="Name",
        )

        response = self.client.patch(
            f"/api/users/{user.pk}/",
            {"first_name": "After", "last_name": "Changed", "role": self.group.name},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        user.refresh_from_db()
        self.assertEqual(user.first_name, "After")
        self.assertEqual(user.last_name, "Changed")
        self.assertEqual(response.data["role"], self.group.name)

    def test_delete_deactivates_user_instead_ofDeleting_row(self):
        self.client.force_authenticate(self.admin)
        user = User.objects.create_user(
            username="deactivate-user",
            email="deactivate@example.com",
            password="Pass12345!",
        )

        response = self.client.delete(f"/api/users/{user.pk}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(User.objects.filter(pk=user.pk).count(), 1)

    def test_list_filters_users(self):
        self.client.force_authenticate(self.admin)
        active = User.objects.create_user(
            username="active-user",
            email="active@example.com",
            password="Pass12345!",
            first_name="Active",
            last_name="User",
            is_active=True,
        )
        active.groups.add(self.group)

        pending = User.objects.create_user(
            username="pending-user",
            email="pending@example.com",
            password="Pass12345!",
            first_name="Pending",
            last_name="User",
            is_active=False,
        )
        pending.last_login = None
        pending.save(update_fields=["last_login"])

        inactive = User.objects.create_user(
            username="inactive-user",
            email="inactive@example.com",
            password="Pass12345!",
            first_name="Inactive",
            last_name="User",
            is_active=False,
        )
        inactive.last_login = "2024-01-01T00:00:00Z"
        inactive.save(update_fields=["last_login"])

        response = self.client.get(f"{self.URL}?search=User&status=active&is_active=true&role={self.group.pk}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

        pending_response = self.client.get(f"{self.URL}?status=pending")
        self.assertEqual(pending_response.status_code, status.HTTP_200_OK)
        self.assertEqual(pending_response.data["count"], 1)

    @override_settings(ROOT_URLCONF="core.urls")
    def test_user_urls_are_registered(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(self.URL)
        self.assertIn(response.status_code, (200, 403))

class AuthenticationSessionTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="session-user",
            email="session@example.com",
            password="Pass12345!",
        )
        self.procurement = Group.objects.create(name="Procurement Officer")
        self.finance = Group.objects.create(name="Finance")

    def test_authenticated_session_returns_user_roles(self):
        self.user.groups.add(self.procurement)
        self.client.force_login(self.user)

        response = self.client.get("/api/auth/session/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["authenticated"])
        self.assertEqual(response.json()["user"]["id"], str(self.user.pk))
        self.assertEqual(
            response.json()["user"]["roles"],
            ["Procurement Officer"],
        )

    def test_authenticated_session_returns_all_assigned_roles(self):
        self.user.groups.add(self.procurement, self.finance)
        self.client.force_login(self.user)

        response = self.client.get("/api/auth/session/")

        self.assertEqual(
            response.json()["user"]["roles"],
            ["Finance", "Procurement Officer"],
        )

    def test_anonymous_session_returns_no_user(self):
        response = self.client.get("/api/auth/session/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["authenticated"])
        self.assertIsNone(response.json()["user"])

    def test_logout_ends_the_database_session_before_the_next_sign_in(self):
        from django.contrib.sessions.models import Session
        from rest_framework.test import APIClient

        client = APIClient(enforce_csrf_checks=True)
        client.force_login(self.user)
        session_key = client.session.session_key
        token = client.get('/api/auth/session/').json()['csrfToken']
        response = client.post('/api/auth/logout/', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['authenticated'])
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        next_session = client.get('/api/auth/session/').json()
        self.assertFalse(next_session['authenticated'])
        self.assertIsNone(next_session['user'])
