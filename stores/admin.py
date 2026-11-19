from django.contrib import admin

from .models import GoodsReceipt, GoodsReceiptLine


class GoodsReceiptLineInline(admin.TabularInline):
    model = GoodsReceiptLine
    extra = 0
    can_delete = False
    readonly_fields = [field.name for field in GoodsReceiptLine._meta.fields]

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(GoodsReceipt)
class GoodsReceiptAdmin(admin.ModelAdmin):
    list_display = ("number", "purchase_order", "delivery_type", "status", "received_at")
    list_filter = ("status", "delivery_type")
    search_fields = ("number", "purchase_order__supplier_name")
    readonly_fields = [field.name for field in GoodsReceipt._meta.fields]
    inlines = [GoodsReceiptLineInline]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
