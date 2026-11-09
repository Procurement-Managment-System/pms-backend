from django.conf import settings
from rest_framework.permissions import SAFE_METHODS, BasePermission


FINANCE_ROLE_PATTERN = r"^(finance|finance officer|cfo|chief financial officer)$"
PROCUREMENT_ROLE_PATTERN = r"^(procurement|procurement officer|procurement manager)$"


class CanAccessProcurement(BasePermission):
    """Allow interim open-access reads; require procurement/admin for processing."""

    message = "Procurement access is required."

    def has_permission(self, request, view):
        if settings.PMS_OPEN_ACCESS and request.method in SAFE_METHODS:
            return True
        user = request.user
        return bool(
            user and user.is_authenticated and user.is_active
            and (user.is_staff or user.is_superuser or user.groups.filter(
                name__iregex=PROCUREMENT_ROLE_PATTERN
            ).exists())
        )


class IsActiveUser(BasePermission):
    message = "An active authenticated account is required."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_active)


class IsSystemAdmin(BasePermission):
    """Allow only authenticated staff/superusers."""

    message = "System administrator access is required."

    def has_permission(self, request, view):
        if settings.PMS_OPEN_ACCESS:
            return True
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (user.is_staff or user.is_superuser)
        )


class IsStrictSystemAdmin(BasePermission):
    """Require an active staff or superuser account, even in open-access mode."""

    message = "System administrator access is required."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.is_active
            and (user.is_staff or user.is_superuser)
        )


class IsAdminOrReadOnly(BasePermission):
    """Any authenticated user may read; only admins may write.

    This is the interim RBAC check for configuration endpoints. It will be
    extended to use the organisation role model once ``accounts`` is built.
    """

    message = "Administrator access is required to change configuration."

    def has_permission(self, request, view):
        if settings.PMS_OPEN_ACCESS:
            return True
        user = request.user
        if not (user and user.is_authenticated):
            return False
        if request.method in SAFE_METHODS:
            return True
        return bool(user.is_staff or user.is_superuser)


class CanAccessFinance(BasePermission):
    """Financial records require an active Finance account or administrator."""

    message = "Finance access is required."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user and user.is_authenticated and user.is_active
            and (user.is_staff or user.is_superuser or user.groups.filter(
                name__iregex=FINANCE_ROLE_PATTERN
            ).exists())
        )
