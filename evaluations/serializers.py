from django.core.validators import MinValueValidator, MaxValueValidator
from rest_framework import serializers

from .models import (
    EvaluationCommitteeMember,
    EvaluationAccessToken,
    SupplierEvaluation,
    EvaluationConflictOfInterestDeclaration,
    TechnicalSubmissionScore,
    CommercialSubmissionScore,
)


class EvaluationCommitteeMemberSerializer(serializers.ModelSerializer):
    """Serializer for evaluation committee members."""

    class Meta:
        model = EvaluationCommitteeMember
        fields = [
            "id",
            "email",
            "full_name",
            "phone",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_email(self, value):
        email = value.strip().lower()
        matches = EvaluationCommitteeMember.objects.filter(email__iexact=email)
        if self.instance is not None:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise serializers.ValidationError(
                "A committee member with this email already exists."
            )
        return email


class EvaluationAccessTokenSerializer(serializers.ModelSerializer):
    """Serializer for evaluation access tokens.

    The token value is write-only on create and never returned in responses
    after creation so it stays secret.
    """

    class Meta:
        model = EvaluationAccessToken
        fields = [
            "id",
            "committee_member",
            "token",
            "expires_at",
            "is_used",
            "created_at",
        ]
        read_only_fields = ["id", "token", "is_used", "created_at"]

    def validate_expires_at(self, value):
        from django.utils import timezone

        if value <= timezone.now():
            raise serializers.ValidationError(
                "Expiry must be in the future."
            )
        return value


class SupplierEvaluationSerializer(serializers.ModelSerializer):
    """Serializer for supplier evaluations submitted by committee members."""

    committee_member_name = serializers.CharField(
        source="committee_member.full_name", read_only=True
    )
    committee_member_email = serializers.CharField(
        source="committee_member.email", read_only=True
    )
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)

    class Meta:
        model = SupplierEvaluation
        fields = [
            "id",
            "committee_member",
            "committee_member_name",
            "committee_member_email",
            "supplier",
            "supplier_name",
            "evaluation_date",
            "criteria",
            "score",
            "recommendation",
            "notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "committee_member",
            "evaluation_date",
            "created_at",
            "updated_at",
        ]

    def validate_score(self, value):
        if value is None or value < 0 or value > 100:
            raise serializers.ValidationError("Score must be between 0 and 100.")
        return value

    def validate(self, attrs):
        request = self.context.get("request")
        if request and not self.instance:
            attrs["committee_member"] = request.evaluation_committee_member
        supplier = attrs.get("supplier")
        committee_member = attrs.get("committee_member")
        if supplier and committee_member:
            if SupplierEvaluation.objects.filter(
                committee_member=committee_member, supplier=supplier
            ).exists():
                raise serializers.ValidationError(
                    {
                        "supplier": "An evaluation for this supplier by this committee member already exists."
                    }
                )
        return attrs


class EvaluationConflictOfInterestDeclarationSerializer(serializers.ModelSerializer):
    """Serializer for evaluation conflict-of-interest declarations (EVA-002)."""

    committee_member_email = serializers.CharField(
        source="committee_member.email", read_only=True
    )
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)

    class Meta:
        model = EvaluationConflictOfInterestDeclaration
        fields = [
            "id",
            "committee_member",
            "committee_member_email",
            "supplier",
            "supplier_name",
            "declaration",
            "declared_at",
            "notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "committee_member_email",
            "supplier_name",
            "declared_at",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        request = self.context.get("request")
        if request and not self.instance:
            attrs["committee_member"] = request.evaluation_committee_member
        committee_member = attrs.get("committee_member")
        supplier = attrs.get("supplier")
        if committee_member and supplier:
            if EvaluationConflictOfInterestDeclaration.objects.filter(
                committee_member=committee_member, supplier=supplier
            ).exists():
                raise serializers.ValidationError(
                    "A conflict-of-interest declaration already exists for this committee member and supplier."
                )
        return attrs

class TechnicalSubmissionScoreSerializer(serializers.ModelSerializer):
    """Serializer for TechnicalSubmissionScore model."""
    committee_member_email = serializers.CharField(
        source="committee_member.email", read_only=True
    )
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)

    class Meta:
        model = TechnicalSubmissionScore
        fields = [
            "id",
            "committee_member",
            "committee_member_email",
            "supplier",
            "supplier_name",
            "technical_score",
            "weight",
            "score_choice",
            "criteria_assessed",
            "notes",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "committee_member_email",
            "supplier_name",
            "created_at",
            "updated_at",
        ]

    def validate_technical_score(self, value):
        if value is None or value < 0 or value > 100:
            raise serializers.ValidationError("Technical score must be between 0 and 100.")
        return value

    def validate_weight(self, value):
        if value is not None and (value < 0 or value > 100):
            raise serializers.ValidationError("Weight must be between 0 and 100.")
        return value

    def validate(self, attrs):
        request = self.context.get("request")
        if request and not self.instance:
            attrs["committee_member"] = request.evaluation_committee_member
        return attrs
class CommercialSubmissionScoreSerializer(serializers.ModelSerializer):
    """Serializer for CommercialSubmissionScore model."""
    committee_member_email = serializers.CharField(
        source="committee_member.email", read_only=True
    )
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    commercial_score = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Commercial pricing score out of 100.",
    )

    def validate_commercial_score(self, value):
        if value is None or value < 0 or value > 100:
            raise serializers.ValidationError("Commercial score must be between 0 and 100.")
        return value

    def validate_weight(self, value):
        if value is not None and (value < 0 or value > 100):
            raise serializers.ValidationError("Weight must be between 0 and 100.")
        return value

    class Meta:
        model = CommercialSubmissionScore
        fields = [
            "id",
            "committee_member",
            "committee_member_email",
            "supplier",
            "supplier_name",
            "commercial_score",
            "weight",
            "score_choice",
            "criteria_assessed",
            "notes",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "committee_member_email",
            "supplier_name",
            "created_at",
            "updated_at",
        ]



