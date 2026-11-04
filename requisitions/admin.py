from django.contrib import admin

from .models import Requisition, RequisitionPayment, SpecificationDelegation


@admin.register(Requisition)
class RequisitionAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "request_type",
        "status",
        "is_emergency",
        "is_legal_hold",
        "archived_at",
        "requester",
        "submitted_at",
        "updated_at",
    )
    list_filter = (
        "status",
        "request_type",
        "is_emergency",
        "is_legal_hold",
    )
    readonly_fields = ("archived_at", "archived_by", "archive_reason")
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


@admin.register(RequisitionPayment)
class RequisitionPaymentAdmin(admin.ModelAdmin):
    list_display = ("procurement_reference", "supplier_name", "amount", "currency", "payment_date", "confirmed_by")
    list_filter = ("payment_method", "payment_date")
    search_fields = ("transaction_reference", "supplier_name")
    # Confirmations go through the audited API; receipts have no public admin link.
    exclude = ("evidence",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
