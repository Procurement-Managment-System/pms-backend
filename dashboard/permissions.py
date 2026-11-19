from core.permissions import (
    CanAccessFinance as CanViewFinanceBudget,
    IsSystemAdmin as CoreIsSystemAdmin,
)


class IsSystemAdmin(CoreIsSystemAdmin):
    pass

class CanViewWorkspace(IsSystemAdmin):
    """Temporary workspace access; role mutation retains the admin check."""

    def has_permission(self, request, view):
        return super().has_permission(request, view)
