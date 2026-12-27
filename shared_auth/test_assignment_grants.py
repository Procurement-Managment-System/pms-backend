from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase, override_settings

from core.permissions import (
    CanAccessFinance,
    CanAccessProcurement,
    IsRequester,
    IsSystemAdmin,
)
from .grants import (
    APPROVE_PERMISSION,
    FINANCE_PERMISSION,
    PROCUREMENT_MANAGER_PERMISSION,
    REQUEST_PERMISSION,
    REVIEW_PERMISSION,
    SYSTEM_ADMIN_PERMISSION,
    assignment_permissions,
    remember_assignment_grants,
    roles_for_permissions,
)
from .models import AuthIdentity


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

    def test_auth_slugged_pms_permissions_are_normalized(self):
        claims = {
            "permissions": {
                "pms": ["pms_request_create", "requisition_approve"],
            },
        }
        self.assertEqual(
            assignment_permissions(claims),
            {REQUEST_PERMISSION, APPROVE_PERMISSION},
        )

    def test_live_auth_permission_codes_restore_workspace_roles(self):
        for role, permissions, expected in (
            ("pms.system_administrator", [
                "pmsrequestcreate", "pmssystemadmin", "pmsfinanceaccess", "pmsprocurementmanage",
            ], "System Administrator"),
            ("pms.head_of_department", ["pmsrequestcreate", "requisitionreview"], "Head of Department"),
            ("pms.operations_manager", ["pmsrequestcreate", "requisitionreview"], "Operations Manager"),
            ("pms.head_of_school", ["pmsrequestcreate", "requisitionapprove"], "Head of School"),
            ("pms.general_manager", ["pmsrequestcreate", "requisitionapprove"], "General Manager"),
        ):
            with self.subTest(role=role):
                codes = assignment_permissions({"permissions": {"pms": permissions}})
                self.assertEqual(roles_for_permissions(codes, [role]), {expected})

    def test_missing_pms_permission_list_is_not_a_grant(self):
        claims = {"permissions": {"another-client": [REVIEW_PERMISSION]}}
        self.assertEqual(assignment_permissions(claims), set())

    def test_workspace_role_uses_the_auth_role_claim_not_permission_overlap(self):
        codes = {
            REQUEST_PERMISSION,
            FINANCE_PERMISSION,
            SYSTEM_ADMIN_PERMISSION,
            PROCUREMENT_MANAGER_PERMISSION,
        }
        self.assertEqual(
            roles_for_permissions(codes, ["System Administrator"]),
            {"System Administrator"},
        )

    def test_pms_role_codes_are_mapped_to_pms_groups(self):
        self.assertEqual(
            roles_for_permissions(
                {REQUEST_PERMISSION, APPROVE_PERMISSION}, ["pms.rector", "pms.approver"],
            ),
            {"Rector"},
        )

    def test_role_is_not_mirrored_without_all_of_its_required_codes(self):
        self.assertEqual(
            roles_for_permissions({REQUEST_PERMISSION}, ["Procurement Officer"]),
            set(),
        )


@override_settings(OIDC_ISSUER="https://auth.example.test/o", OIDC_CLIENT_ID="pms")
class AuthRoleSyncTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="staff", email="staff@example.test", is_staff=True,
        )
        self.user.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0],
            Group.objects.get_or_create(name="Budget Holder")[0],
        )
        AuthIdentity.objects.create(
            user=self.user,
            issuer="https://auth.example.test/o",
            subject="staff-1",
        )

    def test_grants_refresh_managed_groups_and_keep_local_assignments(self):
        remember_assignment_grants(
            issuer="https://auth.example.test/o",
            subject="staff-1",
            claims={
                "roles": ["System Administrator"],
                "permissions": {"pms": [
                    REQUEST_PERMISSION,
                    FINANCE_PERMISSION,
                    SYSTEM_ADMIN_PERMISSION,
                    PROCUREMENT_MANAGER_PERMISSION,
                ]},
            },
        )

        self.user.refresh_from_db()
        identity = self.user.auth_identity
        self.assertEqual(
            set(self.user.groups.values_list("name", flat=True)),
            # General User is not added: only the roles Auth gives, plus PMS's own.
            {"System Administrator", "Budget Holder"},
        )
        self.assertTrue(self.user.is_staff)
        self.assertFalse(self.user.is_superuser)
        self.assertEqual(
            set(identity.permission_codes),
            {
                REQUEST_PERMISSION,
                FINANCE_PERMISSION,
                SYSTEM_ADMIN_PERMISSION,
                PROCUREMENT_MANAGER_PERMISSION,
            },
        )

    def test_revoking_auth_grants_removes_staff_roles(self):
        remember_assignment_grants(
            issuer="https://auth.example.test/o",
            subject="staff-1",
            claims={"roles": ["Procurement Officer"], "permissions": {"pms": [
                REQUEST_PERMISSION, PROCUREMENT_MANAGER_PERMISSION,
            ]}},
        )
        remember_assignment_grants(
            issuer="https://auth.example.test/o",
            subject="staff-1",
            claims={"roles": ["Procurement Officer"], "permissions": {"pms": []}},
        )

        self.user.refresh_from_db()
        self.assertEqual(set(self.user.groups.values_list("name", flat=True)), {"Budget Holder"})
        self.assertFalse(self.user.is_staff)

    @override_settings(PMS_SSO_ENABLED=True)
    def test_sso_request_and_workspace_permissions_use_auth_codes(self):
        request = SimpleNamespace(user=self.user, method="GET")

        # A cached local staff flag or role cannot grant access without Auth.
        self.assertFalse(IsRequester().has_permission(request, None))
        self.assertFalse(CanAccessProcurement().has_permission(request, None))
        self.assertFalse(CanAccessFinance().has_permission(request, None))
        self.assertFalse(IsSystemAdmin().has_permission(request, None))

        remember_assignment_grants(
            issuer="https://auth.example.test/o",
            subject="staff-1",
            claims={"roles": ["General User"], "permissions": {"pms": [
                REQUEST_PERMISSION,
            ]}},
        )
        request = SimpleNamespace(
            user=get_user_model().objects.get(pk=self.user.pk),
            method="GET",
        )
        self.assertTrue(IsRequester().has_permission(request, None))
        self.assertFalse(CanAccessProcurement().has_permission(request, None))
        self.assertFalse(CanAccessFinance().has_permission(request, None))
        self.assertFalse(IsSystemAdmin().has_permission(request, None))

        remember_assignment_grants(
            issuer="https://auth.example.test/o",
            subject="staff-1",
            claims={"roles": ["System Administrator"], "permissions": {"pms": [
                REQUEST_PERMISSION,
                PROCUREMENT_MANAGER_PERMISSION,
                FINANCE_PERMISSION,
                SYSTEM_ADMIN_PERMISSION,
            ]}},
        )
        request = SimpleNamespace(
            user=get_user_model().objects.get(pk=self.user.pk),
            method="GET",
        )
        self.assertTrue(CanAccessProcurement().has_permission(request, None))
        self.assertTrue(CanAccessFinance().has_permission(request, None))
        self.assertTrue(IsSystemAdmin().has_permission(request, None))
