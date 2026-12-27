"""PMS's default roles and permissions, and managing them in GreenHill Auth from PMS."""

from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from . import authorization
from .grants import AUTH_MANAGED_ROLE_PERMISSIONS, _auth_permission_code_alias
from .models import AuthIdentity
from .test_access_sync import ISSUER
from .test_auth_admin import auth_reply

User = get_user_model()
CATALOGUE_URL = "https://auth.example.test/auth/systems/pms/catalogue/"

AUTH_CATALOGUE = {
    "system": "PMS",
    "permissions": [
        {"id": 1, "name": "PMS Request Create", "code": "pms_request_create", "description": "", "is_active": True},
        {"id": 2, "name": "Requisition Approve", "code": "requisition_approve", "description": "", "is_active": True},
        {"id": 3, "name": "PMS System Admin", "code": "pms_system_admin", "description": "", "is_active": True},
        {"id": 4, "name": "Hand Made", "code": "hand_made", "description": "Added in Auth", "is_active": True},
        {"id": 5, "name": "Retired", "code": "retired", "description": "", "is_active": False},
    ],
    "roles": [
        {"id": 10, "name": "System Administrator", "code": "pms.system_administrator", "description": "",
         "is_active": True, "permissions": ["PMS Request Create", "PMS System Admin"], "user_count": 1},
        {"id": 11, "name": "Head of School", "code": "pms.head_of_school", "description": "", "is_active": True,
         "permissions": ["PMS Request Create", "Requisition Approve"], "user_count": 3},
        {"id": 12, "name": "Buyer", "code": "pms.buyer", "description": "", "is_active": True,
         "permissions": [], "user_count": 2},
    ],
}


class DefaultsTests(SimpleTestCase):
    def test_role_defaults_match_the_auth_catalogue_pms_has_used(self):
        self.assertEqual(AUTH_MANAGED_ROLE_PERMISSIONS["System Administrator"], frozenset({
            "pms.request.create", "pms.system.admin", "pms.finance.access", "pms.procurement.manage",
        }))
        self.assertEqual(AUTH_MANAGED_ROLE_PERMISSIONS["Internal Auditor"], frozenset({"pms.audit.read"}))
        self.assertEqual(set(AUTH_MANAGED_ROLE_PERMISSIONS), set(authorization.ROLES))

    def test_auth_codes_still_map_to_pms_codes(self):
        self.assertEqual(_auth_permission_code_alias("pms_request_create"), "pms.request.create")
        self.assertEqual(_auth_permission_code_alias("pmsrequestcreate"), "pms.request.create")
        self.assertEqual(_auth_permission_code_alias("requisition_review"), "pms.requisition.review")
        self.assertEqual(_auth_permission_code_alias("something_else"), "something_else")

    def test_sync_body_lists_every_default_and_keeps_admin_permissions(self):
        body = authorization.catalogue_defaults()
        self.assertEqual(len(body["permissions"]), len(authorization.PERMISSIONS))
        admin = next(role for role in body["roles"] if role["name"] == "System Administrator")
        self.assertIn("PMS System Admin", admin["permissions"])
        self.assertIn("PMS Request Create", admin["permissions"])


@override_settings(PMS_SSO_ENABLED=True, OIDC_ISSUER=ISSUER, OIDC_CLIENT_ID="pms", OIDC_CLIENT_SECRET="secret")
class SyncCommandTests(SimpleTestCase):
    def test_pushes_the_defaults_to_auth(self):
        answer = {**AUTH_CATALOGUE, "summary": {"roles_created": ["Rector"], "links_added": 2, "links_removed": 0}}
        out = StringIO()
        with patch("shared_auth.auth_admin.requests.request", return_value=auth_reply(200, answer)) as call:
            call_command("sync_authorization", "--reset", stdout=out)
        method, url = call.call_args.args
        self.assertEqual((method, url), ("post", CATALOGUE_URL))
        body = call.call_args.kwargs["json"]
        self.assertIs(body["reset"], True)
        self.assertEqual({row["name"] for row in body["roles"]}, set(authorization.ROLES))
        self.assertIn("Roles created: Rector.", out.getvalue())

    def test_reports_auth_failures(self):
        with patch("shared_auth.auth_admin.requests.request", return_value=auth_reply(401, {})):
            with self.assertRaises(CommandError):
                call_command("sync_authorization", stdout=StringIO())


@override_settings(PMS_SSO_ENABLED=True, OIDC_ISSUER=ISSUER, OIDC_CLIENT_ID="pms", OIDC_CLIENT_SECRET="secret")
class RoleCatalogueApiTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user("sysadmin", email="sysadmin@greenhillacademy.ac.ug", is_staff=True)
        self.admin.groups.add(Group.objects.get_or_create(name="System Administrator")[0])
        AuthIdentity.objects.create(user=self.admin, issuer=ISSUER, subject="1",
                                    permission_codes=["pms.system.admin"], grants_checked_at=timezone.now())
        self.client.force_authenticate(self.admin)

    def test_only_system_administrators_may_manage_roles(self):
        person = User.objects.create_user("staff", email="staff@greenhillacademy.ac.ug")
        self.client.force_authenticate(person)
        self.assertEqual(self.client.get("/api/roles/permissions/").status_code, 403)

    def test_lists_the_catalogue_grouped_with_pms_defaults(self):
        with patch("shared_auth.auth_admin.requests.request", return_value=auth_reply(200, AUTH_CATALOGUE)):
            data = self.client.get("/api/roles/permissions/").data
        names = [p["name"] for p in data["permissions"]]
        self.assertNotIn("Retired", names)
        request_create = next(p for p in data["permissions"] if p["name"] == "PMS Request Create")
        self.assertEqual((request_create["code"], request_create["group"]), ("pms.request.create", "requests"))
        self.assertEqual(next(p for p in data["permissions"] if p["name"] == "Hand Made")["group"], "other")
        self.assertEqual(data["groups"][-1], {"key": "other", "name": "Other"})
        admin = next(r for r in data["roles"] if r["name"] == "System Administrator")
        self.assertEqual(admin["locked_permissions"], ["PMS Request Create", "PMS System Admin"])
        self.assertTrue(admin["built_in"])
        self.assertFalse(next(r for r in data["roles"] if r["name"] == "Buyer")["built_in"])

    def test_the_administrator_role_keeps_its_locked_permissions(self):
        replies = [auth_reply(200, AUTH_CATALOGUE), auth_reply(200, {"id": 10, "permissions": []})]
        with patch("shared_auth.auth_admin.requests.request", side_effect=replies) as call:
            response = self.client.post("/api/roles/permissions/10/", {"permissions": []}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        method, url = call.call_args.args
        self.assertEqual((method, url), ("post", f"{CATALOGUE_URL}roles/10/"))
        self.assertEqual(call.call_args.kwargs["json"], {
            "permissions": ["PMS Request Create", "PMS System Admin"], "actor": "sysadmin@greenhillacademy.ac.ug",
        })

    def test_adds_a_role(self):
        with patch("shared_auth.auth_admin.requests.request",
                   return_value=auth_reply(201, {"id": 13, "name": "Buyer 2"})) as call:
            response = self.client.post("/api/roles/permissions/", {
                "name": " Buyer 2 ", "permissions": ["Requisition Approve"],
            }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(call.call_args.kwargs["json"]["permissions"], ["Requisition Approve"])
        self.assertEqual(call.call_args.kwargs["json"]["name"], "Buyer 2")

    def test_pms_own_roles_cannot_be_deleted_but_others_move_their_people(self):
        with patch("shared_auth.auth_admin.requests.request", return_value=auth_reply(200, AUTH_CATALOGUE)):
            response = self.client.delete("/api/roles/permissions/11/")
        self.assertEqual(response.status_code, 400)

        replies = [auth_reply(200, AUTH_CATALOGUE), auth_reply(200, {"deleted": True, "people_moved": 2})]
        with patch("shared_auth.auth_admin.requests.request", side_effect=replies) as call:
            response = self.client.delete("/api/roles/permissions/12/?reassign_to=11")
        self.assertEqual(response.data, {"deleted": True, "people_moved": 2})
        method, url = call.call_args.args
        self.assertEqual(method, "delete")
        self.assertEqual(url, f"{CATALOGUE_URL}roles/12/?reassign_to=11&actor=sysadmin%40greenhillacademy.ac.ug")

    @override_settings(PMS_SSO_ENABLED=False)
    def test_without_greenhill_sign_in_the_screen_says_where_roles_live(self):
        with patch("shared_auth.auth_admin.requests.request") as call:
            data = self.client.get("/api/roles/permissions/").data
        call.assert_not_called()
        self.assertEqual(data["managed_by"], "pms")
