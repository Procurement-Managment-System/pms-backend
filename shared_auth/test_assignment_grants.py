from django.test import SimpleTestCase, override_settings

from .grants import APPROVE_PERMISSION, REVIEW_PERMISSION, assignment_permissions


@override_settings(OIDC_CLIENT_ID="pms")
class AssignmentGrantsTests(SimpleTestCase):
    def test_only_the_pms_client_permissions_are_used(self):
        claims = {
            "roles": ["Reviewer"],
            "permissions": {"pms": [APPROVE_PERMISSION], "other-app": [REVIEW_PERMISSION]},
        }
        self.assertEqual(assignment_permissions(claims), {APPROVE_PERMISSION})

    def test_pms_can_grant_both_permissions(self):
        claims = {"permissions": {"pms": [APPROVE_PERMISSION, REVIEW_PERMISSION]}}
        self.assertEqual(assignment_permissions(claims), {APPROVE_PERMISSION, REVIEW_PERMISSION})
