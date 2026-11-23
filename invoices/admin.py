from django.contrib import admin

from .models import SupplierInvoice


@admin.register(SupplierInvoice)
class SupplierInvoiceAdmin(admin.ModelAdmin):
    list_display = ("number", "invoice_number", "purchase_order", "status", "match_status")
    list_filter = ("status", "match_status")
    search_fields = ("number", "invoice_number")
    exclude = ("document",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
