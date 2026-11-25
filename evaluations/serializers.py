from django.core.validators import MinValueValidator, MaxValueValidator
from rest_framework import serializers

from .models import (
    EvaluationCommitteeMember,
    EvaluationAccessToken,
    SupplierEvaluation,
    EvaluationConflictOfInterestDeclaration,
    TechnicalSubmissionScore,
    CommercialSubmissionScore,
    BoardMember,
    BoardMeeting,
    BoardMeetingAgendaItem,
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


class BoardMemberSerializer(serializers.ModelSerializer):
    """Serializer for BoardMember model."""

    user_name = serializers.CharField(source="user.get_full_name", read_only=True)
    user_email = serializers.CharField(source="user.email", read_only=True)
    email = serializers.EmailField(required=False)

    class Meta:
        model = BoardMember
        fields = [
            "id",
            "user",
            "user_name",
            "user_email",
            "role",
            "email",
            "phone",
            "is_active",
            "appointed_at",
            "notes",
        ]
        read_only_fields = ["id", "appointed_at"]

    def validate(self, attrs):
        user = attrs.get("user") or getattr(self.instance, "user", None)
        email = (attrs.get("email") or (getattr(self.instance, "email", "") or "")).strip()
        if not email and user is not None:
            email = user.email
        if not email:
            raise serializers.ValidationError({"email": "An email address is required."})
        matches = BoardMember.objects.filter(email__iexact=email)
        if self.instance is not None:
            matches = matches.exclude(pk=self.instance.pk)
        if matches.exists():
            raise serializers.ValidationError(
                {"email": "A board member with this email already exists."}
            )
        attrs["email"] = email.lower()
        return attrs


class BoardMeetingSerializer(serializers.ModelSerializer):
    """Serializer for BoardMeeting model."""

    created_by_name = serializers.CharField(source="created_by.get_full_name", read_only=True)

    class Meta:
        model = BoardMeeting
        fields = [
            "id",
            "title",
            "description",
            "date",
            "status",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_by", "created_at", "updated_at"]


class BoardMeetingAgendaItemSerializer(serializers.ModelSerializer):
    """Serializer for BoardMeetingAgendaItem model."""
    
    requisition_title = serializers.CharField(source="requisition.title", read_only=True)
    requisition_id = serializers.CharField(source="requisition.id", read_only=True)
    voted_by_names = serializers.SerializerMethodField()

    class Meta:
        model = BoardMeetingAgendaItem
        fields = [
            "id",
            "board_meeting",
            "title",
            "description",
            "requisition",
            "requisition_id",
            "requisition_title",
            "status",
            "vote_result",
            "voted_by",
            "voted_by_names",
            "created_at",
            "updated_at",
        ]

    def get_voted_by_names(self, obj):
        return [
            user.get_full_name() or user.username
            for user in obj.voted_by.all()
        ]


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


class BoardRequisitionSerializer(serializers.Serializer):
    """A procurement request awaiting a Board decision (BRD-001)."""

    id = serializers.IntegerField()
    title = serializers.CharField()
    status = serializers.CharField()
    department = serializers.SerializerMethodField()
    requester = serializers.SerializerMethodField()
    total = serializers.SerializerMethodField()
    submitted_at = serializers.DateTimeField(allow_null=True)
    board_level = serializers.SerializerMethodField()
    requires_board_attention = serializers.SerializerMethodField()
    required_date = serializers.DateField(allow_null=True)
    assignment = serializers.SerializerMethodField()
    deadline = serializers.SerializerMethodField()

    def get_department(self, obj):
        return obj.department.name if obj.department_id else None

    def get_requester(self, obj):
        if obj.requester_id is None:
            return None
        return obj.requester.get_full_name() or obj.requester.username

    def get_total(self, obj):
        return getattr(obj, "board_total", "0.00")

    def get_board_level(self, obj):
        return getattr(obj, "board_level_name", None)

    def get_requires_board_attention(self, obj):
        return True

    def get_assignment(self, obj):
        return self.context.get("board_assignment", [])

    def get_deadline(self, obj):
        return getattr(obj, "board_deadline", None)


class BoardDecisionSerializer(serializers.Serializer):
    """Approve or reject a board-attention requisition."""

    decision = serializers.ChoiceField(choices=["approved", "rejected", "clarification"])
    comment = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if attrs["decision"] in {"rejected", "clarification"} and not attrs.get("comment", "").strip():
            raise serializers.ValidationError(
                {"comment": "A reason is required for rejection or clarification."}
            )
        return attrs
