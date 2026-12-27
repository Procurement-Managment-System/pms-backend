"""The scheduled pull of everyone's access from GreenHill Auth."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from departments.models import DepartmentMembership, School, Shop
from .access_sync import AccessSyncError, apply_snapshot, fetch_snapshot
from .grants import organisation_approvers, shop_reviewers
from .models import AuthIdentity

ISSUER = "https://auth.example.test/o"


def claims(sub, email, *, permissions, roles, schools=(), shops=()):
    return {
        "sub": sub, "email": email, "email_verified": True, "name": email,
        "authorized_systems": ["PMS"], "roles": roles,
        "permissions": {"pms": permissions},
        "organization_assignments": {"PMS": [
            {"school_id": school.auth_id, "school": school.name, "department_id": None, "department": ""}
            for school in schools
        ]},
        "shop_assignments": {"PMS": {"all_shops": False, "shops": [
            {"id": shop.auth_id, "code": shop.auth_code, "name": shop.name, "is_active": True}
            for shop in shops
        ]}},
    }


@override_settings(OIDC_ISSUER=ISSUER, OIDC_CLIENT_ID="pms", OIDC_CLIENT_SECRET="secret")
class AccessSyncTests(TestCase):
    def setUp(self):
        self.school = School.objects.create(name="Kibuli Primary", code="KIB", auth_id=1)
        self.shop = Shop.objects.create(name="Uniform Shop", auth_id=7, auth_code="uniform-shop")
        self.person = get_user_model().objects.create_user("approver", email="approver@example.com")
        AuthIdentity.objects.create(user=self.person, issuer=ISSUER, subject="4")

    def test_role_and_shop_added_in_auth_apply_without_the_person_signing_in(self):
        row = claims(
            "4", "approver@example.com",
            permissions=["requisition_approve", "requisition_review", "requisition_review_shop"],
            roles=["pms.head_of_school", "pms.operations_manager"], schools=[self.school], shops=[self.shop],
        )
        result = apply_snapshot({"complete": True, "users": [row]})
        self.assertEqual((result.refreshed, result.revoked, result.failed), (1, 0, []))
        self.assertEqual(list(organisation_approvers(school=self.school)), [self.person])
        self.assertEqual(list(organisation_approvers(shop=self.shop)), [self.person])
        self.assertEqual(list(shop_reviewers(self.shop)), [self.person])

    def test_person_missing_from_snapshot_loses_auth_access(self):
        self.test_role_and_shop_added_in_auth_apply_without_the_person_signing_in()
        result = apply_snapshot({"complete": True, "users": []})
        self.assertEqual(result.revoked, 1)
        self.assertFalse(organisation_approvers(school=self.school).exists())
        self.assertFalse(DepartmentMembership.objects.filter(user=self.person, is_active=True).exists())

    def test_never_signed_in_staff_are_linked_from_the_snapshot(self):
        row = claims(
            "9", "new.approver@example.com", permissions=["pms_request_create", "requisition_approve"],
            roles=["pms.head_of_school"], schools=[self.school],
        )
        result = apply_snapshot({"complete": True, "users": [row]})
        self.assertEqual(result.provisioned, 1)
        newcomer = AuthIdentity.objects.get(issuer=ISSUER, subject="9").user
        self.assertIn(newcomer, organisation_approvers(school=self.school))

    def test_incomplete_or_failed_snapshot_changes_nothing(self):
        class Reply:
            status_code = 200

            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        for payload in ({"users": []}, {"complete": False, "users": []}, ["not", "a", "dict"]):
            with patch("shared_auth.access_sync.requests.get", return_value=Reply(payload)):
                with self.assertRaises(AccessSyncError):
                    fetch_snapshot()
        failed = Reply({})
        failed.status_code = 401
        with patch("shared_auth.access_sync.requests.get", return_value=failed):
            with self.assertRaises(AccessSyncError):
                fetch_snapshot()
