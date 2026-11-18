from rest_framework import serializers

from .models import ApprovalLevel, ApprovalRule, Delegation


class ApprovalLevelSerializer(serializers.ModelSerializer):
    class Meta:
        model = ApprovalLevel
        fields = [
            "id",
            "name",
            "order",
            "role",
            "description",
            "approval_limit",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]
        extra_kwargs = {
            "approval_limit": {
                "help_text": (
                    "Maximum request total this level may approve. Null means no amount cap. "
                    "Approval still advances through all configured route stages."
                ),
            },
        }

    def validate_approval_limit(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Approval limit cannot be negative.")
        return value


class ApprovalRuleSerializer(serializers.ModelSerializer):
    level_name = serializers.CharField(source="level.name", read_only=True)
    procurement_method_display = serializers.CharField(
        source="get_procurement_method_display", read_only=True
    )

    class Meta:
        model = ApprovalRule
        fields = [
            "id",
            "name",
            "level",
            "level_name",
            "procurement_method",
            "procurement_method_display",
            "min_amount",
            "max_amount",
            "required_approvals",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        min_amount = attrs.get("min_amount", getattr(self.instance, "min_amount", 0))
        max_amount = attrs.get(
            "max_amount", getattr(self.instance, "max_amount", None)
        )
        if max_amount is not None and max_amount < min_amount:
            raise serializers.ValidationError(
                {"max_amount": "Maximum amount cannot be less than minimum amount."}
            )
        return attrs


class DelegationSerializer(serializers.ModelSerializer):
    delegator_name = serializers.CharField(
        source="delegator.get_full_name", read_only=True
    )
    delegate_name = serializers.CharField(
        source="delegate.get_full_name", read_only=True
    )

    class Meta:
        model = Delegation
        fields = [
            "id",
            "delegator",
            "delegator_name",
            "delegate",
            "delegate_name",
            "scope",
            "start_date",
            "end_date",
            "reason",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate(self, attrs):
        delegator = attrs.get("delegator", getattr(self.instance, "delegator", None))
        delegate = attrs.get("delegate", getattr(self.instance, "delegate", None))
        start_date = attrs.get(
            "start_date", getattr(self.instance, "start_date", None)
        )
        end_date = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if delegator and delegate and delegator == delegate:
            raise serializers.ValidationError(
                {"delegate": "A user cannot delegate to themselves."}
            )
        if start_date and end_date and end_date < start_date:
            raise serializers.ValidationError(
                {"end_date": "End date cannot be before the start date."}
            )
        if delegator and start_date and end_date and attrs.get('is_active', getattr(self.instance, 'is_active', True)):
            from django.db.models import Q
            scope = attrs.get('scope', getattr(self.instance, 'scope', '')).strip()
            overlaps = Delegation.objects.filter(delegator=delegator, is_active=True,
                start_date__lte=end_date, end_date__gte=start_date).exclude(pk=getattr(self.instance, 'pk', None))
            if scope.lower() not in {'', 'all schools', 'all approvals'}:
                overlaps = overlaps.filter(Q(scope__iexact=scope) | Q(scope__in=['', 'All schools', 'All approvals']))
            if overlaps.exists():
                raise serializers.ValidationError({'start_date': 'This user already has a covering user for these dates and school.'})
        return attrs
