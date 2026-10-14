from django.urls import path

from .views import (
    ApprovalLevelDetailView,
    ApprovalLevelListCreateView,
    ApprovalRuleDetailView,
    ApprovalRuleListCreateView,
    DelegationDetailView,
    DelegationListCreateView,
)

urlpatterns = [
    path("approval-levels/", ApprovalLevelListCreateView.as_view(), name="approvallevel-list"),
    path("approval-levels/<int:pk>/", ApprovalLevelDetailView.as_view(), name="approvallevel-detail"),
    path("approval-rules/", ApprovalRuleListCreateView.as_view(), name="approvalrule-list"),
    path("approval-rules/<int:pk>/", ApprovalRuleDetailView.as_view(), name="approvalrule-detail"),
    path("delegations/", DelegationListCreateView.as_view(), name="delegation-list"),
    path("delegations/<int:pk>/", DelegationDetailView.as_view(), name="delegation-detail"),
]