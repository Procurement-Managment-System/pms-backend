"""Every access check asks ``has_pms_permission``; these pin down where the codes come from."""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.utils import timezone

from core.workspace import holds_workspace
from suppliers.models import Supplier, SupplierAccount

from . import authorization
from .grants import (
    BOARD_INVITED_PERMISSION,
    BOARD_PERMISSION,
    BUDGET_HOLDER_PERMISSION,
    CFO_PERMISSION,
    FINANCE_PERMISSION,
    FINANCE_REVIEW_PERMISSION,
    PROCUREMENT_MANAGER_PERMISSION,
    PROCUREMENT_OFFICER_PERMISSION,
    REQUEST_PERMISSION,
    STORE_PERMISSION,
    SUPPLIER_PERMISSION,
    SYSTEM_ADMIN_PERMISSION,
    acts_for_role,
    has_pms_permission,
    is_supplier_account,
    pms_permissions,
    step_role_approvers,
    users_with_permission,
)
from .models import AuthIdentity


class PermissionResolverTests(TestCase):
    def person(self, name, *roles, **fields):
        user = get_user_model().objects.create_user(username=name, password="test-pass", **fields)
        user.groups.set([Group.objects.get_or_create(name=role)[0] for role in roles])
        return user

    def link(self, user, *codes):
        AuthIdentity.objects.create(
            user=user, issuer=settings.OIDC_ISSUER, subject=user.username,
            permission_codes=list(codes), grants_checked_at=timezone.now(),
        )

    def assert_lookup_matches(self, permission, *users):
        """``users_with_permission`` finds exactly the people ``has_pms_permission`` allows."""
        everyone = get_user_model().objects.all()
        allowed = [user for user in everyone if has_pms_permission(user, permission)]
        self.assertCountEqual(allowed, list(users), permission)
        self.assertCountEqual(users_with_permission(permission), list(users), permission)

    @override_settings(PMS_SSO_ENABLED=False)
    def test_without_sso_local_groups_give_their_roles_permissions_by_any_alias(self):
        cfo = self.person("cfo", "CFO")
        finance = self.person("finance", "Finance Officer")
        procurement = self.person("procurement", "procurement manager")
        self.assertTrue(has_pms_permission(cfo, CFO_PERMISSION))
        self.assertTrue(has_pms_permission(cfo, FINANCE_PERMISSION))
        self.assertFalse(has_pms_permission(cfo, FINANCE_REVIEW_PERMISSION))
        self.assertTrue(has_pms_permission(finance, FINANCE_REVIEW_PERMISSION))
        self.assertTrue(has_pms_permission(procurement, PROCUREMENT_OFFICER_PERMISSION))
        self.assert_lookup_matches(CFO_PERMISSION, cfo)
        self.assert_lookup_matches(FINANCE_REVIEW_PERMISSION, finance)

    @override_settings(PMS_SSO_ENABLED=False)
    def test_without_sso_staff_flags_give_administrator_permissions_but_not_the_workspace(self):
        staff = self.person("staff", is_staff=True)
        root = self.person("root", is_superuser=True)
        self.person("plain")
        self.assertTrue(has_pms_permission(staff, SYSTEM_ADMIN_PERMISSION))
        self.assertTrue(has_pms_permission(root, PROCUREMENT_MANAGER_PERMISSION))
        self.assertFalse(has_pms_permission(staff, SYSTEM_ADMIN_PERMISSION, account_flags=False))
        self.assertFalse(holds_workspace(staff, "system-admin"))
        self.assert_lookup_matches(SYSTEM_ADMIN_PERMISSION, staff, root)

    @override_settings(PMS_SSO_ENABLED=False)
    def test_without_sso_staff_hold_the_default_role_and_suppliers_hold_nothing(self):
        staff = self.person("staff")
        supplier = self.person("supplier", "Supplier")
        SupplierAccount.objects.create(
            user=supplier, supplier=Supplier.objects.create(name="Acme", email="acme@example.com"),
        )
        self.assertTrue(has_pms_permission(staff, REQUEST_PERMISSION))
        group_only = self.person("group-only-supplier", "Supplier")
        # A supplier holds only the supplier permission, never a staff one.
        self.assertEqual(pms_permissions(supplier), frozenset({SUPPLIER_PERMISSION}))
        self.assertEqual(pms_permissions(group_only), frozenset({SUPPLIER_PERMISSION}))
        self.assertTrue(is_supplier_account(group_only))
        self.assert_lookup_matches(REQUEST_PERMISSION, staff)

    @override_settings(PMS_SSO_ENABLED=False)
    def test_without_sso_linked_accounts_follow_auth_not_their_groups(self):
        linked = self.person("linked", "Chief Financial Officer", is_staff=True)
        self.link(linked, REQUEST_PERMISSION)
        self.assertEqual(pms_permissions(linked), frozenset({REQUEST_PERMISSION}))
        self.assert_lookup_matches(CFO_PERMISSION)

    @override_settings(PMS_SSO_ENABLED=False)
    def test_without_sso_linking_never_lifts_a_restrictive_role(self):
        linked = self.person("linked-store", "Store Manager", "Chief Financial Officer")
        self.link(linked, REQUEST_PERMISSION)
        self.assertEqual(pms_permissions(linked), frozenset({REQUEST_PERMISSION, STORE_PERMISSION}))
        self.assert_lookup_matches(STORE_PERMISSION, linked)

    @override_settings(PMS_SSO_ENABLED=True)
    def test_with_sso_auth_grants_decide_and_auth_role_groups_give_nothing(self):
        granted = self.person("granted")
        self.link(granted, CFO_PERMISSION)
        self.person("group-only", "Chief Financial Officer", is_superuser=True)
        stale = self.person("stale")
        AuthIdentity.objects.create(
            user=stale, issuer=settings.OIDC_ISSUER, subject="stale",
            permission_codes=[CFO_PERMISSION],
            grants_checked_at=timezone.now() - timedelta(days=2),
        )
        self.assert_lookup_matches(CFO_PERMISSION, granted)
        self.assert_lookup_matches(SYSTEM_ADMIN_PERMISSION)

    @override_settings(PMS_SSO_ENABLED=True)
    def test_roles_pms_assigns_itself_give_their_permissions_with_sso_too(self):
        holder = self.person("holder", "Budget Holder")
        board = self.person("board", "Board Members")
        invited = self.person("invited", authorization.INVITED_BOARD_MEMBER)
        self.assert_lookup_matches(BUDGET_HOLDER_PERMISSION, holder)
        self.assert_lookup_matches(BOARD_PERMISSION, board)
        self.assert_lookup_matches(BOARD_INVITED_PERMISSION, invited)
        self.assertTrue(holds_workspace(board, "board-member"))

    def test_inactive_and_anonymous_users_hold_nothing(self):
        from django.contrib.auth.models import AnonymousUser

        inactive = self.person("inactive", "System Administrator", is_active=False)
        self.assertEqual(pms_permissions(inactive), frozenset())
        self.assertEqual(pms_permissions(AnonymousUser()), frozenset())

    @override_settings(PMS_SSO_ENABLED=False)
    def test_approval_steps_resolve_their_role_to_its_duty_permission(self):
        finance = self.person("finance", "Finance")
        self.person("admin", "System Administrator")
        custom = self.person("custom", "Facilities Lead")
        # An administrator holds finance access but is not a Finance approver.
        self.assertCountEqual(step_role_approvers("Finance Officer"), [finance])
        self.assertCountEqual(step_role_approvers("Facilities Lead"), [custom])
        self.assertTrue(acts_for_role(finance, "finance"))
        self.assertFalse(acts_for_role(custom, "Finance"))

    def test_store_permission_is_its_own_duty(self):
        self.assertEqual(authorization.duty_permission_for_role_name("store manager"), STORE_PERMISSION)
        self.assertIsNone(authorization.duty_permission_for_role_name("Facilities Lead"))
