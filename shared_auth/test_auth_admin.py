"""PMS's System Admin adds and edits people; the accounts live in GreenHill Auth."""

from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from departments.models import DepartmentMembership, School
from .grants import organisation_approvers
from .models import AuthIdentity
from .test_access_sync import ISSUER, claims

User = get_user_model()


def auth_reply(status, data):
    response = MagicMock(status_code=status)
    response.json.return_value = data
    return response


@override_settings(PMS_SSO_ENABLED=True, OIDC_ISSUER=ISSUER, OIDC_CLIENT_ID="pms", OIDC_CLIENT_SECRET="secret")
class AuthManagedUserTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user("sysadmin", email="sysadmin@greenhillacademy.ac.ug", is_staff=True, is_superuser=True)
        self.admin.groups.add(Group.objects.get_or_create(name="System Administrator")[0])
        # With GreenHill sign-in, admin rights come from Auth's current grants.
        AuthIdentity.objects.create(user=self.admin, issuer=ISSUER, subject="1",
                                    permission_codes=["pms.system.admin"], grants_checked_at=timezone.now())
        self.client.force_authenticate(self.admin)
        self.school = School.objects.create(name="Kibuli Primary", code="KIB", auth_id=1)

    def test_accounts_without_an_email_are_hidden(self):
        from dashboard.services import stats_summary, user_activity

        hidden = User.objects.create_user("seeded-local")
        shown = User.objects.create_user("listed", email="listed@greenhillacademy.ac.ug")
        listing = self.client.get("/api/users/", {"page_size": 100})
        self.assertEqual(listing.status_code, 200, listing.data)
        rows = listing.data.get("results", listing.data)
        ids = {row["id"] for row in rows}
        self.assertIn(shown.pk, ids)
        self.assertNotIn(hidden.pk, ids)
        self.assertEqual(self.client.get(f"/api/users/{hidden.pk}/").status_code, 404)
        self.assertEqual(stats_summary()["total_users"], User.objects.exclude(email="").count())
        self.assertNotIn(hidden.pk, {item["id"] for item in user_activity()["items"]})
        # Without GreenHill sign-in, local accounts may have no email and stay listed.
        with self.settings(PMS_SSO_ENABLED=False):
            from shared_auth.auth_admin import listed_users
            self.assertIn(hidden, listed_users(User.objects.all()))

    def test_roles_to_choose_from_come_from_auth(self):
        roles = [{"id": 4, "name": "Approver", "description": ""}, {"id": 7, "name": "Reviewer", "description": ""}]
        with patch("shared_auth.auth_admin.requests.request", return_value=auth_reply(200, {"roles": roles})) as call:
            response = self.client.get("/api/users/management/")
        self.assertEqual(response.data, {"managed_by": "greenhill_auth", "roles": roles})
        method, url = call.call_args.args
        self.assertEqual((method, url), ("get", "https://auth.example.test/auth/systems/pms/roles/"))
        self.assertEqual(call.call_args.kwargs["auth"], ("pms", "secret"))

    def test_adding_a_user_creates_them_in_auth_and_applies_their_access_at_once(self):
        # Auth's Approver role carries both of these PMS permissions.
        row = claims("41", "new.approver@greenhillacademy.ac.ug", permissions=["pms_request_create", "requisition_approve"],
                     roles=["pms.head_of_school"], schools=[self.school])
        with patch("shared_auth.auth_admin.requests.request",
                   return_value=auth_reply(201, {"created": True, "user": row})) as call:
            response = self.client.post("/api/users/", {
                "email": "New.Approver@greenhillacademy.ac.ug", "first_name": "New", "last_name": "Approver",
                "role_ids": [4], "school": self.school.pk,
            }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(call.call_args.kwargs["json"], {
            "email": "new.approver@greenhillacademy.ac.ug", "name": "New Approver", "role_ids": [4],
            "school": "Kibuli Primary",
        })
        person = User.objects.get(email__iexact="new.approver@greenhillacademy.ac.ug")
        self.assertEqual(response.data["id"], person.pk)
        self.assertTrue(AuthIdentity.objects.filter(user=person, issuer=ISSUER, subject="41").exists())
        self.assertIn(person, organisation_approvers(school=self.school))

    def test_editing_a_user_updates_their_pms_roles_in_auth(self):
        person = User.objects.create_user("staff", email="staff@greenhillacademy.ac.ug")
        AuthIdentity.objects.create(user=person, issuer=ISSUER, subject="42")
        row = claims("42", "staff@greenhillacademy.ac.ug", permissions=["requisition_approve"],
                     roles=["pms.head_of_school"], schools=[self.school])
        with patch("shared_auth.auth_admin.requests.request",
                   return_value=auth_reply(200, {"created": False, "user": row})) as call:
            response = self.client.patch(f"/api/users/{person.pk}/", {
                "email": "someone.else@greenhillacademy.ac.ug", "first_name": "Staff", "last_name": "Member",
                "role_ids": [4],
            }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        # The email is the person's identity in Auth and is never changed from PMS.
        self.assertEqual(call.call_args.kwargs["json"]["email"], "staff@greenhillacademy.ac.ug")
        self.assertTrue(DepartmentMembership.objects.filter(user=person, school=self.school, is_active=True).exists())

    def test_auth_refusals_are_passed_on_and_nothing_changes_in_pms(self):
        reply = auth_reply(409, {"detail": "This account is suspended in GreenHill Auth."})
        with patch("shared_auth.auth_admin.requests.request", return_value=reply):
            response = self.client.post("/api/users/", {
                "email": "gone@greenhillacademy.ac.ug", "first_name": "Gone", "role_ids": [4],
            }, format="json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["detail"], "This account is suspended in GreenHill Auth.")
        self.assertFalse(User.objects.filter(email="gone@greenhillacademy.ac.ug").exists())

    def test_a_pms_role_is_required_and_existing_emails_are_edited_not_added(self):
        with patch("shared_auth.auth_admin.requests.request") as call:
            self.assertEqual(self.client.post("/api/users/", {
                "email": "x@greenhillacademy.ac.ug", "first_name": "X", "role_ids": [],
            }, format="json").status_code, 400)
            self.assertEqual(self.client.post("/api/users/", {
                "email": "SYSADMIN@greenhillacademy.ac.ug", "first_name": "Dup", "role_ids": [4],
            }, format="json").status_code, 400)
        call.assert_not_called()

    def test_auth_unreachable_is_reported(self):
        import requests
        with patch("shared_auth.auth_admin.requests.request", side_effect=requests.ConnectionError):
            response = self.client.post("/api/users/", {
                "email": "y@greenhillacademy.ac.ug", "first_name": "Y", "role_ids": [4],
            }, format="json")
        self.assertEqual(response.status_code, 503)
        self.assertIn("could not be reached", response.data["detail"])

    def test_users_cannot_be_deleted(self):
        person = User.objects.create_user("keep", email="keep@greenhillacademy.ac.ug")
        self.assertEqual(self.client.delete(f"/api/users/{person.pk}/").status_code, 405)
        self.assertTrue(User.objects.filter(pk=person.pk, is_active=True).exists())
