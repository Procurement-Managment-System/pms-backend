from pathlib import Path
from rest_framework import serializers
from .models import (
    Contract,
    ContractChange,
    ContractDocument,
    ContractEvent,
    ContractMilestone,
    ServiceEvidence,
)


def person(user):
    return (user.get_full_name() or user.get_username()) if user else "Not recorded"


def validate_document(value):
    if value.size > 10 * 1024 * 1024:
        raise serializers.ValidationError("Use a file smaller than 10 MB.")
    if Path(value.name).suffix.lower() not in {
        ".pdf",
        ".txt",
        ".docx",
        ".xlsx",
        ".csv",
        ".png",
        ".jpg",
        ".jpeg",
    }:
        raise serializers.ValidationError("Upload PDF, Word, Excel, CSV or an image.")
    return value


class ContractSerializer(serializers.ModelSerializer):
    pending_changes = serializers.IntegerField(read_only=True, default=0)
    pending_evidence = serializers.IntegerField(read_only=True, default=0)
    notice_days = serializers.IntegerField(min_value=1, max_value=365, default=30)
    reference = serializers.CharField(read_only=True)
    display_status = serializers.CharField(read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    department_name = serializers.CharField(source="department.name", read_only=True)
    added_by = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = [
            "id",
            "reference",
            "title",
            "supplier",
            "supplier_name",
            "department",
            "department_name",
            "kind",
            "value",
            "currency",
            "start_date",
            "end_date",
            "notice_days",
            "description",
            "obligations",
            "status",
            "display_status",
            "added_by",
            "created_at",
            "updated_at",
            "pending_changes",
            "pending_evidence",
        ]
        read_only_fields = ["status", "created_at", "updated_at"]

    def get_added_by(self, obj):
        return person(obj.created_by)

    def validate(self, attrs):
        start = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if start and end and end < start:
            raise serializers.ValidationError(
                {"end_date": "End date must be on or after start date."}
            )
        if attrs.get("value", 1) <= 0:
            raise serializers.ValidationError(
                {"value": "Enter a value greater than zero."}
            )
        if "currency" in attrs and attrs["currency"] != "UGX":
            raise serializers.ValidationError(
                {"currency": "Contracts are currently recorded in UGX."}
            )
        return attrs


class EventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = ContractEvent
        fields = ["id", "action", "reason", "changes", "actor_name", "created_at"]

    def get_actor_name(self, obj):
        return person(obj.actor)


class MilestoneSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContractMilestone
        fields = [
            "id",
            "title",
            "due_date",
            "obligation",
            "completed_at",
            "completion_notes",
        ]
        read_only_fields = ["completed_at", "completion_notes"]


class DocumentSerializer(serializers.ModelSerializer):
    added_by = serializers.SerializerMethodField()

    class Meta:
        model = ContractDocument
        fields = ["id", "title", "file", "uploaded_at", "added_by"]
        read_only_fields = ["uploaded_at"]

    def validate_file(self, value):
        return validate_document(value)

    def get_added_by(self, obj):
        return person(obj.uploaded_by)


class EvidenceSerializer(serializers.ModelSerializer):
    submitted_by_name = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ServiceEvidence
        fields = [
            "id",
            "title",
            "description",
            "delivered_on",
            "file",
            "status",
            "reason",
            "submitted_by_name",
            "reviewed_by_name",
            "reviewed_at",
            "created_at",
        ]
        read_only_fields = ["status", "reason", "reviewed_at", "created_at"]

    def validate_delivered_on(self, value):
        from django.utils import timezone
        from zoneinfo import ZoneInfo

        if value > timezone.localdate(timezone=ZoneInfo("Africa/Kampala")):
            raise serializers.ValidationError("Delivery date cannot be in the future.")
        return value

    def validate_file(self, value):
        return validate_document(value)

    def get_submitted_by_name(self, obj):
        return person(obj.submitted_by)

    def get_reviewed_by_name(self, obj):
        return person(obj.reviewed_by)


class ChangeSerializer(serializers.ModelSerializer):
    added_by = serializers.SerializerMethodField()

    class Meta:
        model = ContractChange
        fields = [
            "id",
            "kind",
            "reason",
            "proposed_end_date",
            "proposed_value",
            "status",
            "decision_reason",
            "added_by",
            "reviewed_at",
            "created_at",
        ]
        read_only_fields = ["status", "decision_reason", "reviewed_at", "created_at"]

    def get_added_by(self, obj):
        return person(obj.proposed_by)

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError("Explain why this change is needed.")
        return value.strip()

    def validate(self, attrs):
        contract = self.context["contract"]
        end = attrs.get("proposed_end_date")
        if attrs["kind"] in {"RENEWAL", "EXTENSION"} and (
            end is None or end <= contract.end_date
        ):
            raise serializers.ValidationError(
                {"proposed_end_date": "Choose a date after the current end date."}
            )
        if end and end < contract.start_date:
            raise serializers.ValidationError(
                {"proposed_end_date": "End date cannot precede the start date."}
            )
        if attrs.get("proposed_value") is not None and attrs["proposed_value"] <= 0:
            raise serializers.ValidationError(
                {"proposed_value": "Enter a positive value."}
            )
        if (
            attrs["kind"] == "VARIATION"
            and end is None
            and attrs.get("proposed_value") is None
        ):
            raise serializers.ValidationError(
                "Provide a revised value or end date for the variation."
            )
        return attrs
