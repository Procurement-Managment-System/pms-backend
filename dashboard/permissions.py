from rest_framework.permissions import BasePermission


class IsSystemAdmin(BasePermission):
    # Temporary admin check. Replaced with the real role check when auth is built.

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )

class CanViewWorkspace(IsSystemAdmin):
    """Temporary workspace access; role mutation retains the admin check."""

    def has_permission(self, request, view):
        from django.conf import settings
        return settings.PMS_OPEN_ACCESS or super().has_permission(request, view)


class CanViewFinanceBudget(BasePermission):
    """Budget data requires an active Finance account or administrator."""

    message = "Finance access is required."

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user and user.is_authenticated and user.is_active
            and (user.is_staff or user.is_superuser or user.groups.filter(
                name__iregex=r"^(finance|finance officer|cfo|chief financial officer)$"
            ).exists())
        )
