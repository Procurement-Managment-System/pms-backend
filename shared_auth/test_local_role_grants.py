from io import StringIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .grants import APPROVE_PERMISSION, REVIEW_PERMISSION, assignable_staff
from .models import AuthIdentity


class LocalRoleAssignmentTests(TestCase):
    def person(self, name, *roles, **fields):
        user = get_user_model().objects.create_user(username=name, password="test-pass", **fields)
        user.groups.set([Group.objects.get_or_create(name=role)[0] for role in roles])
        return user

    @override_settings(PMS_SSO_ENABLED=False)
    def test_local_roles_decide_for_unlinked_accounts_without_sso(self):
        reviewer = self.person("reviewer", "Operations Manager")
        approver = self.person("approver", "Head of School", "Chief Financial Officer")
        both = self.person("both", "Head of Department", "Rector")
        self.person("general", "General User")
        self.person("cfo-only", "Chief Financial Officer")
        self.person("old-reviewer", "Reviewer")
        self.person("old-approver", "Approver")
        self.person("inactive", "Head of Department", "Rector", is_active=False)
        self.assertCountEqual(assignable_staff(REVIEW_PERMISSION), [reviewer, both])
        self.assertCountEqual(assignable_staff(APPROVE_PERMISSION), [approver, both])

    @override_settings(PMS_SSO_ENABLED=True)
    def test_local_roles_grant_nothing_with_sso(self):
        self.person("reviewer", "Head of Department", "Rector")
        self.assertFalse(assignable_staff(REVIEW_PERMISSION).exists())
        self.assertFalse(assignable_staff(APPROVE_PERMISSION).exists())

    @override_settings(PMS_SSO_ENABLED=False)
    def test_linked_accounts_still_follow_their_auth_grants(self):
        linked = self.person("linked", "Head of Department", "Rector")
        AuthIdentity.objects.create(
            user=linked, issuer=settings.OIDC_ISSUER, subject="linked",
            can_review_requests=True, grants_checked_at=timezone.now(),
        )
        self.assertCountEqual(assignable_staff(REVIEW_PERMISSION), [linked])
        self.assertFalse(assignable_staff(APPROVE_PERMISSION).exists())

    def test_seed_command_adds_missing_roles_once(self):
        Group.objects.create(name="Rector")
        for _ in range(2):
            call_command("seed_staff_roles", stdout=StringIO())
        for role in ("Head of Department", "Rector", "Finance", "General User", "Board Member"):
            self.assertEqual(Group.objects.filter(name=role).count(), 1, role)
