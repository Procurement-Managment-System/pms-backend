import hashlib
import re
from decimal import Decimal
from drf_spectacular.types import OpenApiTypes
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer, inline_serializer

from audit.models import AuditLog
from .work_activity import WorkActivityListSerializer, serialized_activity
from configuration.services import organisation_today
from core.payment_evidence import validate_evidence_file
from suppliers.models import Supplier
from .models import Solicitation, SolicitationInvitation, SupplierQuote, SupplierQuoteLine, SupplierQuoteAttachment, SolicitationClarification, SupplierQuoteStatusChange, SupplierQuoteNegotiation, Award
from .models import PurchaseOrder
from .budget import request_budget
from .services import can_approve_requisition, get_approvers, is_budget_holder_level, is_department_head_level, next_level, payment_summary, exception_authorization_valid, excluded_approver_ids, within_approval_limit
from .services import approval_stages, current_approval_levels, pending_approval_levels
from .models import FinanceBudgetValidation, Requisition, RequisitionItem, RequisitionPayment, SingleSourcePurchase, SpecificationDelegation, RequisitionReview, RequisitionAttachment, BidEvaluation, ConflictOfInterestDeclaration, ExternalApprovalLink

User = get_user_model()


class PurchaseOrderPriceSerializer(serializers.Serializer):
    requisition_item = serializers.IntegerField(min_value=1)
    unit_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))


class PurchaseOrderSerializer(serializers.ModelSerializer):
    reference = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    delivery_status = serializers.CharField(read_only=True)
    requires_cfo_signature = serializers.SerializerMethodField()
    latest_delivery_update = serializers.DictField(read_only=True)
    line_prices = PurchaseOrderPriceSerializer(many=True, required=False, write_only=True)
    priced_items_only = serializers.BooleanField(required=False, write_only=True)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "reference", "status", "receiving_status", "requisition", "supplier", "quote", "supplier_name", "supplier_email",
            "supplier_address", "requisition_title", "department_name", "lines", "line_prices", "priced_items_only", "total", "currency",
            "delivery_address", "expected_delivery_date", "terms", "generated_by", "generated_at",
            "delivery_status", "delivery_attempts", "last_error", "dispatched_at", "dispatched_by",
            "signing_state", "signed_by", "signed_at", "distribution_recipient_ids", "requires_cfo_signature",
            "latest_delivery_update",
        ]
        read_only_fields = [
            "id", "receiving_status", "supplier_name", "supplier_email", "supplier_address", "requisition_title", "department_name",
            "lines", "total", "currency", "generated_by", "generated_at", "delivery_status", "delivery_attempts",
            "last_error", "dispatched_at", "dispatched_by",
            "signing_state", "signed_by", "signed_at", "distribution_recipient_ids",
        ]
        extra_kwargs = {
            "requisition": {"validators": []}, "quote": {"validators": []},
            "delivery_address": {"required": False}, "terms": {"required": False},
            "expected_delivery_date": {"required": False, "allow_null": True},
        }

    def get_requires_cfo_signature(self, obj):
        return bool(obj.award_id)


class PurchaseOrderUpdateSerializer(serializers.Serializer):
    supplier = serializers.PrimaryKeyRelatedField(queryset=Supplier.objects.all(), required=False)
    line_prices = PurchaseOrderPriceSerializer(many=True, required=False)
    delivery_address = serializers.CharField(required=False, allow_blank=False)
    expected_delivery_date = serializers.DateField(required=False, allow_null=True)
    terms = serializers.CharField(required=False, allow_blank=False)

class StoreManagerPurchaseOrderSerializer(serializers.ModelSerializer):
    reference = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    latest_delivery_update = serializers.DictField(read_only=True)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "reference", "status", "receiving_status", "requisition_title", "department_name",
            "lines", "total", "currency", "delivery_address", "expected_delivery_date",
            "terms", "dispatched_at", "acknowledged_at", "acknowledged_by",
            "acknowledgement_note", "disputed_at", "dispute_reason",
            "latest_delivery_update",
        ]
        read_only_fields = fields


class SupplierPurchaseOrderSerializer(serializers.ModelSerializer):
    reference = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    latest_delivery_update = serializers.DictField(read_only=True)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "reference", "status", "receiving_status", "lines", "total", "currency",
            "delivery_address", "expected_delivery_date", "terms",
            "acknowledged_at", "acknowledgement_note", "disputed_at", "dispute_reason",
            "latest_delivery_update",
        ]
        read_only_fields = fields


class PurchaseOrderAcknowledgeSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class PurchaseOrderDisputeSerializer(serializers.Serializer):
    reason = serializers.CharField(required=True, allow_blank=False, trim_whitespace=True, max_length=2000)


class PurchaseOrderDeliveryUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        from requisitions.models import PurchaseOrderDeliveryUpdate
        model = PurchaseOrderDeliveryUpdate
        fields = [
            "id", "status", "expected_date", "actual_date",
            "carrier_or_reference", "delay_reason", "note", "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def validate(self, attrs):
        if attrs.get("status") == "DELAYED" and not attrs.get("delay_reason", "").strip():
            raise serializers.ValidationError({"delay_reason": "A delay reason is required."})
        return attrs


class SolicitationInvitationSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)

    class Meta:
        model = SolicitationInvitation
        fields = ["id", "supplier", "supplier_name", "email", "delivery_status", "delivery_attempts", "last_error", "sent_at"]
        read_only_fields = fields


class SolicitationSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source="get_kind_display", read_only=True)
    requisition_title = serializers.CharField(source="requisition.title", read_only=True)
    effective_status = serializers.CharField(read_only=True)
    invitations = SolicitationInvitationSerializer(many=True, read_only=True)
    can_close_early = serializers.SerializerMethodField()
    requisitions = serializers.ListField(child=serializers.PrimaryKeyRelatedField(queryset=Requisition.objects.all()), write_only=True, required=False, allow_empty=False)
    requisition_ids = serializers.SerializerMethodField()
    reference = serializers.CharField(read_only=True)
    document = serializers.SerializerMethodField()
    shared_attachment_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False)
    public_link = serializers.SerializerMethodField()
    has_responses = serializers.BooleanField(read_only=True)
    committee_assigned = serializers.BooleanField(read_only=True)

    class Meta:
        model = Solicitation
        fields = ["id", "reference", "title", "requisition", "requisitions", "requisition_ids", "requisition_title", "prepared_quotation", "kind", "kind_display", "invitation_mode", "procurement_rule", "instructions", "opening_at", "closing_at", "document", "shared_attachment_ids", "status", "effective_status", "created_by", "created_at", "published_by", "published_at", "invitations", "public_link", "has_responses", "committee_assigned", "can_close_early"]
        read_only_fields = ["id", "status", "created_by", "created_at", "published_by", "published_at", "procurement_rule"]
        extra_kwargs = {field: {"required": False} for field in ("kind", "invitation_mode")}
        extra_kwargs["requisition"] = {"validators": [], "required": False}

    def get_requisition_ids(self, obj) -> list[int]:
        from .sourcing import solicitation_requests
        return [r.pk for r in solicitation_requests(obj)]

    def get_public_link(self, obj) -> str | None:
        if (
            obj.invitation_mode != Solicitation.InvitationMode.OPEN
            or obj.kind not in Solicitation.public_invitation_kinds()
            or obj.status != Solicitation.Status.PUBLISHED
        ):
            return None
        from django.conf import settings
        from urllib.parse import quote
        from suppliers.public_tender import tender_token
        return f"{settings.FRONTEND_URL.rstrip('/')}?supplierOnboarding={quote(tender_token(obj), safe='')}"

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_document(self, obj):
        from .sourcing_documents import document_data
        return document_data(obj)

    def validate(self, attrs):
        if self.instance and "prepared_quotation" in attrs and attrs["prepared_quotation"] != self.instance.prepared_quotation:
            raise serializers.ValidationError({"prepared_quotation": "The prepared quotation cannot be changed."})
        if self.instance and "requisition" in attrs and attrs["requisition"].pk != self.instance.requisition_id:
            raise serializers.ValidationError({"requisition": "The requisition cannot be changed."})
        if not self.instance and not attrs.get("requisitions") and not attrs.get("requisition"):
            raise serializers.ValidationError({"requisitions": "Select at least one approved request."})
        if attrs.get("requisitions") and attrs.get("requisition") and attrs["requisition"] != attrs["requisitions"][0]:
            raise serializers.ValidationError({"requisitions": "The first request must match the primary request."})
        return attrs


    def get_can_close_early(self, obj) -> bool:
        from .sourcing import early_close_blocker

        return early_close_blocker(obj) is None

class SolicitationPublishSerializer(serializers.Serializer):
    suppliers = serializers.PrimaryKeyRelatedField(queryset=Supplier.objects.all(), many=True, allow_empty=True, default=list)
    invitation_mode = serializers.ChoiceField(choices=Solicitation.InvitationMode.choices, required=False)


class SupplierQuoteLineSerializer(serializers.Serializer):
    line_key = serializers.CharField(max_length=100)
    quantity = serializers.IntegerField(min_value=1)
    unit_price = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    line_total = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)


class SupplierQuoteAttachmentSerializer(serializers.ModelSerializer):
    """Quote attachment for Procurement, downloaded through the sealed-response route."""

    download_url = serializers.SerializerMethodField()

    class Meta:
        from requisitions.models import SupplierQuoteAttachment
        model = SupplierQuoteAttachment
        fields = ["id", "original_name", "uploaded_at", "download_url"]
        read_only_fields = fields

    def get_download_url(self, obj) -> str:
        return reverse("solicitation-quote-attachment-download", kwargs={
            "pk": obj.quote.invitation.solicitation_id, "quote_id": obj.quote_id, "attachment_id": obj.pk,
        })


class SupplierPortalQuoteAttachmentSerializer(SupplierQuoteAttachmentSerializer):
    """Quote attachment for its own supplier."""

    def get_download_url(self, obj) -> str:
        return reverse("supplier-quotation-attachment-download", kwargs={"quotation_id": obj.quote_id, "attachment_id": obj.pk})


class SupplierQuoteAttachmentUploadSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupplierQuoteAttachment
        fields = ["id", "file", "original_name", "uploaded_at"]
        read_only_fields = ["id", "original_name", "uploaded_at"]

    def validate_file(self, value):
        if not value.name.lower().endswith(ALLOWED_ATTACHMENT_EXTENSIONS):
            raise serializers.ValidationError("This file type is not allowed.")
        if value.size > MAX_ATTACHMENT_SIZE:
            raise serializers.ValidationError("Files can be at most 5 MB.")
        return value


class SupplierQuoteSerializer(serializers.ModelSerializer):
    lines = SupplierQuoteLineSerializer(many=True, required=False)
    amount = serializers.DecimalField(
        max_digits=18,
        decimal_places=2,
        required=False,
        min_value=Decimal("0.01"),
    )
    supplier_name = serializers.CharField(source="invitation.supplier.name", read_only=True)

    class Meta:
        model = SupplierQuote
        fields = [
            "id", "supplier_name", "amount", "original_amount", "original_lines", "currency", "response", "submitted_at",
            "valid_until", "delivery_days", "delivery_date", "delivery_terms",
            "payment_terms", "notes", "status", "reference", "lines",
        ]
        read_only_fields = ["id", "original_amount", "original_lines", "currency", "submitted_at", "status", "reference", "supplier_name"]

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Quote amount must be positive.")
        return value


class SolicitationQuoteSerializer(SupplierQuoteSerializer):
    """A supplier response as Procurement reviews it, with its attachments."""

    attachments = SupplierQuoteAttachmentSerializer(many=True, read_only=True)
    negotiations = serializers.SerializerMethodField()

    def get_negotiations(self, obj):
        return SupplierQuoteNegotiationSerializer(obj.negotiations.select_related("created_by"), many=True).data

    class Meta(SupplierQuoteSerializer.Meta):
        fields = SupplierQuoteSerializer.Meta.fields + ["attachments", "negotiations"]
        read_only_fields = SupplierQuoteSerializer.Meta.fields + ["attachments"]


class SupplierQuoteStatusChangeSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupplierQuoteStatusChange
        fields = ["id", "from_status", "to_status", "changed_at", "changed_by", "note"]
        read_only_fields = fields


class SupplierQuoteNegotiationSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = SupplierQuoteNegotiation
        fields = ["id", "actor", "action", "amount", "lines", "message", "actor_name", "created_at"]
        read_only_fields = fields

    def get_actor_name(self, obj):
        return obj.created_by.get_full_name() if obj.created_by else ""


class SupplierQuoteNegotiationInputSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["OFFER", "ACCEPTED", "DECLINED"])
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"), required=False)
    lines = SupplierQuoteLineSerializer(many=True, required=False)
    message = serializers.CharField(max_length=5000, allow_blank=True, required=False)


class SupplierQuotationSerializer(serializers.ModelSerializer):
    solicitation_title = serializers.CharField(source="invitation.solicitation.title", read_only=True)
    solicitation_reference = serializers.CharField(source="invitation.solicitation.reference", read_only=True)
    solicitation_closing_at = serializers.DateTimeField(source="invitation.solicitation.closing_at", read_only=True)
    solicitation_opening_at = serializers.DateTimeField(source="invitation.solicitation.opening_at", read_only=True, allow_null=True)
    solicitation_effective_status = serializers.CharField(source="invitation.solicitation.effective_status", read_only=True)
    solicitation_responses_open = serializers.SerializerMethodField()
    status_history = SupplierQuoteStatusChangeSerializer(source="status_changes", many=True, read_only=True)
    attachments = SupplierPortalQuoteAttachmentSerializer(many=True, read_only=True)
    lines = SupplierQuoteLineSerializer(many=True, read_only=True)
    negotiations = SupplierQuoteNegotiationSerializer(many=True, read_only=True)

    class Meta:
        model = SupplierQuote
        fields = [
            "id", "reference", "solicitation_title", "solicitation_reference", "solicitation_closing_at",
            "solicitation_opening_at", "solicitation_effective_status", "solicitation_responses_open", "amount", "original_amount", "original_lines", "submitted_at",
            "status", "status_history", "valid_until", "delivery_days", "delivery_date",
            "delivery_terms", "payment_terms", "notes", "attachments", "lines", "negotiations",
        ]
        read_only_fields = fields

    def get_solicitation_responses_open(self, obj):
        solicitation = obj.invitation.solicitation
        return solicitation.effective_status == "CLOSED" and (
            solicitation.opening_at is None or solicitation.opening_at <= timezone.now()
        )


class AwardCreateSerializer(serializers.Serializer):
    winning_quote = serializers.PrimaryKeyRelatedField(queryset=SupplierQuote.objects.all())
    bid_evaluation = serializers.PrimaryKeyRelatedField(
        queryset=BidEvaluation.objects.all(),
        required=False,
        allow_null=True,
    )
    justification = serializers.CharField(max_length=2000, allow_blank=False, trim_whitespace=True)


class AwardSerializer(serializers.ModelSerializer):
    source = serializers.CharField(source="bid_evaluation.source", read_only=True, allow_null=True)
    member_count = serializers.IntegerField(source="bid_evaluation.member_count", read_only=True, allow_null=True)
    winning_quote_reference = serializers.CharField(source="winning_quote.reference", read_only=True)
    finalized_by_name = serializers.CharField(source="finalized_by.get_full_name", read_only=True, allow_null=True)
    budget_revision_decided_by_name = serializers.CharField(
        source="budget_revision_decided_by.get_full_name", read_only=True, allow_null=True)
    approved_amount = serializers.SerializerMethodField()
    requisition_title = serializers.CharField(source="requisition.title", read_only=True)
    supplier_name = serializers.CharField(source="winning_quote.invitation.supplier.name", read_only=True)
    award_amount = serializers.DecimalField(source="winning_quote.amount", max_digits=14, decimal_places=2, read_only=True)

    next_document = serializers.SerializerMethodField()

    def get_next_document(self, obj):
        """PURCHASE_ORDER or CONTRACT; BOTH for an older mixed award (contract and order)."""
        if obj.next_document:
            return obj.next_document
        from .orders import default_document
        return default_document(obj.requisition) or "BOTH"

    def get_approved_amount(self, obj):
        from .award_budget import base_approved_amount
        return str(base_approved_amount(obj.requisition))

    class Meta:
        model = Award
        fields = [
            "id", "reference", "solicitation", "requisition", "winning_quote",
            "winning_quote_reference", "bid_evaluation", "source", "member_count", "justification",
            "awarded_by", "awarded_at", "status", "finalized_at", "finalized_by", "finalized_by_name",
            "budget_revision_status", "budget_revision_amount", "budget_revision_note",
            "budget_revision_decided_by", "budget_revision_decided_by_name", "budget_revision_decided_at",
            "approved_amount", "requisition_title", "supplier_name", "award_amount", "next_document",
        ]
        read_only_fields = fields


class SolicitationClarificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = SolicitationClarification
        fields = [
            "id", "question", "asked_at", "answer", "answered_at",
            "published_at", "shared_with_all_invitees",
        ]
        read_only_fields = [
            "id", "asked_at", "answer", "answered_at", "published_at",
        ]


class SolicitationClarificationQuestionSerializer(serializers.Serializer):
    question = serializers.CharField(max_length=2000, allow_blank=False, trim_whitespace=True)


class SolicitationClarificationResponseSerializer(serializers.Serializer):
    answer = serializers.CharField(max_length=2000, allow_blank=False, trim_whitespace=True)
    shared_with_all_invitees = serializers.BooleanField(required=False, default=False)


class SupplierRFQSerializer(serializers.Serializer):
    invitation_id = serializers.IntegerField()
    reference = serializers.CharField()
    title = serializers.CharField()
    kind = serializers.CharField()
    closing_at = serializers.DateTimeField()
    effective_status = serializers.CharField()
    quote_status = serializers.CharField(allow_null=True)
    items = serializers.ListField()
    lots = serializers.ListField()
    attachments = serializers.ListField()


class SolicitationItemSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    details = serializers.SerializerMethodField()

    class Meta:
        model = RequisitionItem
        fields = ["name", "details", "quantity", "unit"]

    def get_name(self, obj) -> str:
        return obj.catalogue_item.name if obj.catalogue_item_id else obj.custom_name

    def get_details(self, obj) -> str:
        return obj.catalogue_item.description if obj.catalogue_item_id else obj.custom_details


class SupplierSolicitationSerializer(serializers.ModelSerializer):
    title = serializers.SerializerMethodField()
    technical_specifications = serializers.SerializerMethodField()
    items = serializers.SerializerMethodField()
    lots = serializers.SerializerMethodField()
    reference = serializers.CharField(read_only=True)
    effective_status = serializers.CharField(read_only=True)

    class Meta:
        model = Solicitation
        fields = ["id", "reference", "kind", "title", "instructions", "technical_specifications", "items", "lots", "opening_at", "closing_at", "effective_status"]

    def get_title(self, obj) -> str:
        from .sourcing_documents import document_data
        return document_data(obj)["title"]

    def get_technical_specifications(self, obj) -> str:
        return "\n\n".join(lot["specifications"] for lot in self.get_lots(obj) if lot["specifications"])

    @extend_schema_field(inline_serializer(
        name="SupplierSolicitationLot",
        many=True,
        fields={
            "number": serializers.IntegerField(),
            "requisition_id": serializers.IntegerField(),
            "reference": serializers.CharField(),
            "title": serializers.CharField(),
            "department": serializers.CharField(),
            "specifications": serializers.CharField(),
            "scope": serializers.CharField(),
            "items": SolicitationItemSerializer(many=True),
            "attachments": inline_serializer(
                name="SupplierSolicitationLotAttachment",
                many=True,
                fields={"id": serializers.IntegerField(), "name": serializers.CharField()},
            ),
        },
    ))
    def get_lots(self, obj):
        from .sourcing_documents import document_data
        return document_data(obj)["lots"]

    @extend_schema_field(SolicitationItemSerializer(many=True))
    def get_items(self, obj):
        return [item for lot in self.get_lots(obj) for item in lot["items"]]


class SingleSourcePurchaseSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    requisition_title = serializers.CharField(source="requisition.title", read_only=True)
    procurement_method = serializers.CharField(default="single_source", read_only=True)

    class Meta:
        model = SingleSourcePurchase
        fields = [
            "id", "requisition", "requisition_title", "supplier", "supplier_name",
            "justification", "procurement_method", "recorded_by", "recorded_at",
        ]
        read_only_fields = ["id", "recorded_by", "recorded_at"]
        # The service checks uniqueness while holding the requisition lock.
        extra_kwargs = {"requisition": {"validators": []}}

    def validate_justification(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("A single-source justification is required.")
        return value


def _pending_approvers(requisition):
    if requisition.status != Requisition.Status.SUBMITTED or requisition.current_level is None:
        return []
    approvers = {}
    for level in pending_approval_levels(requisition):
        users = get_approvers(level, requisition)
        if not users:
            from shared_auth.grants import SYSTEM_ADMIN_PERMISSION, users_with_permission

            users = users_with_permission(SYSTEM_ADMIN_PERMISSION).exclude(pk__in=excluded_approver_ids(level, requisition)).order_by("id")
        approvers.update({user.pk: user for user in users})
    return [
        {
            "id": approver.pk,
            "name": approver.get_full_name().strip() or approver.get_username(),
        }
        for approver in approvers.values()
    ]


class PendingApproverSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class RequisitionItemSerializer(serializers.ModelSerializer):
    purpose = serializers.CharField(required=False, allow_blank=True, max_length=10000)
    catalogue_item_name = serializers.CharField(
        source="catalogue_item.name", read_only=True, default=None
    )
    catalogue_item_code = serializers.CharField(
        source="catalogue_item.code", read_only=True, default=None
    )
    item_name = serializers.SerializerMethodField()
    # A non-catalogue item has no catalogue item: it carries its own name,
    # details and unit instead.
    custom_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )
    custom_details = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    unit = serializers.CharField(
        max_length=50, required=False, allow_blank=True, allow_null=True
    )

    class Meta:
        model = RequisitionItem
        fields = [
            "id",
            "catalogue_item",
            "catalogue_item_name",
            "catalogue_item_code",
            "item_type",
            "purpose", "requested_classification", "procurement_class",
            "reviewer_category", "reviewer_department", "approval_group", "review_task",
            "item_name",
            "custom_name",
            "custom_details",
            "unit",
            "quantity",
            "estimated_unit_cost",
            "notes",
        ]
        extra_kwargs = {"notes": {"allow_null": True}}
        read_only_fields = ["procurement_class", "reviewer_category", "reviewer_department", "approval_group", "review_task"]

    @extend_schema_field(OpenApiTypes.STR)
    def get_item_name(self, obj):
        return obj.display_name

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.estimated_unit_cost is None and instance.catalogue_item_id:
            from .budget_ledger import matching_budget_items
            plan = matching_budget_items(instance.requisition).get(instance.pk)
            if plan is not None:
                data['estimated_unit_cost'] = str(plan.unit_cost)
            elif instance.catalogue_item.unit_price is not None:
                # Until submission records it, show the catalogue item's price.
                data['estimated_unit_cost'] = str(instance.catalogue_item.unit_price)
        return data

    def validate_catalogue_item(self, item):
        from catalogue.services import published_items
        if item is not None and not published_items().filter(pk=item.pk).exists():
            raise serializers.ValidationError("Choose an active catalogue item approved by Finance.")
        return item

    def validate_quantity(self, value):
        if value < 1:
            raise serializers.ValidationError("Quantity must be at least 1.")
        return value

    def validate_estimated_unit_cost(self, value):
        # Pricing is optional when a requester submits a requisition.
        if value is not None and value <= 0:
            raise serializers.ValidationError(
                "Estimated cost must be greater than zero."
            )
        return value

    def validate(self, attrs):
        # The optional text fields may arrive as null; store them as empty text.
        catalogue_item = attrs.get('catalogue_item')
        if catalogue_item and catalogue_item.unit:
            attrs['unit'] = catalogue_item.unit
        for field in ("custom_name", "custom_details", "unit", "notes"):
            if field in attrs and attrs[field] is None:
                attrs[field] = ""
        for field in ("custom_name", "unit"):
            if field in attrs:
                attrs[field] = attrs[field].strip()

        # Every line is a catalogue item or a non-catalogue item with a name.
        if attrs.get("catalogue_item") is None and not attrs.get("custom_name"):
            raise serializers.ValidationError(
                {
                    "custom_name": (
                        "Choose a catalogue item or enter a name for the item."
                    )
                }
            )
        return attrs


class ProcurementPaymentTotalsSerializer(serializers.Serializer):
    approved_amount = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    paid_amount = serializers.DecimalField(max_digits=18, decimal_places=2)
    outstanding_amount = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)


@extend_schema_field(OpenApiTypes.STR)
class RequestSchoolField(serializers.Field):
    def to_representation(self, value):
        return value.name

    def to_internal_value(self, value):
        from departments.models import School
        if value in ('', None):
            return None
        if not isinstance(value, str):
            raise serializers.ValidationError('Select your assigned school.')
        school = School.objects.filter(name__iexact=value.strip(), is_active=True, activation_pending=False).first()
        if not school:
            raise serializers.ValidationError('Your school is unavailable. Contact your administrator.')
        return school


PRICE_FIELDS = ("estimated_unit_cost", "line_total", "estimated_total", "budget_reserved_amount", "total")


def hide_prices(data):
    """UAT 22 Dec: reviewers check specifications only, so they get no prices."""
    for field in PRICE_FIELDS:
        if field in data:
            data[field] = None
    for item in data.get("items") or []:
        for field in PRICE_FIELDS:
            if field in item:
                item[field] = None
    data["prices_hidden"] = True
    return data


class RequisitionSerializer(serializers.ModelSerializer):
    """Serializer for a requisition in any state.

    While a requisition is a draft (DH-003) partial data is allowed: only the
    title is needed to save one, and the department, the request type and the
    items can be completed before it is submitted. Submitting enforces them.
    """

    work_activity = serializers.SerializerMethodField()

    def get_work_activity(self, obj) -> list[dict]:
        return serialized_activity(self, obj)

    shop_name = serializers.CharField(source="shop.name", read_only=True, default=None)
    section_name = serializers.CharField(source="section.name", read_only=True, default=None)
    physical_campus_name = serializers.CharField(source="school.physical_campus.name", read_only=True, default=None)
    campus = RequestSchoolField(source='school', required=False, allow_null=True)
    single_source_purchase = SingleSourcePurchaseSerializer(read_only=True, default=None)
    attachments = serializers.SerializerMethodField()
    procurement_method = serializers.SerializerMethodField()
    procurement_rule = serializers.SerializerMethodField()
    sourcing_status = serializers.SerializerMethodField()
    purchase_order_award = serializers.SerializerMethodField()
    contract_award = serializers.SerializerMethodField()
    estimated_total = serializers.SerializerMethodField()

    @extend_schema_field(OpenApiTypes.DECIMAL)
    def get_estimated_total(self, obj):
        from .budget_ledger import matching_budget_items

        items = list(obj.items.all())
        if not items:
            return None
        plans = matching_budget_items(obj, items) if any(item.estimated_unit_cost is None for item in items) else {}
        total = Decimal("0")
        for item in items:
            plan = plans.get(item.pk)
            price = item.estimated_unit_cost if item.estimated_unit_cost is not None else (plan.unit_cost if plan else None)
            if price is None:
                return None
            total += price * item.quantity
        return total

    @extend_schema_field({"type": "array", "items": {"$ref": "#/components/schemas/RequisitionAttachment"}})
    def get_attachments(self, obj):
        attachments = obj.catalogue_parent.attachments.all() if obj.catalogue_parent_id else obj.attachments.all()
        return RequisitionAttachmentSerializer(attachments, many=True, context=self.context).data

    def _sourcing_document(self, obj):
        from .orders import purchase_order_solicitation

        return purchase_order_solicitation(obj)

    def get_procurement_method(self, obj) -> str | None:
        document = self._sourcing_document(obj)
        return document.kind.lower() if document else ("single_source" if getattr(obj, "single_source_purchase", None) else None)

    def get_procurement_rule(self, obj) -> int | None:
        document = self._sourcing_document(obj)
        return document.procurement_rule_id if document else None

    def get_sourcing_status(self, obj) -> str:
        document = self._sourcing_document(obj)
        return document.effective_status if document else ("COMPLETED" if getattr(obj, "single_source_purchase", None) else "NOT_ASSIGNED")

    def get_contract_award(self, obj):
        from .orders import finalized_purchase_order_award

        if (
            obj.status != Requisition.Status.APPROVED or obj.is_archived
            or hasattr(obj, "service_contract")
        ):
            return None
        document = self._sourcing_document(obj)
        if document:
            award = finalized_purchase_order_award(document)
            if award and award.next_document != Award.NextDocument.PURCHASE_ORDER and (
                award.next_document == Award.NextDocument.CONTRACT or obj.request_type in ("services", "mixed")
            ):
                return {
                    **({"next_document": award.next_document} if award.next_document else {}),
                    "award_id": award.pk,
                    "winning_quote_id": award.winning_quote_id,
                    "supplier_id": award.winning_quote.invitation.supplier_id,
                    "supplier_name": award.winning_quote.invitation.supplier.name,
                    "method": document.kind,
                    "method_display": document.get_kind_display(),
                }
        else:
            decision = getattr(obj, "single_source_purchase", None)
            if decision and obj.request_type in ("services", "mixed"):
                return {
                    "supplier_id": decision.supplier_id,
                    "supplier_name": decision.supplier.name,
                    "method": "SINGLE_SOURCE",
                    "method_display": "Single source",
                }
        return None

    def get_purchase_order_award(self, obj):
        """Identify a finalized award accepted by the existing order workflow."""
        from .orders import (
            awarded_line_prices, finalized_purchase_order_award, purchase_order_items,
            uses_requisition_quote_subtotal,
        )

        if (
            obj.status != Requisition.Status.APPROVED or obj.is_archived
            or not obj.request_type
        ):
            return None
        document = self._sourcing_document(obj)
        if hasattr(obj, "purchase_order"):
            return None
        award = finalized_purchase_order_award(document)
        if award is None or award.next_document == Award.NextDocument.CONTRACT:
            return None
        all_items = list(obj.items.select_related("catalogue_item"))
        items = purchase_order_items(obj, all_items)
        award_prices = awarded_line_prices(obj, document, award.winning_quote, all_items)
        prices = {item.pk: award_prices[item.pk] for item in items if item.pk in award_prices}
        details = {
            "award_id": award.pk,
            **({"next_document": award.next_document} if award.next_document else {}),
            "award_reference": award.reference,
            "approved_by": award.finalized_by_id,
            "approved_by_name": (
                award.finalized_by.get_full_name() or award.finalized_by.get_username()
                if award.finalized_by_id else "CFO approval recorded"
            ),
            "approved_at": award.finalized_at,
            "solicitation_id": document.pk,
            "winning_quote_id": award.winning_quote_id,
            "supplier_id": award.winning_quote.invitation.supplier_id,
            "supplier_name": award.winning_quote.invitation.supplier.name,
            "line_prices": {item_id: str(price) for item_id, price in prices.items()},
        }
        if uses_requisition_quote_subtotal(obj, document):
            if not prices:
                return None
            details["requisition_quote_amount"] = str(sum(prices[item.pk] * item.quantity for item in items))
        return details

    workflow_route_is_exception = serializers.BooleanField(source="workflow_route.is_exception_path", read_only=True, default=False)
    exception_authorization_valid = serializers.SerializerMethodField()
    payment_status_display = serializers.CharField(source="get_payment_status_display", read_only=True)
    payment_totals = serializers.SerializerMethodField()
    items = RequisitionItemSerializer(many=True, required=False)
    requester = serializers.PrimaryKeyRelatedField(read_only=True)
    requester_name = serializers.SerializerMethodField()
    cost_centre = serializers.SerializerMethodField()
    budget_line_name = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    selected_category = serializers.CharField(required=False, allow_blank=True, max_length=150)
    catalogue_workflow = serializers.SerializerMethodField()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.routing_mode == 'catalogue':
            from .catalogue_workflow_api import sees_prices
            user = getattr(self.context.get('request'), 'user', None)
            if not sees_prices(instance, user):
                hide_prices(data)
        return data

    current_holder = serializers.SerializerMethodField()

    def get_current_holder(self, obj):
        """Who has the request now and what they must do next (UAT 22 Dec)."""
        if isinstance(self.parent, serializers.ListSerializer):
            return None  # Lists stay fast; the detail and the catalogue queue carry it.
        from .holder import current_holder
        return current_holder(obj)

    def get_catalogue_workflow(self, obj):
        if obj.routing_mode != 'catalogue':
            return None
        from .catalogue_workflow_api import workflow_data
        return workflow_data(obj, getattr(self.context.get('request'), 'user', None))

    @extend_schema_field(OpenApiTypes.STR)
    def get_requester_name(self, obj):
        return obj.requester.get_full_name().strip() or obj.requester.get_username()

    @extend_schema_field(OpenApiTypes.STR)
    def get_category(self, obj):
        # Category is not stored on the requisition: derive it from its items.
        from catalogue.availability import categories_for, request_pairs
        rows = list(obj.items.all())
        ids = {row.catalogue_item_id for row in rows if row.catalogue_item_id}
        if not ids:
            return 'Other' if rows else ''
        visible = categories_for(request_pairs(obj.department, obj.school))
        names = set(visible.filter(Q(catalogue_items__id__in=ids) | Q(items__id__in=ids)).values_list('name', flat=True))
        if any(row.catalogue_item_id is None for row in rows):
            names.add('Other')
        return ', '.join(sorted(names))

    def _matched_budget_lines(self, obj):
        # Show the centres for items with unambiguous scoped budget matches.
        if hasattr(obj, "_display_budget_lines"):
            return obj._display_budget_lines
        obj._display_budget_lines = []
        items = list(obj.items.all())
        if not obj.school_id or not obj.department_id or not items:
            return obj._display_budget_lines
        from .budget_ledger import matching_budget_items
        obj._display_budget_lines = [plan.line for plan in matching_budget_items(obj, items).values()]
        return obj._display_budget_lines

    @extend_schema_field(OpenApiTypes.STR)
    def get_cost_centre(self, obj):
        return ", ".join(sorted({line.allocation.cost_center.name for line in self._matched_budget_lines(obj)}))

    @extend_schema_field(OpenApiTypes.STR)
    def get_budget_line_name(self, obj):
        return ", ".join(sorted({line.name for line in self._matched_budget_lines(obj)}))
    # default=None: a draft saved without a department returns null here
    # instead of leaving the field out of the response.
    department_name = serializers.CharField(
        source="department.name", read_only=True, default=None
    )
    request_type_display = serializers.CharField(
        source="get_request_type_display", read_only=True
    )
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    current_level_name = serializers.CharField(
        source="current_level.name", read_only=True, default=None
    )
    pending_approvers = serializers.SerializerMethodField()
    can_review = serializers.SerializerMethodField()
    workflow_route_name = serializers.CharField(
        source="workflow_route.name", read_only=True, default=None
    )
    is_archived = serializers.BooleanField(read_only=True)

    class Meta:
        model = Requisition
        list_serializer_class = WorkActivityListSerializer
        fields = [
            "id",
            "work_activity",
            "requester",
            "requester_name",
            "cost_centre",
            "budget_line_name",
            "category",
            "selected_category",
            "school", "routing_mode", "catalogue_revision", "catalogue_parent", "catalogue_workflow", "current_holder",
            "title",
            "justification",
            "department",
            "department_name",
            "section",
            "section_name",
            "classification",
            "shop",
            "shop_name",
            "physical_campus_name",
            "campus",
            "request_type",
            "request_type_display",
            "required_date",
            "status",
            "status_display",
            "is_emergency",
            "emergency_justification",
            "current_level",
            "current_level_name",
            "pending_approvers",
            "can_review",
            "budget_reserved_amount",
            "estimated_total",
            "payment_status",
            "payment_status_display",
            "payment_totals",
            "single_source_purchase",
            "attachments", "procurement_method", "procurement_rule", "sourcing_status", "purchase_order_award", "contract_award",
            "workflow_route",
            "workflow_route_name",
            "workflow_route_is_exception", "exception_authorized_by", "exception_authorized_at",
            "exception_reason", "exception_authorized_amount", "exception_authorization_valid",
            "budget_exception_requested_at", "budget_exception_reason",
            "items",
            "technical_specifications",
            "return_reason",
            "returned_at",
            "rejection_reason",
            "rejected_at",
            "submitted_at",
            "is_legal_hold",
            "legal_hold_reason",
            "archived_at",
            "archive_reason",
            "is_archived",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "requester",
            "catalogue_revision", "catalogue_parent",
            "status",
            "current_level",
            "workflow_route",
            "exception_authorized_by", "exception_authorized_at", "exception_reason", "exception_authorized_amount",
            "budget_exception_requested_at", "budget_exception_reason",
            "budget_reserved_amount",
            "payment_status",
            # Only the assigned delegate may change the specifications, via
            # the dedicated technical specification endpoint (REQ-06).
            "technical_specifications",
            # Set by the Department Head when the request is returned for
            # revision (DH-006); the requester reads it, never writes it.
            "return_reason",
            "returned_at",
            # Set when the request is rejected (DH-007); read only as well.
            "rejection_reason",
            "rejected_at",
            "submitted_at",
            "is_legal_hold",
            "legal_hold_reason",
            "archived_at",
            "archive_reason",
            "is_archived",
            "created_at",
            "updated_at",
        ]
        # "department" needs no entry here: the model field is null=True,
        # blank=True, so the ModelSerializer makes it optional and nullable.
        extra_kwargs = {
            "request_type": {"required": False, "allow_blank": True},
        }

    @extend_schema_field(ProcurementPaymentTotalsSerializer)
    def get_payment_totals(self, obj):
        return ProcurementPaymentTotalsSerializer(payment_summary(obj)).data

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_exception_authorization_valid(self, obj):
        return exception_authorization_valid(obj)

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Title cannot be blank.")
        return title

    @extend_schema_field(PendingApproverSerializer(many=True))
    def get_pending_approvers(self, obj):
        return _pending_approvers(obj)

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_review(self, obj):
        request = self.context.get("request")
        return can_approve_requisition(getattr(request, "user", None), obj)

    def _validate_catalogue_department(self, attrs, school, department):
        """A catalogue request names a department only for a non-academic school request.

        It must be one of the requester's departments at that school; any
        other request keeps none.
        """
        shop = attrs.get('shop', getattr(self.instance, 'shop', None))
        classification = attrs.get('classification', getattr(self.instance, 'classification', ''))
        applies = bool(school) and not shop and classification == 'non_academic'
        if not applies:
            if attrs.get('department') is not None:
                raise serializers.ValidationError({'department': 'Choose a department only for a non-academic school request.'})
            attrs['department'] = None
            return
        if department is None:
            attrs['department'] = None
            return
        from departments.catalogue_requester import requester_departments
        request = self.context.get('request')
        requester = self.instance.requester if self.instance else getattr(request, 'user', None)
        if department.pk not in {entry.pk for entry in requester_departments(requester, school)}:
            raise serializers.ValidationError({'department': 'Choose one of your departments at this school.'})
        attrs['department'] = department

    def validate(self, attrs):
        # Emergency requests must explain why.
        mode = attrs.get('routing_mode', getattr(self.instance, 'routing_mode', 'legacy'))
        if self.instance and mode != self.instance.routing_mode:
            raise serializers.ValidationError({'routing_mode': 'Create a new request to change its workflow version.'})
        # Shop requests are always Shop services: they carry no academic class.
        if attrs.get('shop', getattr(self.instance, 'shop', None)):
            attrs['classification'] = ''
        school = attrs.get('school', getattr(self.instance, 'school', None))
        department = attrs.get('department', getattr(self.instance, 'department', None))
        if mode == 'catalogue':
            self._validate_catalogue_department(attrs, school, department)
            department = attrs['department']
        elif school and department:
            matches = (department.campuses.filter(pk=school.pk).exists() if department.campuses.exists()
                       else department.campus == school.name)
            if not matches:
                raise serializers.ValidationError({'campus': 'Choose a school assigned to this department.'})
        is_emergency = attrs.get(
            "is_emergency", getattr(self.instance, "is_emergency", False)
        )
        justification = attrs.get(
            "emergency_justification",
            getattr(self.instance, "emergency_justification", ""),
        )
        if is_emergency and not (justification or "").strip():
            raise serializers.ValidationError(
                {
                    "emergency_justification": (
                        "A justification is required for an emergency request."
                    )
                }
            )
        attrs["emergency_justification"] = (justification or "").strip()

        # Goods requisitions take goods items, services take services items.
        # A draft saved without a request type is exempt until the type is set.
        if "request_type" in attrs:
            request_type = attrs["request_type"]
        else:
            request_type = self.instance.request_type if self.instance else None
        if "items" in attrs:
            items = attrs["items"]
        elif self.instance is not None and any(field in attrs for field in ('request_type', 'department', 'school')):
            # The type is changing while the basket stays: the items already
            # on the requisition still have to match it.
            retype_custom_items = (
                request_type != self.instance.request_type
                and request_type != Requisition.RequestType.MIXED
            )
            items = [
                {
                    "catalogue_item": item.catalogue_item,
                    "item_type": request_type if retype_custom_items and not item.catalogue_item_id else item.item_type,
                }
                for item in self.instance.items.all()
            ]
        else:
            items = []
        from catalogue.availability import items_for, request_pairs
        from catalogue.services import published_items
        item_ids = [entry['catalogue_item'].pk for entry in items if entry.get('catalogue_item')]
        allowed_ids = set(items_for(published_items().filter(pk__in=item_ids), request_pairs(department, school)).values_list('pk', flat=True)) if item_ids else set()
        if mode != 'catalogue' and any(pk not in allowed_ids for pk in item_ids):
            raise serializers.ValidationError({'items': 'An item is not available for your school and department.'})
        if items or "items" in attrs or "request_type" in attrs:
            from .services import requisition_item_type_error

            message = requisition_item_type_error(
                request_type, [(item.get("item_type"), item.get("catalogue_item")) for item in items],
            )
            if message:
                raise serializers.ValidationError({"items": message})
        for item in attrs.get("items", []):
            if not item.get("item_type"):
                catalogue_item = item.get("catalogue_item")
                item["item_type"] = (
                    catalogue_item.type if catalogue_item else request_type or ""
                )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        # A draft can be saved without items; submitting still requires them.
        items = validated_data.pop("items", [])
        requisition = Requisition.objects.create(**validated_data)
        RequisitionItem.objects.bulk_create(
            [RequisitionItem(requisition=requisition, **item) for item in items]
        )
        return requisition

    @transaction.atomic
    def update(self, instance, validated_data):
        items = validated_data.pop("items", None)
        previous_request_type = instance.request_type
        instance = super().update(instance, validated_data)
        if items is not None:
            instance.items.all().delete()
            RequisitionItem.objects.bulk_create(
                [
                    RequisitionItem(requisition=instance, **item)
                    for item in items
                ]
            )
        elif instance.request_type != previous_request_type and instance.request_type != Requisition.RequestType.MIXED:
            instance.items.filter(catalogue_item__isnull=True).update(item_type=instance.request_type)
        return instance


class RequisitionPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = RequisitionSerializer(many=True)


class RequisitionApproveSerializer(serializers.Serializer):
    """Optional comment retained in the approval review and audit history."""

    comment = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=True,
        max_length=2000,
    )
    
class RequisitionRejectSerializer(serializers.Serializer):
    """Required explanation retained in the rejection review and audit history."""

    reason = serializers.CharField(
        allow_blank=False,
        trim_whitespace=True,
        help_text=(
            "Required reason for rejecting the request. For a budget rejection, "
            "explain why the department-wide budget cannot support the expenditure."
        ),
    )


class RequisitionReturnForRevisionSerializer(serializers.Serializer):
    """The body of a "return for revision" request (DH-006).

    The reason is not optional: the requester has to know what to correct.
    """

    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate_reason(self, value):
        reason = value.strip()
        if not reason:
            raise serializers.ValidationError(
                "A reason is required to return a requisition for revision."
            )
        return reason


class RequisitionErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()


class SpecificationDelegationSerializer(serializers.ModelSerializer):
    requisition_title = serializers.CharField(
        source="requisition.title", read_only=True
    )
    delegated_by_name = serializers.CharField(
        source="delegated_by.get_full_name", read_only=True
    )
    delegated_to_name = serializers.CharField(
        source="delegated_to.get_full_name", read_only=True
    )
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )

    class Meta:
        model = SpecificationDelegation
        fields = [
            "id",
            "requisition",
            "requisition_title",
            "delegated_by",
            "delegated_by_name",
            "delegated_to",
            "delegated_to_name",
            "status",
            "status_display",
            "note",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "requisition",
            "delegated_by",
            "status",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        delegated_by = self.context.get("delegated_by") or attrs.get(
            "delegated_by", getattr(self.instance, "delegated_by", None)
        )
        if delegated_by is None:
            request = self.context.get("request")
            delegated_by = getattr(request, "user", None)
        delegated_to = attrs.get(
            "delegated_to", getattr(self.instance, "delegated_to", None)
        )

        if delegated_by and delegated_to and delegated_by == delegated_to:
            raise serializers.ValidationError(
                {"delegated_to": "A user cannot delegate to themselves."}
            )
        if delegated_to is not None and not delegated_to.is_active:
            raise serializers.ValidationError(
                {"delegated_to": "The delegate must be an active user."}
            )
        return attrs


class TechnicalSpecificationSerializer(serializers.Serializer):
    technical_specifications = serializers.CharField()

    def validate_technical_specifications(self, value):
        specifications = value.strip()
        if not specifications:
            raise serializers.ValidationError(
                "Technical specifications cannot be blank."
            )
        return specifications


class SpecificationDelegationPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = SpecificationDelegationSerializer(many=True)


class RequisitionReviewSerializer(serializers.ModelSerializer):
    reviewer_name = serializers.SerializerMethodField()
    decision_display = serializers.CharField(
        source="get_decision_display", read_only=True
    )
    level_name = serializers.CharField(
        source="level.name", read_only=True, default=None
    )

    class Meta:
        model = RequisitionReview
        fields = [
            "id",
            "decision",
            "decision_display",
            "comment",
            "reviewer",
            "reviewer_name",
            "level",
            "level_name",
            "created_at",
        ]
        read_only_fields = fields

    def get_reviewer_name(self, obj) -> str | None:
        if obj.reviewer is None:
            return None
        return obj.reviewer.get_full_name().strip() or obj.reviewer.get_username()


class RequisitionTrackingSerializer(serializers.ModelSerializer):
    returned_level = serializers.SerializerMethodField()
    fulfilment = serializers.SerializerMethodField()
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    current_level_name = serializers.CharField(
        source="current_level.name", read_only=True, default=None
    )
    workflow_route_name = serializers.CharField(
        source="workflow_route.name", read_only=True, default=None
    )
    needs_changes = serializers.SerializerMethodField()
    latest_review = serializers.SerializerMethodField()
    reviews = RequisitionReviewSerializer(many=True, read_only=True)
    pending_approvers = serializers.SerializerMethodField()
    approval_stages = serializers.SerializerMethodField()

    class Meta:
        model = Requisition
        fields = [
            "id",
            "title",
            "status",
            "status_display",
            "is_emergency",
            "current_level",
            "current_level_name",
            "pending_approvers",
            "approval_stages",
            "fulfilment",
            "workflow_route",
            "workflow_route_name",
            "submitted_at",
            "updated_at",
            "needs_changes",
            "returned_level",
            "latest_review",
            "reviews",
        ]
        read_only_fields = fields

    def get_returned_level(self, obj) -> int | None:
        if obj.status != Requisition.Status.RETURNED_FOR_REVISION:
            return None
        audit = AuditLog.objects.filter(
            module="requisitions", object_type="requisitions.Requisition",
            object_id=str(obj.pk), action=AuditLog.Action.RETURN,
        ).order_by('-created_at', '-pk').first()
        if not audit:
            return None
        return audit.changes.get('decision_level', {}).get('to', audit.changes.get('current_level', {}).get('from'))

    @extend_schema_field(RequisitionReviewSerializer(allow_null=True))
    def get_latest_review(self, obj):
        reviews = list(obj.reviews.all())
        return RequisitionReviewSerializer(reviews[-1]).data if reviews else None

    @extend_schema_field(inline_serializer(
        name="RequisitionFulfilment",
        fields={
            "sourcing_started": serializers.BooleanField(),
            "order_issued_at": serializers.DateTimeField(allow_null=True),
            "delivered_at": serializers.DateTimeField(allow_null=True),
            "verified_at": serializers.DateTimeField(allow_null=True),
        },
    ))
    def get_fulfilment(self, obj):
        order = getattr(obj, "purchase_order", None)
        delivery = getattr(obj, "delivery", None)
        solicitation = obj.solicitations.exists()
        sourcing_link = obj.sourcing_document_links.exists()
        return {
            "sourcing_started": bool(solicitation or sourcing_link or getattr(obj, "single_source_purchase", None)),
            "order_issued_at": order.dispatched_at if order else None,
            "delivered_at": delivery.delivered_at if delivery else None,
            "verified_at": delivery.verified_at if delivery and delivery.verification == "confirmed" else None,
        }

    @extend_schema_field({"type": "array", "items": {"$ref": "#/components/schemas/ApprovalStage"}})
    def get_approval_stages(self, obj):
        return ApprovalStageSerializer(approval_stages(obj), many=True).data

    @extend_schema_field(PendingApproverSerializer(many=True))
    def get_pending_approvers(self, obj):
        return _pending_approvers(obj)

    def get_needs_changes(self, obj) -> bool:
        """True when the requisition was sent back and is waiting for edits."""
        reviews = list(obj.reviews.all())
        if obj.status == Requisition.Status.RETURNED_FOR_REVISION:
            return True
        return (
            obj.status == Requisition.Status.DRAFT
            and bool(reviews)
            and reviews[-1].decision == RequisitionReview.Decision.REJECTED
        )


class ApprovalHistoryEntrySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    action = serializers.ChoiceField(choices=AuditLog.Action.choices)
    stage = serializers.CharField(allow_null=True)
    stage_id = serializers.IntegerField(allow_null=True)
    approver = serializers.CharField(allow_null=True)
    approver_id = serializers.IntegerField(allow_null=True)
    details = serializers.CharField()
    timestamp = serializers.DateTimeField()


class ApprovalStageSerializer(serializers.Serializer):
    """One stage of the approval workflow and where the request stands (DH-009)."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    order = serializers.IntegerField()
    is_parallel = serializers.BooleanField()
    role = serializers.CharField(allow_blank=True)
    state = serializers.ChoiceField(
        choices=[
            "completed",
            "current",
            "rejected",
            "upcoming",
            "not_required",
            "not_reached",
            "returned",
        ]
    )
    approver = serializers.CharField(allow_null=True)
    approver_id = serializers.IntegerField(allow_null=True)
    acted_at = serializers.DateTimeField(allow_null=True)
    comment = serializers.CharField(allow_blank=True)


class ApprovalHistorySerializer(serializers.Serializer):
    requisition = serializers.IntegerField()
    title = serializers.CharField()
    current_stage = serializers.CharField(allow_null=True)
    pending_approvers = PendingApproverSerializer(many=True)
    stages = ApprovalStageSerializer(many=True)
    history = ApprovalHistoryEntrySerializer(many=True)


# Supporting documents (DH-002 upload, DH-004 review)

MAX_ATTACHMENT_SIZE = 5 * 1024 * 1024  # 5 MB
ALLOWED_ATTACHMENT_EXTENSIONS = (
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
)


class RequisitionAttachmentSerializer(serializers.ModelSerializer):
    file = serializers.SerializerMethodField()
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = RequisitionAttachment
        fields = [
            "id",
            "file",
            "download_url",
            "original_name",
            "uploaded_by",
            "uploaded_at",
        ]
        read_only_fields = fields

    def get_download_url(self, obj) -> str:
        return reverse(
            "requisition-attachment-file",
            kwargs={"pk": obj.requisition_id, "attachment_id": obj.pk},
        )

    def get_file(self, obj) -> str:
        download_url = self.get_download_url(obj)
        request = self.context.get("request")
        if request is None:
            return download_url
        return request.build_absolute_uri(download_url)


class RequisitionAttachmentUploadSerializer(serializers.ModelSerializer):
    class Meta:
        model = RequisitionAttachment
        fields = ["id", "file", "original_name", "uploaded_by", "uploaded_at"]
        read_only_fields = ["id", "original_name", "uploaded_by", "uploaded_at"]

    def validate_file(self, value):
        if not value.name.lower().endswith(ALLOWED_ATTACHMENT_EXTENSIONS):
            raise serializers.ValidationError("This file type is not allowed.")
        if value.size > MAX_ATTACHMENT_SIZE:
            raise serializers.ValidationError("Files can be at most 5 MB.")
        return value
    
class FinanceDocumentVerificationSerializer(serializers.ModelSerializer):
    requisition_title = serializers.CharField(
        source="requisition.title",
        read_only=True,
    )
    reviewer_name = serializers.SerializerMethodField()
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = RequisitionAttachment
        fields = [
            "id",
            "requisition",
            "requisition_title",
            "file",
            "download_url",
            "original_name",
            "uploaded_by",
            "uploaded_at",
            "verification_status",
            "reviewed_by",
            "reviewer_name",
            "reviewed_at",
            "verification_comment",
        ]
        read_only_fields = fields

    def get_download_url(self, obj) -> str:
        return reverse(
            "requisition-attachment-file",
            kwargs={"pk": obj.requisition_id, "attachment_id": obj.pk},
        )

    def get_reviewer_name(self, obj):
        if obj.reviewed_by:
            return obj.reviewed_by.get_full_name() or obj.reviewed_by.username
        return None


class FinanceDocumentDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(
        choices=[
            RequisitionAttachment.VerificationStatus.VERIFIED,
            RequisitionAttachment.VerificationStatus.REJECTED,
        ]
    )
    comment = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
    )

    def validate(self, attrs):
        if (
            attrs["decision"] == RequisitionAttachment.VerificationStatus.REJECTED
            and not attrs.get("comment", "").strip()
        ):
            raise serializers.ValidationError({
                "comment": "A reason is required when rejecting a document."
            })
        return attrs


# Department budget (DH-008)

class BudgetFinancialYearSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    is_closed = serializers.BooleanField()


class BudgetYearOptionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class BudgetDepartmentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class BudgetLineSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    code = serializers.CharField()
    name = serializers.CharField()
    gl_code = serializers.CharField(allow_blank=True)
    amount = serializers.DecimalField(max_digits=18, decimal_places=2)


class BudgetCostCenterSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    code = serializers.CharField()
    name = serializers.CharField()
    allocated = serializers.DecimalField(max_digits=18, decimal_places=2)
    lines = BudgetLineSerializer(many=True)


@extend_schema_serializer(component_name="RequisitionDepartmentBudget")
class DepartmentBudgetSerializer(serializers.Serializer):
    """The budget of a department for one financial year (DH-008 AC 1)."""

    department = BudgetDepartmentSerializer()
    financial_year = BudgetFinancialYearSerializer(allow_null=True)
    available_years = BudgetYearOptionSerializer(many=True)
    has_budget = serializers.BooleanField()
    allocated = serializers.DecimalField(max_digits=18, decimal_places=2)
    pending = serializers.DecimalField(max_digits=18, decimal_places=2)
    committed = serializers.DecimalField(max_digits=18, decimal_places=2)
    spent = serializers.DecimalField(max_digits=18, decimal_places=2)
    available = serializers.DecimalField(max_digits=18, decimal_places=2)
    utilization_percent = serializers.DecimalField(
        max_digits=9, decimal_places=2, allow_null=True
    )
    cost_centers = BudgetCostCenterSerializer(many=True)


class RequestBudgetSerializer(serializers.Serializer):
    """What one purchase request means for its department's budget (DH-008 AC 2)."""

    financial_year = BudgetFinancialYearSerializer(allow_null=True)
    has_budget = serializers.BooleanField()
    allocated = serializers.DecimalField(max_digits=18, decimal_places=2)
    pending = serializers.DecimalField(max_digits=18, decimal_places=2)
    committed = serializers.DecimalField(max_digits=18, decimal_places=2)
    spent = serializers.DecimalField(max_digits=18, decimal_places=2)
    available = serializers.DecimalField(max_digits=18, decimal_places=2)
    request_total = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    available_after_request = serializers.DecimalField(
        max_digits=18, decimal_places=2, allow_null=True
    )
    exceeds_available = serializers.BooleanField()
    requires_exception = serializers.BooleanField()
    item_budget_issue = serializers.CharField(allow_blank=True)


class FinanceBudgetValidationSerializer(serializers.ModelSerializer):
    financial_year_name = serializers.SerializerMethodField()
    validator_name = serializers.SerializerMethodField()

    class Meta:
        model = FinanceBudgetValidation
        fields = [
            "id",
            "requisition",
            "submission_at",
            "financial_year",
            "financial_year_name",
            "requested_amount",
            "available_amount",
            "is_sufficient",
            "message",
            "validated_by",
            "validator_name",
            "validated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_financial_year_name(self, obj):
        return obj.financial_year.name if obj.financial_year_id else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_validator_name(self, obj):
        if obj.validated_by is None:
            return None
        return obj.validated_by.get_full_name().strip() or obj.validated_by.get_username()


# Request review (DH-004)

REVIEW_AMOUNT_SCHEMA = {"oneOf": [{"type": "string", "format": "decimal"}, {"type": "number"}], "nullable": True}


class RequisitionReviewItemSerializer(RequisitionItemSerializer):
    """An item with its estimated cost, as the Department Head reviews it (DH-004)."""

    line_total = serializers.SerializerMethodField()
    budget_details = serializers.SerializerMethodField()
    estimated_unit_cost = serializers.SerializerMethodField()

    class Meta(RequisitionItemSerializer.Meta):
        fields = RequisitionItemSerializer.Meta.fields + ["line_total", "budget_details"]
        read_only_fields = ["estimated_unit_cost", "line_total"]

    @extend_schema_field(REVIEW_AMOUNT_SCHEMA)
    def get_line_total(self, obj):
        price = self._estimated_unit_cost(obj)
        if price is None:
            return None
        total = price * obj.quantity
        return str(total) if self.context.get("budget_holder") else total

    @extend_schema_field(REVIEW_AMOUNT_SCHEMA)
    def get_estimated_unit_cost(self, obj):
        price = self._estimated_unit_cost(obj)
        return str(price) if price is not None and self.context.get("budget_holder") else price

    def _estimated_unit_cost(self, obj):
        budget = self._budgets().get(obj.pk)
        return obj.estimated_unit_cost if obj.estimated_unit_cost is not None else (budget.unit_cost if budget else None)

    def _budgets(self):
        root = self.root
        if hasattr(root, '_review_item_budgets'):
            return root._review_item_budgets
        from .budget_ledger import matching_budget_items
        request = root.instance
        rows = list(request.items.all())
        root._review_budget_rows = rows
        matches = matching_budget_items(request, rows)
        holder = self.context.get("budget_holder")
        if holder is not None:
            matches = {
                row_id: plan for row_id, plan in matches.items()
                if plan.line.allocation.cost_center.owner_id == holder.pk
                and plan.line.allocation.cost_center.is_active
            }
        root._review_item_budgets = matches
        return matches

    @extend_schema_field({
        "type": "object",
        "nullable": True,
        "properties": {
            "cost_centre": {"type": "string"},
            "start_date": {"type": "string", "format": "date"},
            "end_date": {"type": "string", "format": "date"},
            "issue": {"type": "string"},
            **{
                name: REVIEW_AMOUNT_SCHEMA
                for name in ("allocated", "spent", "reserved", "available", "projected_remaining")
            },
        },
    })
    def get_budget_details(self, obj):
        plan = self._budgets().get(obj.pk)
        if not plan:
            return None
        from .budget_ledger import usage_totals
        root = self.root
        if not hasattr(root, '_review_budget_usage'):
            root._review_budget_usage = usage_totals(list({p.pk: p for p in self._budgets().values()}.values()))
            root._review_budget_holds = {h.requisition_item_id: h for h in root.instance.item_budget_reservations.filter(released_at__isnull=True, submission_at=root.instance.submitted_at)}
        usage = root._review_budget_usage[plan.pk]
        # Available already includes this request's active reservations.
        unreserved = sum((self._estimated_unit_cost(row) * row.quantity for row in root._review_budget_rows
            if self._budgets().get(row.pk) and self._budgets()[row.pk].pk == plan.pk
            and row.pk not in root._review_budget_holds and self._estimated_unit_cost(row) is not None), Decimal('0'))
        unreserved_quantity = sum((row.quantity for row in root._review_budget_rows
            if self._budgets().get(row.pk) and self._budgets()[row.pk].pk == plan.pk
            and row.pk not in root._review_budget_holds), Decimal('0'))
        issue = ''
        if obj.unit and obj.unit != plan.unit:
            issue = 'The item unit does not match its approved budget.'
        elif unreserved > usage['available'] or unreserved_quantity > usage['quantity_available']:
            issue = 'This item exceeds its available budget or quantity.'
        details = {'cost_centre': plan.line.allocation.cost_center.name, 'start_date': plan.start_date,
            'end_date': plan.end_date, 'allocated': plan.amount, 'spent': usage['spent'],
            'reserved': usage['reserved'], 'available': usage['available'],
            'projected_remaining': usage['available'] - unreserved, 'issue': issue}
        if self.context.get("budget_holder"):
            return {key: str(value) if isinstance(value, Decimal) else value for key, value in details.items()}
        return details


class RequisitionReviewDetailSerializer(RequisitionSerializer):
    """A purchase request as the Department Head reviews it (DH-004).

    Everything in RequisitionSerializer, plus estimated costs and the
    supporting documents. Read only.
    """

    items = RequisitionReviewItemSerializer(many=True, read_only=True)
    requester_name = serializers.SerializerMethodField()
    attachments = RequisitionAttachmentSerializer(many=True, read_only=True)
    can_approve = serializers.SerializerMethodField()
    can_reject = serializers.SerializerMethodField()
    can_return = serializers.SerializerMethodField()
    available_actions = serializers.SerializerMethodField()
    approval_blocked_reason = serializers.SerializerMethodField()
    can_validate_budget = serializers.SerializerMethodField()
    approval_completes_workflow = serializers.SerializerMethodField()
    department_budget = serializers.SerializerMethodField()
    approval_stages = serializers.SerializerMethodField()
    finance_budget_validation = serializers.SerializerMethodField()

    class Meta(RequisitionSerializer.Meta):
        fields = RequisitionSerializer.Meta.fields + [
            "attachments",
            "can_approve",
            "can_reject",
            "can_return",
            "available_actions",
            "approval_blocked_reason",
            "can_validate_budget",
            "approval_completes_workflow",
            "department_budget",
            "approval_stages",
            "finance_budget_validation",
        ]

    @extend_schema_field(OpenApiTypes.STR)
    def get_requester_name(self, obj):
        requester = obj.requester
        return requester.get_full_name().strip() or requester.get_username()

    @extend_schema_field(REVIEW_AMOUNT_SCHEMA)
    def get_estimated_total(self, obj):
        total = super().get_estimated_total(obj)
        return str(total) if total is not None and self.context.get("budget_holder") else total

    @extend_schema_field(RequestBudgetSerializer(allow_null=True))
    def get_department_budget(self, obj):
        """The department's budget and what this request does to it (DH-008)."""
        if "request_budget" in self.context:
            data = self.context["request_budget"]
        else:
            data = request_budget(obj)
        if data is None:
            return None
        total = super().get_estimated_total(obj)
        if total is None:
            data['request_total'] = None
            data['available_after_request'] = None
        else:
            data['request_total'] = total
            if obj.status == Requisition.Status.SUBMITTED and obj.budget_reserved_amount is None:
                data['available_after_request'] = data['available'] - total
                data['exceeds_available'] = data['exceeds_available'] or data['available_after_request'] < 0
                data['requires_exception'] = data['requires_exception'] or data['exceeds_available']
        return RequestBudgetSerializer(data).data

    @extend_schema_field(ApprovalStageSerializer(many=True))
    def get_approval_stages(self, obj):
        return approval_stages(obj)

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_approve(self, obj):
        """Whether the viewer may approve now (set by the view, DH-005)."""
        return bool(self.context.get("can_approve", False))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_reject(self, obj):
        """Whether the viewer may reject now (set by the view)."""
        return bool(self.context.get("can_reject", False))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_return(self, obj):
        """Whether the viewer may return the request for revision (set by the view)."""
        return bool(self.context.get("can_return", False))

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_available_actions(self, obj):
        """The decisions the viewer may take now, for the review screen's buttons."""
        actions = []
        if self.context.get("can_validate_budget"):
            actions.append("validate_budget")
        if self.context.get("can_approve"):
            actions.append("approve")
        if self.context.get("can_reject"):
            actions.append("reject")
        if self.context.get("can_return"):
            actions.append("return")
        return actions

    @extend_schema_field(serializers.CharField(allow_null=True, help_text=(
        "Plain-English reason the viewer cannot approve now; null when approve is available."
    )))
    def get_approval_blocked_reason(self, obj):
        """Why the viewer cannot approve now, or null when they can (set by the view)."""
        return self.context.get("approval_blocked_reason")

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_validate_budget(self, obj):
        """Whether Finance may run the separate budget-validation action."""
        return bool(self.context.get("can_validate_budget", False))

    @extend_schema_field(FinanceBudgetValidationSerializer(allow_null=True))
    def get_finance_budget_validation(self, obj):
        if obj.submitted_at is None:
            return None
        validation = obj.finance_budget_validations.filter(
            submission_at=obj.submitted_at
        ).first()
        if validation is None:
            return None
        return FinanceBudgetValidationSerializer(validation).data

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_approval_completes_workflow(self, obj):
        """True when approving at the current level finishes the workflow,
        because the total is within the limit an admin configured (DH-005)."""
        if obj.status != Requisition.Status.SUBMITTED:
            return False
        if obj.current_level is None:
            return False
        if is_department_head_level(obj.current_level):
            # Reviewers check completeness and route onward; approval limits
            # belong to the Approver stage, never the Reviewer stage.
            return False
        if obj.workflow_route_id or is_budget_holder_level(obj.current_level):
            if len(current_approval_levels(obj)) > 1 and len(pending_approval_levels(obj)) > 1:
                return False
            return next_level(obj.current_level, obj) is None
        # Keep the established early-approval flag for the legacy workflow.
        return within_approval_limit(obj.current_level, obj)

class PaymentConfirmationSerializer(serializers.Serializer):
    procurement_reference = serializers.CharField(max_length=40)
    supplier_name = serializers.CharField(max_length=255)
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    currency = serializers.ChoiceField(choices=["UGX"], default="UGX")
    payment_date = serializers.DateField()
    payment_method = serializers.ChoiceField(choices=RequisitionPayment.Method.choices)
    transaction_reference = serializers.CharField(max_length=150)
    evidence = serializers.FileField(max_length=255, allow_empty_file=False)
    notes = serializers.CharField(required=False, allow_blank=True, default="", max_length=10000)

    def validate_procurement_reference(self, value):
        if value.upper().startswith("PO-"):
            raise serializers.ValidationError("This payment endpoint accepts linked REQ references.")
        match = re.fullmatch(r"REQ-([0-9]+)", value, re.IGNORECASE)
        if not match or not 0 < int(match[1]) <= 9223372036854775807:
            raise serializers.ValidationError("Use an existing requisition reference, such as REQ-1042.")
        return f"REQ-{int(match[1]):04d}"

    def validate_payment_date(self, value):
        if value > organisation_today():
            raise serializers.ValidationError("A completed payment cannot have a future payment date.")
        return value

    def validate_evidence(self, value):
        return validate_evidence_file(value)

    def validate(self, attrs):
        # Compare evidence content on retries without storing duplicate uploads.
        digest = hashlib.sha256()
        evidence = attrs["evidence"]
        for chunk in evidence.chunks():
            digest.update(chunk)
        evidence.seek(0)
        attrs["evidence_sha256"] = digest.hexdigest()
        return attrs


class PaymentSerializer(serializers.ModelSerializer):
    procurement_reference = serializers.CharField(read_only=True)
    payment_status = serializers.CharField(source="requisition.payment_status", read_only=True)
    evidence_url = serializers.SerializerMethodField()

    class Meta:
        model = RequisitionPayment
        fields = [
            "id", "requisition", "procurement_reference", "supplier_name", "amount", "currency",
            "payment_date", "payment_method", "transaction_reference", "notes", "status",
            "payment_status", "confirmed_by", "confirmed_at", "evidence_original_name", "evidence_url",
        ]
        read_only_fields = fields

    @extend_schema_field(OpenApiTypes.URI)
    def get_evidence_url(self, obj):
        path = reverse("finance-payment-evidence", kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path


class PaymentInvoiceCheckSerializer(serializers.Serializer):
    verified_invoice_total = serializers.CharField(read_only=True)
    paid_total_after = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(
        choices=("NO_PURCHASE_ORDER", "NO_VERIFIED_INVOICE", "EXCEEDS_VERIFIED_INVOICES", "OK"),
        read_only=True,
    )


class PaymentConfirmationResponseSerializer(PaymentSerializer):
    invoice_check = PaymentInvoiceCheckSerializer(read_only=True)

    class Meta(PaymentSerializer.Meta):
        fields = PaymentSerializer.Meta.fields + ["invoice_check"]
        read_only_fields = fields


class PaymentPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = PaymentSerializer(many=True)


class PaymentFilterSerializer(serializers.Serializer):
    requisition = serializers.IntegerField(min_value=1, required=False)
    page = serializers.IntegerField(min_value=1, required=False)
    page_size = serializers.IntegerField(min_value=1, max_value=100, required=False)


class ExceptionRouteAuthorizationSerializer(serializers.Serializer):
    workflow_route = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True, max_length=2000)


class BidEvaluationSerializer(serializers.ModelSerializer):
    """Serializer for bid evaluations (PROC-05)."""

    evaluator_name = serializers.CharField(
        source="evaluated_by.get_full_name", read_only=True
    )
    requisition_title = serializers.CharField(
        source="requisition.title", read_only=True
    )

    committee_members = serializers.SerializerMethodField()

    def get_committee_members(self, obj) -> list[str]:
        if obj.source != BidEvaluation.Source.COMMITTEE:
            return []
        from evaluations.models import CommitteeAssignment
        return list(CommitteeAssignment.objects.filter(
            committee__recommendation__bid_evaluation=obj, status="SUBMITTED",
        ).order_by("pk").values_list("member__full_name", flat=True))

    class Meta:
        model = BidEvaluation
        fields = [
            "id",
            "solicitation",
            "requisition",
            "requisition_title",
            "recommended_quote", "committee_members",
            "evaluated_by",
            "evaluator_name",
            "evaluation_date",
            "source",
            "member_count",
            "criteria",
            "score",
            "recommendation",
            "notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "evaluated_by",
            "evaluation_date",
            "source",
            "member_count",
            "created_at",
            "updated_at",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.source == BidEvaluation.Source.COMMITTEE and not data["recommended_quote"]:
            # Historical committees stored the quote only on their recommendation.
            data["recommended_quote"] = instance.committeerecommendation_set.values_list("quote_id", flat=True).first()
        return data

    def validate_score(self, value):
        if value is None or value < 0 or value > 100:
            raise serializers.ValidationError("Score must be between 0 and 100.")
        return value

    def validate(self, attrs):
        request = self.context.get("request")
        if request and not self.instance:
            attrs["evaluated_by"] = request.user
        return attrs


class ConflictOfInterestDeclarationSerializer(serializers.ModelSerializer):
    """Serializer for conflict-of-interest declarations (PROC-05)."""

    declarer_name = serializers.CharField(
        source="declared_by.get_full_name", read_only=True
    )
    requisition_title = serializers.CharField(
        source="requisition.title", read_only=True
    )

    class Meta:
        model = ConflictOfInterestDeclaration
        fields = [
            "id",
            "requisition",
            "requisition_title",
            "declared_by",
            "declarer_name",
            "declaration_date",
            "status",
            "details",
            "recused_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "declared_by",
            "declaration_date",
            "recused_at",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        request = self.context.get("request")
        if request and not self.instance:
            attrs["declared_by"] = request.user
            requisition = attrs.get("requisition")
            if (
                requisition
                and ConflictOfInterestDeclaration.objects.filter(
                    requisition=requisition, declared_by=request.user
                ).exists()
            ):
                raise serializers.ValidationError(
                    "A conflict-of-interest declaration already exists for this requisition."
                )
        return attrs


class ExternalApprovalLinkSerializer(serializers.ModelSerializer):
    """Serializer for external approval links (PROC-06)."""

    creator_name = serializers.CharField(
        source="created_by.get_full_name", read_only=True
    )
    requisition_title = serializers.CharField(
        source="requisition.title", read_only=True
    )
    is_active = serializers.BooleanField(read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    class Meta:
        model = ExternalApprovalLink
        fields = [
            "id",
            "requisition",
            "requisition_title",
            "token",
            "approver_email",
            "approver_name",
            "expires_at",
            "is_used",
            "used_at",
            "decision",
            "decision_reason",
            "created_by",
            "creator_name",
            "created_at",
            "updated_at",
            "is_active",
            "is_expired",
        ]
        read_only_fields = [
            "id",
            "token",
            "is_used",
            "used_at",
            "decision",
            "decision_reason",
            "created_by",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "token": {"help_text": "Unique secure token for the approval link."},
        }

    def validate_expires_at(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError("Expiration must be in the future.")
        return value

    def validate(self, attrs):
        request = self.context.get("request")
        if request and not self.instance:
            attrs["created_by"] = request.user
        return attrs


class ExternalApprovalDecisionSerializer(serializers.Serializer):
    """Serializer for external approver decisions (PROC-06)."""

    decision = serializers.ChoiceField(choices=ExternalApprovalLink.Decision.choices)
    reason = serializers.CharField(allow_blank=True, trim_whitespace=True, required=False, default="")
