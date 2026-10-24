from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field

from audit.models import AuditLog
from .services import get_approvers
from .models import Requisition, RequisitionItem, SpecificationDelegation, RequisitionReview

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
        source="catalogue_item.name", read_only=True
    )

    class Meta:
        model = RequisitionItem
        fields = ["id", "catalogue_item", "catalogue_item_name", "quantity", "notes"]

    def validate_catalogue_item(self, item):
        if not item.is_active:
            raise serializers.ValidationError("This catalogue item is not active.")
        return item

    def validate_quantity(self, value):
        if value < 1:
            raise serializers.ValidationError("Quantity must be at least 1.")
        return value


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
            # Set by the Department Head when the request is returned for
            # revision (DH-006); the requester reads it, never writes it.
            "return_reason",
            "returned_at",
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
            if request_type and item["catalogue_item"].type != request_type:
                raise serializers.ValidationError(
                    {
                        "items": (
                            f"'{item['catalogue_item'].name}' is not a "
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


class ApprovalHistorySerializer(serializers.Serializer):
    requisition = serializers.IntegerField()
    title = serializers.CharField()
    current_stage = serializers.CharField(allow_null=True)
    pending_approvers = PendingApproverSerializer(many=True)
    history = ApprovalHistoryEntrySerializer(many=True)
