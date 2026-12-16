from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient


@override_settings(PMS_SSO_ENABLED=False, PMS_OPEN_ACCESS=False)
class ActiveWorkspaceTests(TestCase):
    """X-PMS-Workspace lifts a restrictive role only for a workspace the person holds."""

    def make_user(self, username, *groups, staff=False):
        user = get_user_model().objects.create_user(
            username=username, password="pass-12345", is_staff=staff
        )
        for name in groups:
            user.groups.add(Group.objects.get_or_create(name=name)[0])
        client = APIClient()
        client.force_authenticate(user)
        return client

    def roles(self, client, workspace=None):
        headers = {"HTTP_X_PMS_WORKSPACE": workspace} if workspace else {}
        return client.get(reverse("role-list"), **headers).status_code

    def test_admin_who_is_also_auditor_is_admin_in_admin_workspace(self):
        client = self.make_user("both", "System Administrator", "Auditor", staff=True)
        self.assertEqual(self.roles(client), 403)
        self.assertEqual(self.roles(client, "internal-auditor"), 403)
        self.assertEqual(self.roles(client, "system-admin"), 200)

    def test_header_cannot_name_a_workspace_the_person_lacks(self):
        client = self.make_user("auditor", "Auditor", staff=True)
        self.assertEqual(self.roles(client, "system-admin"), 403)
        self.assertEqual(self.roles(client, "cfo"), 403)

    def test_general_user_never_lifts_a_restriction(self):
        client = self.make_user("store", "System Administrator", "Store Manager", "General User", staff=True)
        self.assertEqual(self.roles(client, "general-user"), 403)
        self.assertEqual(self.roles(client, "system-admin"), 200)

    def test_unknown_or_malformed_header_keeps_restrictions(self):
        client = self.make_user("odd", "System Administrator", "Auditor", staff=True)
        self.assertEqual(self.roles(client, "SYSTEM-ADMIN; drop"), 403)
        self.assertEqual(self.roles(client, "nonexistent"), 403)
