from django.contrib import admin

from .models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
)


@admin.register(SystemSetting)
class SystemSettingAdmin(admin.ModelAdmin):
    list_display = ("key", "label", "group", "value_type", "is_editable", "is_secret")
    list_filter = ("group", "value_type", "is_editable", "is_secret")
    search_fields = ("key", "label", "description")


@admin.register(ProcurementRule)
class ProcurementRuleAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "procurement_method",
        "min_amount",
        "max_amount",
        "requires_rfq",
        "requires_board_approval",
        "is_active",
    )
    list_filter = ("procurement_method", "is_active", "currency")
    search_fields = ("code", "name", "description")


class WorkflowRouteStageInline(admin.TabularInline):
    model = WorkflowRouteStage
    extra = 0
    ordering = ("order",)


@admin.register(WorkflowRoute)
class WorkflowRouteAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "requisition_type", "is_emergency_path", "is_active")
    list_filter = ("requisition_type", "is_emergency_path", "is_active")
    search_fields = ("code", "name")
    inlines = [WorkflowRouteStageInline]


@admin.register(WorkflowRouteStage)
class WorkflowRouteStageAdmin(admin.ModelAdmin):
    list_display = ("route", "order", "name", "approval_level", "is_parallel", "is_required")
    list_filter = ("route", "is_parallel", "is_required")
    ordering = ("route", "order")


@admin.register(EscalationRule)
class EscalationRuleAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "route",
        "approval_level",
        "escalate_after_hours",
        "escalate_to_role",
        "is_active",
    )
    list_filter = ("is_active", "route")
    search_fields = ("name", "escalate_to_role")
