from django.contrib import admin

from .models import (
    Requisition,
    RequisitionItem,
    SpecificationDelegation,
    RequisitionReview,
    FinanceBudgetValidation,
    RequisitionAttachment,
    PurchaseOrder,
    Solicitation,
    SolicitationInvitation,
    SupplierQuote,
    SingleSourcePurchase,
    RequisitionPayment,
    BidEvaluation,
    ConflictOfInterestDeclaration,
    ExternalApprovalLink,
)


class ReadOnlyAdminMixin:
    """Prevent direct admin changes to workflow and historical records."""

    def get_readonly_fields(self, request, obj=None):
        excluded = set(self.exclude or ())
        return tuple(
            field.name
            for field in self.model._meta.fields
            if field.name not in excluded
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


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


@admin.register(RequisitionItem)
class RequisitionItemAdmin(admin.ModelAdmin):
    list_display = (
        "requisition",
        "catalogue_item",
        "custom_name",
        "unit",
        "quantity",
        "estimated_unit_cost",
    )
    search_fields = ("custom_name", "requisition__title")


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


@admin.register(RequisitionReview)
class RequisitionReviewAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "reviewer",
        "level",
        "decision",
        "created_at",
    )
    list_filter = ("decision", "created_at")
    search_fields = ("requisition__title", "reviewer__username")


@admin.register(FinanceBudgetValidation)
class FinanceBudgetValidationAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "financial_year",
        "requested_amount",
        "available_amount",
        "is_sufficient",
        "validated_by",
        "validated_at",
    )
    list_filter = ("is_sufficient", "validated_at")
    search_fields = ("requisition__title", "message")


@admin.register(RequisitionAttachment)
class RequisitionAttachmentAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "original_name",
        "uploaded_by",
        "uploaded_at",
        "verification_status",
        "reviewed_by",
        "reviewed_at",
    )
    list_filter = ("verification_status", "uploaded_at")
    search_fields = ("original_name", "requisition__title")
    exclude = ("file",)


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "reference",
        "requisition",
        "supplier_name",
        "total",
        "currency",
        "delivery_status",
        "generated_at",
    )
    list_filter = ("delivery_status", "generated_at")
    search_fields = ("supplier_name", "requisition__title")


@admin.register(Solicitation)
class SolicitationAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "kind",
        "status",
        "closing_at",
        "created_by",
        "created_at",
    )
    list_filter = ("kind", "status", "closing_at")
    search_fields = ("requisition__title", "instructions")


@admin.register(SolicitationInvitation)
class SolicitationInvitationAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "solicitation",
        "supplier",
        "email",
        "delivery_status",
        "delivery_attempts",
        "sent_at",
    )
    list_filter = ("delivery_status",)
    search_fields = ("email", "solicitation__requisition__title")
    exclude = ("token",)


@admin.register(SupplierQuote)
class SupplierQuoteAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "invitation",
        "amount",
        "currency",
        "submitted_at",
    )
    list_filter = ("submitted_at",)
    search_fields = ("invitation__email",)


@admin.register(SingleSourcePurchase)
class SingleSourcePurchaseAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "supplier",
        "recorded_by",
        "recorded_at",
    )
    search_fields = ("requisition__title", "justification")


@admin.register(RequisitionPayment)
class RequisitionPaymentAdmin(admin.ModelAdmin):
    list_display = (
        "procurement_reference",
        "supplier_name",
        "amount",
        "currency",
        "payment_date",
        "confirmed_by",
    )
    list_filter = ("payment_method", "payment_date")
    search_fields = ("transaction_reference", "supplier_name")
    exclude = ("evidence",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BidEvaluation)
class BidEvaluationAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "evaluated_by",
        "evaluation_date",
        "score",
        "recommendation",
    )
    list_filter = ("recommendation", "evaluation_date")
    search_fields = ("requisition__title", "evaluated_by__username")


@admin.register(ConflictOfInterestDeclaration)
class ConflictOfInterestDeclarationAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "declared_by",
        "declaration_date",
        "status",
        "recused_at",
    )
    list_filter = ("status", "declaration_date")
    search_fields = ("requisition__title", "declared_by__username")


@admin.register(ExternalApprovalLink)
class ExternalApprovalLinkAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "requisition",
        "approver_email",
        "approver_name",
        "expires_at",
        "is_used",
        "decision",
        "created_at",
    )
    list_filter = ("is_used", "decision", "created_at")
    search_fields = (
        "approver_email",
        "approver_name",
        "requisition__title",
    )
    exclude = ("token",)