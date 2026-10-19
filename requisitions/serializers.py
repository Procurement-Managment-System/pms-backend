from rest_framework import serializers

from .models import Requisition, SpecificationDelegation


class RequisitionSerializer(serializers.ModelSerializer):
    requester = serializers.PrimaryKeyRelatedField(read_only=True)
    request_type_display = serializers.CharField(
        source="get_request_type_display", read_only=True
    )
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    workflow_route_name = serializers.CharField(
        source="workflow_route.name", read_only=True, default=None
    )

    class Meta:
        model = Requisition
        fields = [
            "id",
            "requester",
            "title",
            "request_type",
            "request_type_display",
            "status",
            "status_display",
            "is_emergency",
            "emergency_justification",
            "workflow_route",
            "workflow_route_name",
            "technical_specifications",
            "submitted_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "requester",
            "status",
            "workflow_route",
            # Only the assigned delegate may change the specifications, via
            # the dedicated technical specification endpoint (REQ-06).
            "technical_specifications",
            "submitted_at",
            "created_at",
            "updated_at",
        ]

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Title cannot be blank.")
        return title

    def validate(self, attrs):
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
        return attrs


class RequisitionPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = RequisitionSerializer(many=True)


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
        delegated_by = attrs.get(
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
