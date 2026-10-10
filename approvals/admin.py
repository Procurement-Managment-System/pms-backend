from django.contrib import admin

from .models import ApprovalLevel, ApprovalRule, Delegation


@admin.register(ApprovalLevel)
class ApprovalLevelAdmin(admin.ModelAdmin):
    list_display = ("order", "name", "role", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "role")
    ordering = ("order",)


@admin.register(ApprovalRule)
class ApprovalRuleAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "level",
        "procurement_method",
        "min_amount",
        "max_amount",
        "required_approvals",
        "is_active",
    )
    list_filter = ("procurement_method", "is_active")
    search_fields = ("name",)


@admin.register(Delegation)
class DelegationAdmin(admin.ModelAdmin):
    list_display = ("delegator", "delegate", "scope", "start_date", "end_date", "is_active")
    list_filter = ("is_active",)
    search_fields = ("delegator__username", "delegate__username", "scope")
