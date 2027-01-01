import importlib
import re
from types import SimpleNamespace
from uuid import uuid4

from core.testing import requires_auth
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection
from django.test import override_settings
from django.test.client import RequestFactory
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory, APITestCase, force_authenticate
from rest_framework import serializers

from audit.models import AuditLog
from core.permissions import (
    IsActiveSupplier,
    IsInternalUser,
    IsNotSupplier,
    IsStoreManager,
    IsSupplier,
)

from .models import Supplier, SupplierAccount

User = get_user_model()
RBAC_TEST_MIDDLEWARE = tuple(
    middleware
    for middleware in settings.MIDDLEWARE
    if middleware != "configuration.middleware.EffectiveDateMiddleware"
)


def _request(user, method="get"):
    request = getattr(RequestFactory(), method)("/")
    request.user = user
    return request


class SupplierRoleMigrationTests(APITestCase):
    def test_supplier_and_store_manager_groups_exist_and_migration_is_idempotent(self):
        migration = importlib.import_module(
            "suppliers.migrations.0004_supplier_accounts_and_roles"
        )
        migration.create_supplier_roles(
            apps, SimpleNamespace(connection=connection)
        )
        migration.create_supplier_roles(
            apps, SimpleNamespace(connection=connection)
        )

        for name in ("Supplier", "Store Manager"):
            self.assertEqual(Group.objects.filter(name=name).count(), 1)


class IsSupplierPermissionTests(APITestCase):
    @requires_auth
    def test_rbac_is_supplier_requires_group_and_active_linked_account(self):
        user = User.objects.create_user(username="supplier-permission-user")
        supplier_group = Group.objects.get(name="Supplier")
        supplier = Supplier.objects.create(name="Supplier Permission", email="p@example.test")
        permission = IsSupplier()

        self.assertFalse(permission.has_permission(_request(user), None))
        user.groups.add(supplier_group)
        self.assertFalse(permission.has_permission(_request(user), None))

        account = SupplierAccount.objects.create(user=user, supplier=supplier)
        request = _request(user)
        self.assertTrue(permission.has_permission(request, None))
        self.assertEqual(request.supplier, supplier)

        user.is_active = False
        user.save(update_fields=["is_active"])
        self.assertFalse(permission.has_permission(_request(user), None))
        account.delete()

    @requires_auth
    def test_rbac_supplier_guard_also_rejects_accounts_without_supplier_group(self):
        user = User.objects.create_user(username="supplier-account-only-user")
        supplier = Supplier.objects.create(
            name="Supplier Account Only", email="account-only@example.test"
        )
        SupplierAccount.objects.create(user=user, supplier=supplier)
        self.assertFalse(IsNotSupplier().has_permission(_request(user), None))
        self.assertTrue(IsNotSupplier().has_permission(_request(AnonymousUser()), None))

    def test_rbac_is_supplier_rejects_anonymous_even_with_authentication_disabled(self):
        with override_settings(
            REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES": []}
        ):
            self.assertFalse(IsSupplier().has_permission(_request(AnonymousUser()), None))


class IsActiveSupplierPermissionTests(APITestCase):
    @requires_auth
    def test_rbac_active_supplier_allows_active_and_rejects_other_statuses(self):
        user = User.objects.create_user(username="active-supplier-user")
        user.groups.add(Group.objects.get(name="Supplier"))
        supplier = Supplier.objects.create(
            name="Active Supplier Permission", email="active@example.test"
        )
        SupplierAccount.objects.create(user=user, supplier=supplier)
        permission = IsActiveSupplier()

        supplier.status = Supplier.Status.ACTIVE
        supplier.save(update_fields=["status"])
        self.assertTrue(permission.has_permission(_request(user), None))
        for supplier_status in (
            Supplier.Status.PENDING,
            Supplier.Status.REJECTED,
            Supplier.Status.INACTIVE,
            Supplier.Status.SUSPENDED,
        ):
            supplier.status = supplier_status
            supplier.save(update_fields=["status"])
            self.assertFalse(permission.has_permission(_request(user), None))
            self.assertIn(supplier_status, permission.message)

    @requires_auth
    def test_rbac_active_supplier_rejects_wrong_group_and_missing_account(self):
        user = User.objects.create_user(username="unlinked-active-supplier")
        permission = IsActiveSupplier()
        self.assertFalse(permission.has_permission(_request(user), None))

        user.groups.add(Group.objects.get(name="Supplier"))
        self.assertFalse(permission.has_permission(_request(user), None))

    def test_rbac_active_supplier_rejects_anonymous_under_temporary_auth_off(self):
        with override_settings(
            REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES": []}
        ):
            self.assertFalse(
                IsActiveSupplier().has_permission(_request(AnonymousUser()), None)
            )


class IsStoreManagerPermissionTests(APITestCase):
    @requires_auth
    def test_rbac_store_manager_allows_group_and_system_admin_only(self):
        manager = User.objects.create_user(username="store-manager-user")
        manager.groups.add(Group.objects.get(name="Store Manager"))
        admin = User.objects.create_user(username="store-manager-admin", is_staff=True)
        ordinary = User.objects.create_user(username="other-role-user")
        supplier = User.objects.create_user(username="store-manager-supplier")
        supplier.groups.add(Group.objects.get(name="Supplier"))

        permission = IsStoreManager()
        self.assertTrue(permission.has_permission(_request(manager), None))
        self.assertTrue(permission.has_permission(_request(admin), None))
        superuser = User.objects.create_user(
            username="store-manager-superuser", is_superuser=True
        )
        self.assertTrue(permission.has_permission(_request(superuser), None))
        self.assertFalse(permission.has_permission(_request(ordinary), None))
        self.assertFalse(permission.has_permission(_request(supplier), None))
        self.assertFalse(
            permission.has_permission(_request(AnonymousUser()), None)
        )

    def test_rbac_store_manager_does_not_bypass_temporary_auth_off(self):
        with override_settings(
            REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES": []}
        ):
            self.assertFalse(
                IsStoreManager().has_permission(_request(AnonymousUser()), None)
            )


class IsInternalUserPermissionTests(APITestCase):
    @requires_auth
    def test_rbac_internal_user_rejects_supplier_group_and_linked_accounts(self):
        ordinary = User.objects.create_user(username="internal-user")
        supplier = User.objects.create_user(username="internal-supplier")
        supplier.groups.add(Group.objects.get(name="Supplier"))
        linked_without_group = User.objects.create_user(
            username="linked-without-supplier-group"
        )
        supplier_record = Supplier.objects.create(
            name="Internal Permission Supplier", email="internal@example.test"
        )
        SupplierAccount.objects.create(user=linked_without_group, supplier=supplier_record)
        permission = IsInternalUser()

        self.assertTrue(permission.has_permission(_request(ordinary), None))
        self.assertFalse(permission.has_permission(_request(supplier), None))
        self.assertFalse(permission.has_permission(_request(linked_without_group), None))
        self.assertFalse(
            permission.has_permission(_request(AnonymousUser()), None)
        )

    def test_rbac_internal_user_rejects_anonymous_under_temporary_auth_off(self):
        with override_settings(
            REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES": []}
        ):
            self.assertFalse(
                IsInternalUser().has_permission(_request(AnonymousUser()), None)
            )


@override_settings(MIDDLEWARE=RBAC_TEST_MIDDLEWARE)
class SupplierRoleExclusivityTests(APITestCase):
    @requires_auth
    def test_rbac_supplier_role_cannot_be_combined_with_internal_role(self):
        supplier_group = Group.objects.get(name="Supplier")
        internal_group, _ = Group.objects.get_or_create(name="Procurement Officer")
        user = User.objects.create_user(username="role-exclusivity-user")
        user.groups.add(internal_group)

        from users.serializers import validate_role_assignment

        with self.assertRaises(serializers.ValidationError) as error:
            validate_role_assignment(user, supplier_group)
        self.assertIn("Remove the existing internal role", str(error.exception))

        user.groups.set([supplier_group])
        with self.assertRaises(serializers.ValidationError) as error:
            validate_role_assignment(user, internal_group)
        self.assertIn("remove the Supplier role", str(error.exception))

    @requires_auth
    def test_rbac_admin_cannot_be_assigned_supplier_role(self):
        from users.serializers import validate_role_assignment

        admin = User.objects.create_user(username="role-exclusivity-admin", is_staff=True)
        with self.assertRaises(serializers.ValidationError) as error:
            validate_role_assignment(admin, Group.objects.get(name="Supplier"))
        self.assertIn("cannot be assigned the Supplier role", str(error.exception))

    def test_rbac_django_user_admin_rejects_staff_supplier_assignment(self):
        from users.admin import SupplierAwareUserChangeForm

        admin = User.objects.create_user(username="django-admin-supplier", is_staff=True)
        form = SupplierAwareUserChangeForm(instance=admin)
        form.cleaned_data = {
            "groups": Group.objects.filter(name__iexact="Supplier"),
            "is_staff": True,
            "is_superuser": False,
        }
        with self.assertRaises(DjangoValidationError):
            form.clean()

    @requires_auth
    def test_rbac_role_assignment_endpoint_rejects_supplier_internal_conflicts(self):
        admin = User.objects.create_user(
            username="role-assignment-admin", is_staff=True
        )
        supplier_group = Group.objects.get(name="Supplier")
        internal_group, _ = Group.objects.get_or_create(name="Procurement Officer")
        internal_user = User.objects.create_user(username="role-assignment-internal")
        internal_user.groups.add(internal_group)
        supplier_user = User.objects.create_user(username="role-assignment-supplier")
        supplier_user.groups.add(supplier_group)
        self.client.force_authenticate(admin)
        url = reverse("api-admin-user-role-assign", args=[internal_user.pk])

        response = self.client.patch(url, {"roleId": supplier_group.pk})
        self.assertEqual(response.status_code, 400, response.data)

        url = reverse("api-admin-user-role-assign", args=[supplier_user.pk])
        response = self.client.patch(url, {"roleId": internal_group.pk})
        self.assertEqual(response.status_code, 400, response.data)

        admin_url = reverse("api-admin-user-role-assign", args=[admin.pk])
        response = self.client.patch(admin_url, {"roleId": supplier_group.pk})
        self.assertEqual(response.status_code, 400, response.data)


@override_settings(MIDDLEWARE=RBAC_TEST_MIDDLEWARE)
class SupplierAccountLinkTests(APITestCase):
    def setUp(self):
        self.procurement = User.objects.create_user(
            username="supplier-link-procurement"
        )
        self.procurement.groups.add(
            Group.objects.get_or_create(name="Procurement Officer")[0]
        )
        self.admin = User.objects.create_user(
            username="supplier-link-admin", is_staff=True
        )
        self.supplier_user = User.objects.create_user(
            username="supplier-link-user"
        )
        self.supplier_user.groups.add(Group.objects.get(name="Supplier"))
        self.wrong_role_user = User.objects.create_user(
            username="supplier-link-wrong-role"
        )
        self.supplier = Supplier.objects.create(
            name="Linked Supplier", email="linked@example.test"
        )
        self.url = reverse("supplier-account-links", args=[self.supplier.pk])

    @requires_auth
    def test_rbac_procurement_user_links_and_unlinks_supplier_with_audit(self):
        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            self.url, {"user_id": self.supplier_user.pk, "is_primary": True}
        )
        self.assertEqual(response.status_code, 201, response.data)
        account = SupplierAccount.objects.get(user=self.supplier_user)
        self.assertTrue(account.is_primary)
        self.assertTrue(
            AuditLog.objects.filter(
                module="suppliers",
                action=AuditLog.Action.CREATE,
                object_id=str(account.pk),
            ).exists()
        )

        response = self.client.delete(
            self.url, {"user_id": self.supplier_user.pk}
        )
        self.assertEqual(response.status_code, 204, response.data)
        self.assertFalse(SupplierAccount.objects.filter(pk=account.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                module="suppliers",
                action=AuditLog.Action.DELETE,
                object_id=str(account.pk),
            ).exists()
        )

    @requires_auth
    def test_rbac_link_endpoint_requires_procurement_and_supplier_group(self):
        payload = {"user_id": self.supplier_user.pk}
        self.client.force_authenticate(self.wrong_role_user)
        self.assertEqual(self.client.post(self.url, payload).status_code, 403)

        self.client.force_authenticate(self.procurement)
        response = self.client.post(
            self.url, {"user_id": self.wrong_role_user.pk}
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(
            SupplierAccount.objects.filter(user=self.wrong_role_user).exists()
        )

    def test_rbac_django_supplier_account_admin_rejects_internal_users(self):
        from suppliers.admin import SupplierAccountAdmin

        form = SupplierAccountAdmin.SupplierAccountForm()
        form.cleaned_data = {"user": self.wrong_role_user}
        with self.assertRaises(DjangoValidationError):
            form.clean()


@override_settings(MIDDLEWARE=RBAC_TEST_MIDDLEWARE)
class SupplierApiNoLeakTests(APITestCase):
    def setUp(self):
        self.supplier_user = User.objects.create_user(username="supplier-no-leak")
        self.supplier_user.groups.add(Group.objects.get_or_create(name="Supplier")[0])
        self.supplier = Supplier.objects.create(
            name="No Leak Supplier", email="noleak@example.test"
        )
        SupplierAccount.objects.create(user=self.supplier_user, supplier=self.supplier)

    @requires_auth
    @override_settings(PMS_OPEN_ACCESS=False)
    def test_rbac_supplier_is_denied_every_non_allowlisted_api_permission(self):
        allowlisted = {
            "auth-session",
            "auth-login",
            "auth-logout",
            "greenhill-sso-login",  # Public browser redirect to GreenHill Auth.
            "greenhill-sso-callback",  # Requires a verified staff authorization code.
            "notification-list",
            "notification-read-all",
            "notification-detail",
            "notification-read",
            "notification-open",
            "supplier-solicitation",
            "supplier-solicitation-document",
            "supplier-solicitation-attachment",
            "healthz",  # Public liveness check outside /api/; returns only a status word.
            "healthz-ready",  # Public readiness check outside /api/; returns only a status word.
            "supplier-register",  # Retired public supplier registration endpoint.
            "supplier-register-request-code",  # Public onboarding code request.
            "supplier-register-verify",  # Public onboarding code verification.
            "supplier-invitation-lookup",  # Public lookup requires a valid invitation token.
            "supplier-password-reset-request",  # Public: a code is emailed only to supplier accounts.
            "supplier-password-reset-confirm",  # Public: needs the emailed code.
            "supplier-profile",  # The linked supplier's own profile.
            "supplier-document-list",  # Active and pending linked suppliers may manage own documents.
            "supplier-document-detail",  # Linked suppliers may access their own documents.
            "supplier-document-download",  # Linked suppliers may download their own documents.
            "supplier-rfq-list",  # Active suppliers may list their own invitations.
            "supplier-rfq-detail",  # Active suppliers may view their own invitation.
            "supplier-rfq-clarification-list",  # Active suppliers may ask/read own RFQ clarifications.
            "supplier-rfq-quote",  # Active suppliers may submit their own RFQ quote.
            "supplier-rfq-quote-attachments",  # Active suppliers may attach files to their own quote.
            "supplier-quotation-list",  # Active suppliers may list their own quotations.
            "supplier-quotation-detail",  # Active suppliers may view their own quotation.
            "supplier-quotation-negotiations",  # Active suppliers may negotiate only their own quotation.
            "supplier-quotation-attachment-download",  # Active suppliers may download attachments of their own quotation.
            "supplier-award-list",  # Active suppliers may see their finalized awards and outcomes.
            "supplier-award-detail",  # Active suppliers may see only their own award outcome.
            "supplier-purchase-order-delivery-update-list",  # Active suppliers may read/append own acknowledged PO updates.
            "supplier-purchase-order-list",  # Active supplier may list own dispatched POs.
            "supplier-purchase-order-detail",  # Active supplier may view own dispatched POs.
            "supplier-purchase-order-acknowledge",  # Active supplier may acknowledge own POs.
            "supplier-contract-list",  # Active supplier sees its own approved contracts.
            "supplier-contract-detail",
            "supplier-contract-acknowledge",  # Active supplier may acknowledge own approved contracts.
            "supplier-contract-document",
            "supplier-purchase-order-dispute",  # Active supplier may dispute own POs.
            "supplier-public-tender-claim",  # Active supplier may join an open public tender.
        }
        request_factory = APIRequestFactory()

        def walk(patterns, prefix=""):
            for pattern in patterns:
                path = prefix + str(pattern.pattern)
                if isinstance(pattern, URLResolver):
                    yield from walk(pattern.url_patterns, path)
                elif isinstance(pattern, URLPattern) and "api/" in path:
                    yield pattern, path

        checked = 0
        for pattern, path in walk(get_resolver().url_patterns):
            if pattern.name in allowlisted:
                continue
            resolved_path = re.sub(
                r"<(?:(?P<converter>[^:>]+):)?(?P<name>[^>]+)>",
                lambda match: {
                    "int": "1",
                    "uuid": "00000000-0000-0000-0000-000000000001",
                    "str": "supplier",
                    "slug": "supplier",
                    "path": "supplier",
                    "float": "1.0",
                }.get(match.group("converter"), "1"),
                path.replace("^", ""),
            )
            callback = pattern.callback
            view_class = getattr(callback, "cls", None)
            self.assertIsNotNone(
                view_class,
                f"Unreviewed non-DRF API view: {pattern.name} ({path})",
            )
            path_kwargs = {
                name: converter.to_python(
                    {
                        "IntConverter": "1",
                        "UUIDConverter": "00000000-0000-0000-0000-000000000001",
                        "SlugConverter": "supplier",
                        "StringConverter": "supplier",
                        "PathConverter": "supplier",
                        "FloatConverter": "1.0",
                    }.get(converter.__class__.__name__, "1")
                )
                for name, converter in pattern.pattern.converters.items()
            }
            for name in pattern.pattern.regex.groupindex:
                path_kwargs.setdefault(name, "1")
            for method in ("get", "post", "put", "patch", "delete", "options"):
                if not hasattr(view_class, method):
                    continue
                if method in {"post", "put", "patch", "delete"}:
                    request = getattr(request_factory, method)(
                        f"/{resolved_path.lstrip('/')}", data={}, format="json"
                    )
                else:
                    request = getattr(request_factory, method)(
                        f"/{resolved_path.lstrip('/')}"
                    )
                force_authenticate(request, user=self.supplier_user)
                response = callback(request, **path_kwargs)
                self.assertEqual(
                    response.status_code,
                    403,
                    f"Supplier unexpectedly received {response.status_code} for "
                    f"{method.upper()} {pattern.name} ({path})",
                )
                checked += 1
        self.assertGreater(checked, 0)

    @requires_auth
    def test_rbac_supplier_keeps_session_own_notifications_and_token_routes(self):
        self.client.force_login(self.supplier_user)

        session = self.client.get(reverse("auth-session"))
        self.assertEqual(session.status_code, 200)
        session_payload = session.json()
        self.assertEqual(session_payload["user"]["roles"], ["Supplier"])
        self.assertEqual(
            session_payload["user"]["supplier"],
            {
                "id": self.supplier.pk,
                "name": self.supplier.name,
                "status": self.supplier.status,
            },
        )

        from notifications.models import Notification

        Notification.objects.create(
            recipient=self.supplier_user,
            title="Supplier notice",
            message="This notice belongs to the supplier.",
        )
        self.assertEqual(
            self.client.get(reverse("notification-list")).status_code, 200
        )

        invitation = reverse("supplier-solicitation", args=[uuid4()])
        response = self.client.get(invitation)
        self.assertNotEqual(response.status_code, 403)

        login = self.client.post(
            reverse("auth-login"),
            {"identifier": "unknown-supplier", "password": "invalid"},
            format="json",
        )
        self.assertEqual(login.status_code, 401)
        logout = self.client.post(reverse("auth-logout"), {}, format="json")
        self.assertEqual(logout.status_code, 200)

    @requires_auth
    @override_settings(PMS_OPEN_ACCESS=True)
    def test_rbac_supplier_cannot_use_open_access_supplier_performance_route(self):
        self.client.force_authenticate(self.supplier_user)
        for path in (
            reverse("supplier-performance"),
            reverse("contract-list"),
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 403, f"{path}: {response.status_code}")

    @requires_auth
    def test_rbac_staff_session_has_no_supplier_payload(self):
        staff_user = User.objects.create_user(
            username="supplier-session-staff", is_staff=True
        )
        self.client.force_login(staff_user)
        response = self.client.get(reverse("auth-session"))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["user"]["roles"], [])
        self.assertNotIn("supplier", payload["user"])


@override_settings(MIDDLEWARE=RBAC_TEST_MIDDLEWARE)
class StoreManagerRouteTests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_user(username="store-manager-route-user")
        self.manager.groups.add(Group.objects.get_or_create(name="Store Manager")[0])
        # A department assignment lets requester routes reach validation (P3).
        from departments.models import Department, DepartmentMembership
        DepartmentMembership.objects.create(
            user=self.manager,
            department=Department.objects.create(name="Store Route Department", code="SRD"),
            is_active=True,
        )
        self.client.force_login(self.manager)

    @requires_auth
    @override_settings(PMS_OPEN_ACCESS=False)
    def test_rbac_store_manager_is_denied_every_non_allowlisted_api_method(self):
        allowlisted = {
            "auth-session": ({"get"}, "Users may retrieve their own session."),
            "healthz": ({"get"}, "Public liveness check outside /api/; returns only a status word."),
            "healthz-ready": ({"get"}, "Public readiness check outside /api/; returns only a status word."),
            "my-requisition-list": ({"get", "post", "options"}, "Staff may list and create their own purchase requests."),
            "my-requisition-detail": ({"get", "patch", "options"}, "Requesters may read and edit only their own requests."),
            "my-requisition-submit": ({"post", "options"}, "Requesters may submit only their own drafts."),
            "my-requisition-attachments": ({"get", "post", "options"}, "Requesters may attach files to their own drafts."),
            "my-requisition-attachment-detail": ({"delete", "options"}, "Requesters may remove files from their own drafts."),
            "catalogue-routing-preview": ({"get", "options"}, "Store Managers may preview only their own catalogue draft; other requests 404."),
            "my-catalogue-routing-preview": ({"get", "options"}, "Owner-only catalogue previews are available to every requester."),
            "requisition-tracking": ({"get", "options"}, "Store Managers may track only their own requests; others 404."),
            "requisition-approval-history": ({"get", "options"}, "Store Managers may read history of only their own requests; others 404."),
            "requisition-attachment-file": ({"get", "options"}, "Store Managers may open files of only their own requests; others 404."),
            "requisition-attachment-download": ({"get", "options"}, "Store Managers may download files of only their own requests; others 404."),
            "auth-login": ({"post"}, "Login is available to all users."),
            "auth-logout": ({"post"}, "Users may end their own session."),
            "greenhill-sso-login": ({"get"}, "Staff sign-in starts with a browser redirect."),
            "greenhill-sso-callback": ({"get"}, "Callback requires a verified staff authorization code."),
            "notification-list": (
                {"get", "options"},
                "Notifications are scoped to their recipient.",
            ),
            "notification-read-all": (
                {"post", "options"},
                "Read status changes are scoped to the recipient.",
            ),
            "notification-detail": (
                {"get", "options"},
                "Notification details are scoped to their recipient.",
            ),
            "notification-read": (
                {"post", "options"},
                "Read status changes are scoped to the recipient.",
            ),
            "notification-open": (
                {"post", "options"},
                "Open tracking is scoped to the recipient.",
            ),
            "catalogue-item-list": ({"get"}, "Store Managers may read catalogue items."),
            "catalogue-item-detail": (
                {"get"},
                "Store Managers may read catalogue items.",
            ),
            "frontend-catalogue-list": (
                {"get"},
                "Store Managers may read catalogue items.",
            ),
            "frontend-catalogue-detail": (
                {"get"},
                "Store Managers may read catalogue items.",
            ),
            "frontend-category-list": (
                {"get"},
                "Store Managers may read catalogue categories.",
            ),
            "frontend-category-detail": (
                {"get"},
                "Store Managers may read catalogue categories.",
            ),
            "department-list": ({"get"}, "Store Managers may read departments."),
            "department-detail": ({"get"}, "Store Managers may read departments."),
            "supplier-solicitation": (
                {"get", "post", "options"},
                "Supplier invitation access is token-based and public.",
            ),
            "supplier-solicitation-document": (
                {"get", "options"},
                "Supplier invitation documents are token-based and public.",
            ),
            "supplier-solicitation-attachment": (
                {"get", "options"},
                "Supplier invitation attachments are token-based and public.",
            ),
            "supplier-register": (
                {"post", "options"},
                "Retired supplier registration endpoint is public but returns 410.",
            ),
            "requisition-clarifications": (
                {"get", "post", "options"},
                "Store Managers may ask for clarification on their own requests; others answer 404.",
            ),
            "clarification-detail": (
                {"get", "post", "options"},
                "Store Managers may answer questions sent to them; others answer 404.",
            ),
            "stores-purchase-order-list": ({"get", "options"}, "Store Managers may list eligible purchase orders."),
            "stores-purchase-order-detail": ({"get", "options"}, "Store Managers may inspect dispatched purchase orders."),
            "stores-receipt-list": ({"get", "post", "options"}, "Store Managers may list and create draft receipts."),
            "stores-receipt-discrepancies": ({"get", "post", "options"}, "Store Managers may list and report discrepancies."),
            "stores-discrepancy-photos": ({"post", "options"}, "Store Managers may upload discrepancy photos."),
            "stores-discrepancy-photo-download": ({"get", "options"}, "Store Managers may download discrepancy photos."),
            "stores-discrepancy-resolve": ({"patch", "options"}, "Store Managers may resolve discrepancies."),
            "stores-stock-adjustments": ({"post", "options"}, "Store Managers may record stock adjustments."),
            "stores-consumption-report": ({"get", "options"}, "Store Managers may generate and export stock consumption reports."),
            "stores-stock-list": ({"get", "options"}, "Store Managers may list stock balances."),
            "stores-stock-detail": ({"get", "patch", "options"}, "Store Managers may read balances and set reorder levels."),
            "stores-stock-movements": ({"get", "options"}, "Store Managers may read the stock ledger."),
            "stores-issue-list": ({"get", "post", "options"}, "Store Managers may list issues and issue stock."),
            "stores-issue-detail": ({"get", "options"}, "Store Managers may read issue details."),
            "stores-receipt-score": ({"get", "post", "options"}, "Store Managers may score verified receipts and read their scores."),
            "stores-sage-sync-list": ({"get", "options"}, "Store Managers may list SAGE sync records."),
            "stores-sage-sync-export": ({"get", "options"}, "Store Managers may export SAGE sync payloads."),
            "stores-sage-sync-detail": ({"get", "options"}, "Store Managers may read a SAGE sync payload."),
            "stores-sage-sync-mark-synced": ({"post", "options"}, "Store Managers may mark GRNs entered into SAGE manually."),
            "stores-sage-sync-retry": ({"post", "options"}, "Store Managers may retry SAGE sync."),
            "stores-receipt-verify": ({"post", "options"}, "Store Managers may verify receipt drafts."),
            "stores-receipt-detail": ({"get", "patch", "options"}, "Store Managers may review and edit draft receipts."),
            "supplier-invitation-lookup": (
                {"get", "options"},
                "Invitation lookup is public, with metadata available only to the token holder.",
            ),
            "supplier-register-request-code": (
                {"post", "options"},
                "Supplier onboarding code requests are public.",
            ),
            "supplier-register-verify": (
                {"post", "options"},
                "Supplier onboarding code verification is public.",
            ),
            "supplier-password-reset-request": (
                {"post", "options"},
                "Supplier password reset codes are requested before signing in.",
            ),
            "supplier-password-reset-confirm": (
                {"post", "options"},
                "Supplier password resets need the emailed code, not a session.",
            ),
            "purchase-order-list": (
                {"get"},
                "Store Managers may read purchase orders.",
            ),
            "purchase-order-detail": (
                {"get"},
                "Store Managers may read purchase orders.",
            ),
            "purchase-order-document": (
                {"get", "options"},
                "Store Managers may download orders that were signed and sent to them.",
            ),
            "purchase-order-signature": (
                {"get", "options"},
                "Store Managers may check whether they have a signature saved; only procurement and CFO can set one.",
            ),
            "purchase-order-delivery-update-list": (
                {"get"},
                "Store Managers may read purchase-order delivery updates.",
            ),
        }
        request_factory = APIRequestFactory()

        def walk(patterns, prefix="", namespaces=()):
            for pattern in patterns:
                path = prefix + str(pattern.pattern)
                if isinstance(pattern, URLResolver):
                    nested = (*namespaces, pattern.namespace) if pattern.namespace else namespaces
                    yield from walk(pattern.url_patterns, path, nested)
                elif isinstance(pattern, URLPattern) and "api/" in path:
                    yield pattern, path, namespaces

        checked = 0
        for pattern, path, namespaces in walk(get_resolver().url_patterns):
            callback = pattern.callback
            view_class = getattr(callback, "cls", None)
            allowed = allowlisted.get(pattern.name)
            self.assertTrue(
                view_class is not None or allowed is not None,
                f"Unreviewed non-DRF API view: {pattern.name} ({path})",
            )
            path_kwargs = {
                name: converter.to_python(
                    {
                        "IntConverter": "1",
                        "UUIDConverter": "00000000-0000-0000-0000-000000000001",
                        "SlugConverter": "store-manager",
                        "StringConverter": "store-manager",
                        "PathConverter": "store-manager",
                        "FloatConverter": "1.0",
                    }.get(converter.__class__.__name__, "1")
                )
                for name, converter in pattern.pattern.converters.items()
            }
            for name in pattern.pattern.regex.groupindex:
                path_kwargs.setdefault(name, "1")

            methods = ("get", "post", "put", "patch", "delete", "options")
            for method in methods:
                if view_class is None:
                    if not allowed or method not in allowed[0]:
                        continue
                elif not hasattr(view_class, method):
                    continue

                is_allowed = bool(allowed and method in allowed[0])
                if method in {"post", "put", "patch", "delete"}:
                    request = getattr(request_factory, method)(
                        f"/{path.lstrip('/')}", data={}, format="json"
                    )
                else:
                    request = getattr(request_factory, method)(f"/{path.lstrip('/')}")
                force_authenticate(request, user=self.manager)
                if view_class is None:
                    response = self.client.generic(
                        method.upper(),
                        reverse(":".join((*namespaces, pattern.name)), kwargs=path_kwargs),
                        data=b"{}" if method in {"post", "put", "patch", "delete"} else None,
                        content_type="application/json",
                    )
                else:
                    response = callback(request, **path_kwargs)
                if is_allowed:
                    self.assertNotEqual(
                        response.status_code,
                        403,
                        f"Allowed {method.upper()} {pattern.name} was denied: "
                        f"{response.status_code}. Reason: {allowed[1]}",
                    )
                else:
                    self.assertEqual(
                        response.status_code,
                        403,
                        f"Store Manager unexpectedly received {response.status_code} "
                        f"for {method.upper()} {pattern.name} ({path})",
                    )
                checked += 1
        self.assertGreater(checked, 0)

    @requires_auth
    def test_rbac_store_manager_can_read_allowed_existing_routes(self):
        paths = (
            reverse("catalogue-item-list"),
            reverse("frontend-catalogue-list"),
            reverse("department-list"),
            reverse("notification-list"),
            reverse("auth-session"),
        )
        for path in paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, f"{path}: {response.content!r}")

    @requires_auth
    def test_rbac_store_manager_can_read_purchase_order_list_and_detail(self):
        from requisitions.models import PurchaseOrder, Requisition

        supplier = Supplier.objects.create(
            name="Store Manager Purchase Order Supplier",
            email="po-store-manager@example.test",
        )
        requisition = Requisition.objects.create(
            requester=self.manager,
            title="Store Manager purchase order request",
        )
        order = PurchaseOrder.objects.create(
            requisition=requisition,
            supplier=supplier,
            supplier_name=supplier.name,
            supplier_email=supplier.email,
            requisition_title=requisition.title,
            lines=[],
            total="125.00",
            delivery_address="Main Store",
            terms="Deliver as ordered",
            generated_by=self.manager,
            # Store Managers see orders that were signed and sent to them.
            signing_state="SIGNED",
            delivery_status="SENT",
            dispatched_at=timezone.now(),
            dispatched_by=self.manager,
            distribution_recipient_ids=[self.manager.pk],
        )

        list_response = self.client.get(reverse("purchase-order-list"))
        self.assertEqual(list_response.status_code, 200, list_response.data)
        self.assertEqual(list_response.data["count"], 1)

        detail_response = self.client.get(
            reverse("purchase-order-detail", args=[order.pk])
        )
        self.assertEqual(detail_response.status_code, 200, detail_response.data)
        self.assertEqual(detail_response.data["id"], order.pk)

    @requires_auth
    def test_rbac_store_manager_cannot_read_internal_action_routes(self):
        paths = (
            reverse("solicitation-options"),
            reverse("finance-budget-dashboard"),
            reverse("approvallevel-list"),
            reverse("requisition-lookup", args=["people"]),
            reverse("user-list"),
            reverse("role-list"),
            reverse("configuration-overview"),
            reverse("audit-log-list"),
            reverse("contract-list"),
        )
        for path in paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 403, f"{path}: {response.data}")
