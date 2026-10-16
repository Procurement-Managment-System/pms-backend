from django.contrib import admin

from .models import Requisition


@admin.register(Requisition)
class RequisitionAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "request_type",
        "status",
        "is_emergency",
        "requester",
        "submitted_at",
        "updated_at",
    )
    list_filter = ("status", "request_type", "is_emergency")
    search_fields = ("title", "emergency_justification", "requester__username")
