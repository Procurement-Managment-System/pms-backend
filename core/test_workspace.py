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

    def structure(self, client, workspace=None):
        headers = {"HTTP_X_PMS_WORKSPACE": workspace} if workspace else {}
        return client.get("/api/organisation-structure/physical-campuses/", **headers).status_code

    def test_admin_role_without_staff_flag_is_admin_only_in_admin_workspace(self):
        client = self.make_user("cfo-admin", "System Administrator", "Chief Financial Officer")
        for check in (self.roles, self.structure):
            self.assertEqual(check(client, "system-admin"), 200)
            self.assertEqual(check(client, "cfo"), 403)
            self.assertEqual(check(client), 403)

    def test_admin_workspace_is_refused_without_the_admin_role(self):
        client = self.make_user("cfo-only", "Chief Financial Officer")
        for check in (self.roles, self.structure):
            self.assertEqual(check(client, "system-admin"), 403)

    def test_admin_workspace_allows_writes_without_staff_flag(self):
        client = self.make_user("writer", "System Administrator", "Chief Financial Officer")
        url = "/api/organisation-structure/physical-campuses/"
        self.assertEqual(
            client.post(url, {"name": "Main"}, format="json", HTTP_X_PMS_WORKSPACE="cfo").status_code, 403)
        self.assertEqual(
            client.post(url, {"name": "Main"}, format="json", HTTP_X_PMS_WORKSPACE="system-admin").status_code, 201)

    def test_configuration_changes_follow_the_workspace(self):
        from configuration.models import ConfigurationChange

        client = self.make_user("config", "System Administrator", "Chief Financial Officer")
        ConfigurationChange.objects.create(
            tab="Compliance controls", record={"id": "new-1", "name": "Other", "scope": "All schools", "owner": "Admin", "value": "", "status": "Active"}, effective="2026-12-16", reason="Test",
        )
        url = "/api/configuration/changes/"
        for workspace, count in (("system-admin", 1), ("cfo", 0)):
            response = client.get(url, HTTP_X_PMS_WORKSPACE=workspace)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["count"], count, workspace)

    @override_settings(PMS_SSO_ENABLED=True)
    def test_local_admin_role_grants_nothing_with_sso(self):
        client = self.make_user("sso", "System Administrator")
        self.assertEqual(self.roles(client, "system-admin"), 403)

    def test_remaining_admin_checks_follow_the_workspace(self):
        from requisitions.models import Requisition

        owner = get_user_model().objects.create_user(username="owner", password="pass-12345")
        Requisition.objects.create(requester=owner, title="Chairs", status=Requisition.Status.DRAFT)
        client = self.make_user("scoped", "System Administrator", "Contract Officer")
        url = "/api/requisitions/"
        for workspace, count in (("system-admin", 1), ("contract-officer", 0)):
            response = client.get(url, HTTP_X_PMS_WORKSPACE=workspace)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["count"], count, workspace)

    def test_header_applies_only_to_the_person_who_sent_the_request(self):
        from django.test import RequestFactory
        from .permissions import acts_as_admin, is_auditor
        from .workspace import ActiveWorkspaceMiddleware

        people = []
        for name in ("sender", "other"):
            user = get_user_model().objects.create_user(username=name, password="pass-12345")
            for role in ("System Administrator", "Auditor"):
                user.groups.add(Group.objects.get_or_create(name=role)[0])
            people.append(user)
        sender, other = people
        seen = {}

        def view(request):
            seen.update(sender=(acts_as_admin(sender), is_auditor(sender)),
                        other=(acts_as_admin(other), is_auditor(other)))

        request = RequestFactory().get("/", HTTP_X_PMS_WORKSPACE="system-admin")
        request.user = sender
        ActiveWorkspaceMiddleware(view)(request)
        self.assertEqual(seen, {"sender": (True, False), "other": (False, True)})
        self.assertFalse(acts_as_admin(sender))
