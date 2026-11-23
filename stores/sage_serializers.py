from rest_framework import serializers

from .models import SageSyncRecord


class SageSyncRecordSerializer(serializers.ModelSerializer):
    receipt_number = serializers.CharField(source="receipt.number", read_only=True)

    class Meta:
        model = SageSyncRecord
        fields = (
            "id", "receipt", "receipt_number", "status", "sync_method", "attempts",
            "last_message", "last_error", "last_attempt_at", "external_reference",
            "payload_version", "idempotency_key", "synced_by", "synced_at",
            "created_at", "updated_at",
        )
        read_only_fields = fields


class SageSyncDetailSerializer(SageSyncRecordSerializer):
    class Meta(SageSyncRecordSerializer.Meta):
        fields = (*SageSyncRecordSerializer.Meta.fields, "payload")
        read_only_fields = fields


class SageSyncFilterSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=SageSyncRecord.Status.choices, required=False)
    receipt_number = serializers.CharField(required=False, max_length=32)


class SageSyncExportSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=SageSyncRecord.Status.choices, default=SageSyncRecord.Status.PENDING)
    format = serializers.ChoiceField(choices=("csv", "json"), default="csv")


class SageMarkSyncedSerializer(serializers.Serializer):
    external_reference = serializers.CharField(max_length=255)
    note = serializers.CharField(required=False, allow_blank=True, default="")


class SageSyncErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()
