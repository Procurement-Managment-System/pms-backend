from decimal import Decimal
from drf_spectacular.types import OpenApiTypes
from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field

from audit.models import AuditLog
from .budget import request_budget
from .services import get_approvers, within_approval_limit
from .models import Requisition, RequisitionItem, SpecificationDelegation, RequisitionReview, RequisitionAttachment

User = get_user_model()


def _pending_approvers(requisition):
    if requisition.status != Requisition.Status.SUBMITTED or requisition.current_level is None:
        return []
    approvers = get_approvers(requisition.current_level, requisition)
    if not approvers:
        approvers = User.objects.filter(is_active=True, is_staff=True).order_by("id")
    return [
        {
            "id": approver.pk,
            "name": approver.get_full_name().strip() or approver.get_username(),
        }
        for approver in approvers
    ]


class PendingApproverSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class RequisitionItemSerializer(serializers.ModelSerializer):
    catalogue_item_name = serializers.CharField(
        source="catalogue_item.name", read_only=True, default=None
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
            "item_name",
            "custom_name",
            "custom_details",
            "unit",
            "quantity",
            "estimated_unit_cost",
            "notes",
        ]
        extra_kwargs = {"notes": {"allow_null": True}}

    @extend_schema_field(OpenApiTypes.STR)
    def get_item_name(self, obj):
        return obj.display_name

    def validate_catalogue_item(self, item):
        if item is not None and not item.is_active:
            raise serializers.ValidationError("This catalogue item is not active.")
        return item

    def validate_quantity(self, value):
        if value < 1:
            raise serializers.ValidationError("Quantity must be at least 1.")
        return value

    def validate_estimated_unit_cost(self, value):
        # Optional on a draft; submitting requires it (DH-002).
        if value is not None and value <= 0:
            raise serializers.ValidationError(
                "Estimated cost must be greater than zero."
            )
        return value

    def validate(self, attrs):
        # The optional text fields may arrive as null; store them as empty text.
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


class RequisitionSerializer(serializers.ModelSerializer):
    """Serializer for a requisition in any state.

    While a requisition is a draft (DH-003) partial data is allowed: only the
    title is needed to save one, and the department, the request type and the
    items can be completed before it is submitted. Submitting enforces them.
    """

    items = RequisitionItemSerializer(many=True, required=False)
    requester = serializers.PrimaryKeyRelatedField(read_only=True)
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
    workflow_route_name = serializers.CharField(
        source="workflow_route.name", read_only=True, default=None
    )

    class Meta:
        model = Requisition
        fields = [
            "id",
            "requester",
            "title",
            "school",
            "section",
            "department",
            "department_name",
            "request_type",
            "request_type_display",
            "status",
            "status_display",
            "is_emergency",
            "emergency_justification",
            "current_level",
            "current_level_name",
            "pending_approvers",
            "workflow_route",
            "workflow_route_name",
            "items",
            "technical_specifications",
            "return_reason",
            "returned_at",
            "rejection_reason",
            "rejected_at",
            "submitted_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "requester",
            "status",
            "current_level",
            "workflow_route",
            # Only the assigned delegate may change the specifications, via
            # the dedicated technical specification endpoint (REQ-06).
            "technical_specifications",
            # Set by the Reviewer when the request is returned for
            # revision (DH-006); the requester reads it, never writes it.
            "return_reason",
            "returned_at",
            # Set when the request is rejected (DH-007); read only as well.
            "rejection_reason",
            "rejected_at",
            "submitted_at",
            "created_at",
            "updated_at",
        ]
        # "department" needs no entry here: the model field is null=True,
        # blank=True, so the ModelSerializer makes it optional and nullable.
        extra_kwargs = {
            "request_type": {"required": False, "allow_blank": True},
        }

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Title cannot be blank.")
        return title

    @extend_schema_field(PendingApproverSerializer(many=True))
    def get_pending_approvers(self, obj):
        return _pending_approvers(obj)

    def validate(self, attrs):
        # Emergency requests must explain why.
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
        elif self.instance is not None and "request_type" in attrs:
            # The type is changing while the basket stays: the items already
            # on the requisition still have to match it.
            items = [
                {"catalogue_item": item.catalogue_item}
                for item in self.instance.items.all()
            ]
        else:
            items = []
        for item in items:
            catalogue_item = item.get("catalogue_item")
            # A non-catalogue item has no catalogue type to check.
            if (
                catalogue_item is not None
                and request_type
                and catalogue_item.type != request_type
            ):
                raise serializers.ValidationError(
                    {
                        "items": (
                            f"'{catalogue_item.name}' is not a "
                            f"{request_type} item."
                        )
                    }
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
        instance = super().update(instance, validated_data)
        if items is not None:
            instance.items.all().delete()
            RequisitionItem.objects.bulk_create(
                [
                    RequisitionItem(requisition=instance, **item)
                    for item in items
                ]
            )
        return instance


class RequisitionPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = RequisitionSerializer(many=True)


class RequisitionRejectSerializer(serializers.Serializer):
    reason = serializers.CharField()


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

    def get_reviewer_name(self, obj):
        if obj.reviewer is None:
            return None
        return obj.reviewer.get_full_name().strip() or obj.reviewer.get_username()


class RequisitionTrackingSerializer(serializers.ModelSerializer):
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
            "workflow_route",
            "workflow_route_name",
            "submitted_at",
            "updated_at",
            "needs_changes",
            "latest_review",
            "reviews",
        ]
        read_only_fields = fields

    def get_latest_review(self, obj):
        reviews = list(obj.reviews.all())
        return RequisitionReviewSerializer(reviews[-1]).data if reviews else None

    @extend_schema_field(PendingApproverSerializer(many=True))
    def get_pending_approvers(self, obj):
        return _pending_approvers(obj)

    def get_needs_changes(self, obj):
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
    role = serializers.CharField(allow_blank=True)
    state = serializers.ChoiceField(
        choices=[
            "completed",
            "current",
            "rejected",
            "upcoming",
            "not_required",
            "not_reached",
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
    class Meta:
        model = RequisitionAttachment
        fields = ["id", "file", "original_name", "uploaded_by", "uploaded_at"]
        read_only_fields = fields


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
    request_total = serializers.DecimalField(max_digits=18, decimal_places=2)
    available_after_request = serializers.DecimalField(
        max_digits=18, decimal_places=2
    )
    exceeds_available = serializers.BooleanField()


# Request review (DH-004)

class RequisitionReviewItemSerializer(RequisitionItemSerializer):
    """An item with its estimated cost, as a Reviewer reviews it (DH-004)."""

    line_total = serializers.SerializerMethodField()

    class Meta(RequisitionItemSerializer.Meta):
        fields = RequisitionItemSerializer.Meta.fields + ["line_total"]
        read_only_fields = ["estimated_unit_cost", "line_total"]

    @extend_schema_field(OpenApiTypes.DECIMAL)
    def get_line_total(self, obj):
        if obj.estimated_unit_cost is None:
            return None
        return obj.estimated_unit_cost * obj.quantity


class RequisitionReviewDetailSerializer(RequisitionSerializer):
    """A purchase request as a Reviewer reviews it (DH-004).

    Everything in RequisitionSerializer, plus estimated costs and the
    supporting documents. Read only.
    """

    items = RequisitionReviewItemSerializer(many=True, read_only=True)
    estimated_total = serializers.SerializerMethodField()
    attachments = RequisitionAttachmentSerializer(many=True, read_only=True)
    can_approve = serializers.SerializerMethodField()
    approval_completes_workflow = serializers.SerializerMethodField()
    department_budget = serializers.SerializerMethodField()

    class Meta(RequisitionSerializer.Meta):
        fields = RequisitionSerializer.Meta.fields + [
            "estimated_total",
            "attachments",
            "can_approve",
            "approval_completes_workflow",
            "department_budget",
        ]

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user and user.is_authenticated and user.groups.filter(
            name__iexact="Reviewer"
        ).exists():
            # Do not calculate or return budget balances in a Reviewer response.
            fields.pop("department_budget", None)
        return fields

    @extend_schema_field(RequestBudgetSerializer(allow_null=True))
    def get_department_budget(self, obj):
        """The department's budget and what this request does to it (DH-008)."""
        data = request_budget(obj)
        if data is None:
            return None
        return RequestBudgetSerializer(data).data

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_can_approve(self, obj):
        """Whether the viewer may approve now (set by the view, DH-005)."""
        return bool(self.context.get("can_approve", False))

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_approval_completes_workflow(self, obj):
        """True when approving at the current level finishes the workflow,
        because the total is within the limit an admin configured (DH-005)."""
        if obj.status != Requisition.Status.SUBMITTED:
            return False
        return within_approval_limit(obj.current_level, obj)

    @extend_schema_field(OpenApiTypes.DECIMAL)
    def get_estimated_total(self, obj):
        items = list(obj.items.all())
        if not items:
            return None
        return sum(
            (
                item.estimated_unit_cost * item.quantity
                for item in items
                if item.estimated_unit_cost is not None
            ),
            Decimal("0"),
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user and user.is_authenticated and user.groups.filter(name__iexact="Reviewer").exists():
            # Request prices remain visible to Reviewers; department budget
            # figures are not part of their approval information.
            data.pop("department_budget", None)
        return data
