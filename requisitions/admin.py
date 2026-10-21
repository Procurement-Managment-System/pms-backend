from django.contrib import admin

from .models import Requisition, SpecificationDelegation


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


@admin.register(SpecificationDelegation)
class SpecificationDelegationAdmin(admin.ModelAdmin):
    list_display = (
        "requisition",
        "delegated_by",
        "delegated_to",
        "status",
        "created_at",
        "updated_at",
    )
    list_filter = ("status",)
    search_fields = (
        "requisition__title",
        "delegated_by__username",
        "delegated_to__username",
    )
