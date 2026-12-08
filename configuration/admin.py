from django.contrib import admin

from .models import (
    EscalationRule,
    ProcurementRule,
    SystemSetting,
    WorkflowRoute,
    WorkflowRouteStage,
    FinancialYear,
    FinancialPeriod,
    BudgetAllocation,
    BudgetLine,
    RecordCodeSequence,
    ConfigurationChange,
    RetentionPolicy,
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
        "minimum_evaluation_committee_members",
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
    list_display = (
        "code",
        "name",
        "requisition_type",
        "is_emergency_path",
        "is_exception_path",
        "is_active",
    )
    list_filter = ("requisition_type", "is_emergency_path", "is_exception_path", "is_active")
    search_fields = ("code", "name")
    inlines = [WorkflowRouteStageInline]


@admin.register(WorkflowRouteStage)
class WorkflowRouteStageAdmin(admin.ModelAdmin):
    list_display = (
        "route",
        "order",
        "name",
        "approval_level",
        "is_parallel",
        "is_required",
    )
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


@admin.register(FinancialYear)
class FinancialYearAdmin(admin.ModelAdmin):
    list_display = ("name", "start_date", "end_date", "is_closed")
    search_fields = ("name",)


@admin.register(FinancialPeriod)
class FinancialPeriodAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "code",
        "kind",
        "parent",
        "start_date",
        "end_date",
        "is_closed",
        "status",
    )
    list_filter = ("kind", "is_closed")
    search_fields = ("name", "code")
    readonly_fields = ("created_at", "updated_at")


@admin.register(BudgetAllocation)
class BudgetAllocationAdmin(admin.ModelAdmin):
    list_display = ("cost_center", "financial_year", "amount")
    list_filter = ("financial_year",)
    search_fields = ("cost_center__name", "cost_center__code")


@admin.register(BudgetLine)
class BudgetLineAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "allocation", "amount")
    search_fields = ("code", "name", "gl_code")


@admin.register(RecordCodeSequence)
class RecordCodeSequenceAdmin(admin.ModelAdmin):
    list_display = ("prefix", "value")
    search_fields = ("prefix",)
    readonly_fields = ("prefix", "value")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ConfigurationChange)
class ConfigurationChangeAdmin(admin.ModelAdmin):
    list_display = ("id", "tab", "status", "proposed_by", "reviewed_by", "effective")
    list_filter = ("tab", "status")
    readonly_fields = (
        "tab",
        "record",
        "before",
        "reason",
        "effective",
        "status",
        "proposed_by",
        "reviewed_by",
        "required_reviewers",
        "approvals",
        "review_note",
        "reviewed_at",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RetentionPolicy)
class RetentionPolicyAdmin(admin.ModelAdmin):
    list_display = (
        "record_type",
        "retention_years",
        "is_active",
        "created_by",
        "updated_by",
        "updated_at",
    )
    list_filter = ("is_active",)
    search_fields = ("record_type", "description")
    readonly_fields = (
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )
