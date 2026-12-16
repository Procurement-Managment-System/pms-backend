from rest_framework import serializers

from .models import Delivery
from requisitions.work_activity import RecordActivityMixin


class DeliverySerializer(RecordActivityMixin, serializers.ModelSerializer):
    requisition_title = serializers.CharField(
        source="requisition.title", read_only=True
    )
    requisition_status = serializers.CharField(
        source="requisition.status", read_only=True
    )
    requisition_status_display = serializers.CharField(
        source="requisition.get_status_display", read_only=True
    )
    verification_display = serializers.CharField(
        source="get_verification_display", read_only=True
    )
    recorded_by = serializers.PrimaryKeyRelatedField(read_only=True)
    verified_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Delivery
        fields = [
            "work_activity",
            "id",
            "requisition",
            "requisition_title",
            "requisition_status",
            "requisition_status_display",
            "recorded_by",
            "delivered_at",
            "notes",
            "verification",
            "verification_display",
            "problem_report",
            "verified_at",
            "verified_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class DeliveryPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = DeliverySerializer(many=True)


class DeliveryRecordSerializer(serializers.Serializer):
    delivered_at = serializers.DateTimeField(required=False)
    notes = serializers.CharField(required=False, allow_blank=True)


class DeliveryProblemSerializer(serializers.Serializer):
    problem = serializers.CharField()


class DeliveryErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()
