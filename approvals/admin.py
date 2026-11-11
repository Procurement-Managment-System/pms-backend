from django.contrib import admin

from .models import ApprovalLevel, ApprovalRule, Delegation


@admin.register(ApprovalLevel)
class ApprovalLevelAdmin(admin.ModelAdmin):
    list_display = (
        "order",
        "name",
        "role",
        "approval_limit",
        "is_active",
        "updated_at",
    )
    list_filter = ("is_active", "role")
    search_fields = ("name", "role", "description")
    ordering = ("order",)
    readonly_fields = ("created_at", "updated_at")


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
    list_filter = ("procurement_method", "is_active", "level")
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Delegation)
class DelegationAdmin(admin.ModelAdmin):
    list_display = (
        "delegator",
        "delegate",
        "scope",
        "start_date",
        "end_date",
        "is_active",
    )
    list_filter = ("is_active", "start_date", "end_date")
    search_fields = (
        "delegator__username",
        "delegate__username",
        "scope",
        "reason",
    )
    readonly_fields = ("created_at", "updated_at")
