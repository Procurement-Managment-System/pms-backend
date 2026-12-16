from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.exceptions import NotFound
from django.conf import settings

from shared_auth.grants import (
    AUDIT_PERMISSION,
    CFO_PERMISSION,
    CONTRACT_PERMISSION,
    FINANCE_PERMISSION,
    PROCUREMENT_MANAGER_PERMISSION,
    REQUEST_PERMISSION,
    STORE_PERMISSION,
    SYSTEM_ADMIN_PERMISSION,
    has_pms_permission,
)
from core.workspace import INTERNAL_AUDITOR, STORE_MANAGER, SYSTEM_ADMIN, working_in, working_outside


FINANCE_ROLE_PATTERN = r"^(finance|finance officer|cfo|chief financial officer)$"
CFO_ROLE_PATTERN = r"^(cfo|chief financial officer)$"
BOARD_ROLE_PATTERN = r"^board([ _-]members?)?$"
PROCUREMENT_ROLE_PATTERN = r"^(procurement|procurement officer|procurement manager)$"
CONTRACT_OFFICER_ROLE_PATTERN = r"^(contract officer|contracts officer|contract manager)$"
AUDITOR_ROLE_PATTERN = r"^(auditor|internal auditor)$"


def _is_active_internal(user):
    return bool(user and user.is_authenticated and user.is_active)


def holds_auditor_role(user):
    """Whether ``user`` holds an auditor role, whatever workspace they work in."""
    if settings.PMS_SSO_ENABLED:
        return _is_active_internal(user) and has_pms_permission(user, AUDIT_PERMISSION)
    return bool(
        _is_active_internal(user)
        and user.groups.filter(name__iregex=AUDITOR_ROLE_PATTERN).exists()
    )


def is_auditor(user):
    """Whether ``user`` acts as an auditor in this request.

    Someone who also holds another workspace and works in it is not treated as
    an auditor there (see ``core.workspace``).
    """
    return holds_auditor_role(user) and not working_outside(user, INTERNAL_AUDITOR)


def holds_store_manager_role(user):
    """Whether ``user`` is in the Store Manager group, whatever workspace they work in."""
    return bool(
        user
        and user.is_authenticated
        and user.groups.filter(name__iexact="Store Manager").exists()
    )


def is_store_manager(user):
    """Whether ``user`` acts as a Store Manager in this request (see ``core.workspace``)."""
    return holds_store_manager_role(user) and not working_outside(user, STORE_MANAGER)


def is_cfo(user):
    if settings.PMS_SSO_ENABLED:
        return _is_active_internal(user) and has_pms_permission(user, CFO_PERMISSION)
    return bool(
        _is_active_internal(user)
        and user.groups.filter(name__iregex=CFO_ROLE_PATTERN).exists()
    )


def is_board_member(user):
    return bool(
        _is_active_internal(user)
        and user.groups.filter(name__iregex=BOARD_ROLE_PATTERN).exists()
    )


def is_contract_officer(user):
    if settings.PMS_SSO_ENABLED:
        return _is_active_internal(user) and has_pms_permission(user, CONTRACT_PERMISSION)
    return bool(
        _is_active_internal(user)
        and user.groups.filter(name__iregex=CONTRACT_OFFICER_ROLE_PATTERN).exists()
    )


def is_department_head(user):
    from departments.models import Department

    return _is_active_internal(user) and Department.objects.filter(head=user).exists()


def acts_as_admin(user):
    """Staff and superusers, or a System Administrator working in that workspace.

    For checks that read the local account flags. With SSO, ``is_staff`` mirrors
    the Auth administrator grant and the workspace requires that same grant.
    """
    return bool(
        _is_active_internal(user)
        and (user.is_staff or user.is_superuser or working_in(user, SYSTEM_ADMIN))
    )


def is_admin(user):
    if settings.PMS_SSO_ENABLED:
        return bool(
            user and user.is_authenticated and user.is_active
            and has_pms_permission(user, SYSTEM_ADMIN_PERMISSION)
        )
    return acts_as_admin(user)


class CanAccessProcurement(BasePermission):
    """Require an active procurement/administrator account; auditors get read-only access."""

    message = "Procurement access is required."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_active):
            return False
        if not IsInternalUser().has_permission(request, view) or not IsNotStoreManager().has_permission(request, view):
            return False
        if is_auditor(user):
            return request.method in SAFE_METHODS
        if settings.PMS_SSO_ENABLED:
            return (
                has_pms_permission(user, PROCUREMENT_MANAGER_PERMISSION)
                or is_admin(user)
            )
        return bool(acts_as_admin(user) or user.groups.filter(
            name__iregex=PROCUREMENT_ROLE_PATTERN
        ).exists())


class CanAccessProcurementOrCFOReadOnly(BasePermission):
    """Procurement access, with CFO access limited to read-only review."""

    message = "Procurement or CFO review access is required."

    def has_permission(self, request, view):
        if CanAccessProcurement().has_permission(request, view):
            return True
        user = request.user
        return bool(
            request.method in SAFE_METHODS
            and is_cfo(user)
            and IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
        )


class CanManageSupplierAwards(BasePermission):
    """Allow procurement staff and CFOs to complete supplier award sign-off."""

    message = "Procurement or CFO award access is required."

    def has_permission(self, request, view):
        if CanAccessProcurement().has_permission(request, view):
            return True
        user = request.user
        return bool(
            is_cfo(user)
            and IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
            and not is_auditor(user)
        )


class IsActiveUser(BasePermission):
    message = "An active authenticated account is required."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_active)


class IsInternalUser(BasePermission):
    """Require authentication and reject supplier users and linked supplier accounts."""

    message = "Internal user access is required."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.groups.filter(name__iexact="Supplier").exists():
            return False
        if not user.pk:
            return True
        from suppliers.models import SupplierAccount

        return not SupplierAccount.objects.filter(user_id=user.pk).exists()


class IsNotAuditor(BasePermission):
    """Auditors have read-only oversight and cannot perform business actions."""

    message = "Auditors have read-only access."

    def has_permission(self, request, view):
        return not is_auditor(getattr(request, "user", None))


class IsNotSupplier(BasePermission):
    """Reject supplier identities while preserving explicitly public endpoints."""

    message = "Supplier users cannot access this endpoint."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return True
        if user.groups.filter(name__iexact="Supplier").exists():
            return False
        if not user.pk:
            return True
        from suppliers.models import SupplierAccount

        return not SupplierAccount.objects.filter(user_id=user.pk).exists()


class IsNotStoreManager(BasePermission):
    message = "This endpoint is not available to Store Manager users."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and not is_store_manager(user)
        )


class IsSupplier(BasePermission):
    message = "An active Supplier account is required."

    def has_permission(self, request, view):
        user = request.user
        if (
            not user
            or not user.is_authenticated
            or not user.is_active
            or not user.groups.filter(name__iexact="Supplier").exists()
        ):
            return False

        from suppliers.services import get_supplier_for_user

        supplier = get_supplier_for_user(user)
        if supplier is None:
            return False
        request.supplier = supplier
        return True


class IsActiveSupplier(IsSupplier):
    message = "The supplier account is not active."

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        supplier = request.supplier
        if supplier.status != "ACTIVE":
            self.message = f"Supplier access is unavailable while status is {supplier.status}."
            return False
        return True


class IsStoreManager(BasePermission):
    message = "Store Manager access is required."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if not IsInternalUser().has_permission(request, view):
            return False
        if settings.PMS_SSO_ENABLED:
            return has_pms_permission(user, STORE_PERMISSION)
        return bool(
            acts_as_admin(user)
            or is_store_manager(user)
        )


class IsSystemAdmin(BasePermission):
    """Allow administrators (see ``acts_as_admin``); auditors get read-only oversight access."""

    message = "System administrator access is required."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and IsInternalUser().has_permission(request, view) and IsNotStoreManager().has_permission(request, view)):
            return False
        if is_auditor(user):
            return request.method in SAFE_METHODS
        if settings.PMS_SSO_ENABLED:
            return has_pms_permission(user, SYSTEM_ADMIN_PERMISSION)
        return acts_as_admin(user)


class IsStrictSystemAdmin(BasePermission):
    """Require an active administrator (see ``acts_as_admin``), even in open-access mode."""

    message = "System administrator access is required."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
            and IsNotAuditor().has_permission(request, view)
            and (
                has_pms_permission(user, SYSTEM_ADMIN_PERMISSION)
                if settings.PMS_SSO_ENABLED
                else acts_as_admin(user)
            )
        )


class IsAdminOrReadOnly(BasePermission):
    """Any authenticated internal user except Store Managers may read.

    This is the interim RBAC check for configuration endpoints. It will be
    extended to use the organisation role model once ``accounts`` is built.
    """

    message = "Administrator access is required to change configuration."

    def has_permission(self, request, view):
        user = request.user
        if not (
            user
            and user.is_authenticated
            and IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
        ):
            return False
        if request.method in SAFE_METHODS:
            return True
        if settings.PMS_SSO_ENABLED:
            return has_pms_permission(user, SYSTEM_ADMIN_PERMISSION)
        return acts_as_admin(user)


class IsStoreManagerReadOnly(BasePermission):
    """Allow internal users to read; only non-Store-Manager admins may write."""

    message = "Administrator access is required to change this resource."

    def has_permission(self, request, view):
        user = request.user
        if not (
            user
            and user.is_authenticated
            and IsInternalUser().has_permission(request, view)
        ):
            return False
        if (
            request.method == "OPTIONS"
            and is_store_manager(user)
        ):
            return False
        if request.method in SAFE_METHODS:
            return True
        return IsSystemAdmin().has_permission(request, view)


class CanAccessFinance(BasePermission):
    """Finance/admin access; auditors get read-only oversight access."""

    message = "Finance access is required."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_active):
            return False
        if not IsInternalUser().has_permission(request, view) or not IsNotStoreManager().has_permission(request, view):
            return False
        if is_auditor(user):
            return request.method in SAFE_METHODS
        if settings.PMS_SSO_ENABLED:
            return has_pms_permission(user, FINANCE_PERMISSION) or is_admin(user)
        return bool(acts_as_admin(user) or user.groups.filter(
            name__iregex=FINANCE_ROLE_PATTERN
        ).exists())


class CanAccessAudit(BasePermission):
    """Read-only Auditor or administrator oversight access."""

    message = "Auditor access is required."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user and user.is_authenticated and user.is_active
            and IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
            and (is_admin(user) or is_auditor(user))
        )


class IsRequester(BasePermission):
    """Any active staff member may raise and track their own purchase requests.

    Allows exactly the users ``IsInternalUser`` allows, which includes Store
    Managers; suppliers and linked supplier accounts stay denied. Views keep
    their own owner and visibility scoping.
    """

    message = "Internal staff access is required."

    def has_permission(self, request, view):
        user = request.user
        if settings.PMS_SSO_ENABLED and not has_pms_permission(user, REQUEST_PERMISSION):
            return False
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and IsInternalUser().has_permission(request, view)
        )


def _is_store_manager(user):
    return is_store_manager(user)


class StoreManagerOwnRequisitionOnly(BasePermission):
    """On shared requisition routes a Store Manager reaches only their own requests.

    Other requests answer 404, like a request that is not visible.
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not _is_store_manager(user):
            return True
        pk = view.kwargs.get("pk")
        if pk is None:
            return False
        from requisitions.models import Requisition

        if Requisition.objects.filter(pk=pk, requester=user).exists():
            return True
        raise NotFound("Not found.")


class StoreManagerRequesterLookupsOnly(BasePermission):
    """Store Managers get only the lookups the purchase request form needs."""

    message = "This lookup is not available to Store Manager users."
    STORE_MANAGER_KINDS = frozenset({"requester", "schools", "departments", "cost-centers"})

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not _is_store_manager(user):
            return True
        return view.kwargs.get("kind") in self.STORE_MANAGER_KINDS


class IsBudgetHolder(BasePermission):
    """An active internal user in the Budget Holder group (not a Store Manager)."""

    message = "Budget Holder access is required."

    def has_permission(self, request, view):
        from requisitions.services import is_budget_holder

        return bool(
            IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
            and is_budget_holder(request.user)
        )


class AuditorReadOnly(BasePermission):
    """Allow auditors to view, but never mutate business records."""

    message = "Auditors have read-only access."

    def has_permission(self, request, view):
        if is_auditor(getattr(request, "user", None)) and request.method not in SAFE_METHODS:
            return False
        return True


class ReadOnlyForAuditor(BasePermission):
    """Grant Auditor safe-method access on views that otherwise restrict by role."""

    message = "Auditor access is required."

    def has_permission(self, request, view):
        return request.method in SAFE_METHODS and CanAccessAudit().has_permission(request, view)
