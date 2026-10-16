from rest_framework import serializers

from .models import Requisition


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
            "submitted_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "requester",
            "status",
            "workflow_route",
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
