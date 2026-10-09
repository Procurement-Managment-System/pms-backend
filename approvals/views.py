from rest_framework.viewsets import ModelViewSet

from audit.mixins import AuditedViewSetMixin
from core.permissions import IsAdminOrReadOnly

from .models import ApprovalLevel, ApprovalRule, Delegation
from .serializers import (
    ApprovalLevelSerializer,
    ApprovalRuleSerializer,
    DelegationSerializer,
)


class ApprovalLevelViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = ApprovalLevel.objects.all()
    serializer_class = ApprovalLevelSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "approvals"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        return queryset


class ApprovalRuleViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = ApprovalRule.objects.select_related("level")
    serializer_class = ApprovalRuleSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "approvals"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        method = self.request.query_params.get("procurement_method")
        if method:
            queryset = queryset.filter(procurement_method=method)
        level = self.request.query_params.get("level")
        if level:
            queryset = queryset.filter(level_id=level)
        return queryset


class DelegationViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = Delegation.objects.select_related("delegator", "delegate")
    serializer_class = DelegationSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "approvals"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        delegator = self.request.query_params.get("delegator")
        if delegator:
            queryset = queryset.filter(delegator_id=delegator)
        delegate = self.request.query_params.get("delegate")
        if delegate:
            queryset = queryset.filter(delegate_id=delegate)
        return queryset
