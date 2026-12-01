from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .finance_escalations import escalation_is_pending, escalation_level
from .models import FinanceEscalation
from .serializers import RequisitionReviewDetailSerializer, RequisitionSerializer


class FinanceEscalationInputSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=10, max_length=500)


class FinanceEscalationSerializer(serializers.ModelSerializer):
    escalated_by_name = serializers.SerializerMethodField()
    escalated_at = serializers.DateTimeField(source="created_at", read_only=True)
    still_pending = serializers.SerializerMethodField()

    class Meta:
        model = FinanceEscalation
        fields = ("id", "reason", "escalated_by_name", "escalated_at", "still_pending")
        read_only_fields = fields

    def get_escalated_by_name(self, obj) -> str:
        user = obj.escalated_by
        return (user.get_full_name().strip() or user.get_username()) if user else ""

    def get_still_pending(self, obj) -> bool:
        return escalation_is_pending(obj)


class FinanceReviewSerializer(RequisitionSerializer):
    escalation = serializers.SerializerMethodField()
    can_escalate = serializers.SerializerMethodField()
    finance_outcome = serializers.SerializerMethodField()

    class Meta(RequisitionSerializer.Meta):
        fields = RequisitionSerializer.Meta.fields + ["escalation", "can_escalate", "finance_outcome"]

    def get_finance_outcome(self, obj) -> str:
        from core.permissions import FINANCE_ROLE_PATTERN
        from .services import approval_level_for_user, is_finance_level
        if obj.status == 'RETURNED_FOR_REVISION':
            return 'Returned'
        if obj.status == 'REJECTED':
            return 'Rejected'
        user = getattr(self.context.get('request'), 'user', None)
        if is_finance_level(approval_level_for_user(user, obj)):
            return 'In Review'
        if obj.reviews.filter(level__role__iregex=FINANCE_ROLE_PATTERN, decision='approved').exists():
            return 'Approved'
        return 'In Review'

    def latest_escalation(self, obj):
        escalations = getattr(obj, "review_escalations", None)
        if escalations is not None:
            return escalations[0] if escalations else None
        return obj.finance_escalations.select_related("escalated_by").order_by("-submission_at").first()

    @extend_schema_field(FinanceEscalationSerializer(allow_null=True))
    def get_escalation(self, obj):
        escalation = self.latest_escalation(obj)
        return FinanceEscalationSerializer(escalation).data if escalation else None

    def get_can_escalate(self, obj) -> bool:
        escalation = self.latest_escalation(obj)
        if escalation and escalation.submission_at == obj.submitted_at:
            return False
        user = getattr(self.context.get("request"), "user", None)
        return escalation_level(user, obj) is not None


class FinanceBudgetQueueSerializer(serializers.ModelSerializer):
    requester_name = serializers.SerializerMethodField()
    department_name = serializers.CharField(source='department.name', read_only=True)
    current_level_name = serializers.CharField(source='current_level.name', read_only=True, allow_null=True)
    can_review = serializers.BooleanField(default=True, read_only=True)

    class Meta:
        model = RequisitionSerializer.Meta.model
        fields = ('id', 'title', 'status', 'requester', 'requester_name', 'department_name', 'current_level_name', 'can_review')

    def get_requester_name(self, obj) -> str:
        return obj.requester.get_full_name().strip() or obj.requester.get_username()


class FinanceReviewDetailSerializer(RequisitionReviewDetailSerializer, FinanceReviewSerializer):
    class Meta(RequisitionReviewDetailSerializer.Meta):
        fields = RequisitionReviewDetailSerializer.Meta.fields + ["escalation", "can_escalate", "finance_outcome"]


def finance_review_schema(component):
    """Extend existing requisition schemas with the two Finance-only fields."""
    return {
        "allOf": [
            {"$ref": f"#/components/schemas/{component}"},
            {
                "type": "object",
                "properties": {
                    "escalation": {
                        "nullable": True,
                        "allOf": [{"$ref": "#/components/schemas/FinanceEscalation"}],
                    },
                    "can_escalate": {"type": "boolean"},
                    "finance_outcome": {"type": "string", "enum": ["In Review", "Approved", "Returned", "Rejected"]},
                },
                "required": ["escalation", "can_escalate", "finance_outcome"],
            },
        ],
    }
