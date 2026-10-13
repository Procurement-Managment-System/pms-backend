from django.contrib import admin

from .models import ReportRun


@admin.register(ReportRun)
class ReportRunAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "report_type", "status", "record_count", "generated_by", "generated_at")
    list_filter = ("report_type", "status", "generated_at")
    search_fields = ("title", "generated_by__username")
    readonly_fields = ("report_type", "title", "status", "filters", "columns", "results", "record_count", "is_truncated", "generated_by", "generated_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
