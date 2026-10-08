from rest_framework.permissions import BasePermission


class IsSystemAdmin(BasePermission):
    # Temporary admin check. Replaced with the real role check when auth is built.

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )