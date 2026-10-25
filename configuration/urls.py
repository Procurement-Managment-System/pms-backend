from django.urls import path


from .views import (
    ConfigurationOverviewView,
    EscalationRuleDetailView,
    EscalationRuleListCreateView,
    ProcurementRuleDetailView,
    ProcurementRuleListCreateView,
    SystemSettingDetailView,
    SystemSettingListCreateView,
    WorkflowRouteDetailView,
    WorkflowRouteListCreateView,
    WorkflowRouteStageDetailView,
    WorkflowRouteStageListCreateView,
    ConfigurationWorkspaceView,
    ConfigurationChangeListView,
    ConfigurationChangeDetailView,
    ConfigurationChangeReviewView,
    ConfigurationRouteSimulationView,
)

urlpatterns = [
    path("configuration/workspace/", ConfigurationWorkspaceView.as_view(), name="configuration-workspace"),
    path("configuration/changes/", ConfigurationChangeListView.as_view(), name="configuration-change-list"),
    path("configuration/changes/<int:pk>/", ConfigurationChangeDetailView.as_view(), name="configuration-change-detail"),
    path("configuration/changes/<int:pk>/review/", ConfigurationChangeReviewView.as_view(), name="configuration-change-review"),
    path("configuration/simulate/", ConfigurationRouteSimulationView.as_view(), name="configuration-simulate"),
    path("configuration/overview/", ConfigurationOverviewView.as_view(), name="configuration-overview"),
    path("system-settings/", SystemSettingListCreateView.as_view(), name="systemsetting-list"),
    path("system-settings/<int:pk>/", SystemSettingDetailView.as_view(), name="systemsetting-detail"),
    path("procurement-rules/", ProcurementRuleListCreateView.as_view(), name="procurementrule-list"),
    path("procurement-rules/<int:pk>/", ProcurementRuleDetailView.as_view(), name="procurementrule-detail"),
    path("workflow-routes/", WorkflowRouteListCreateView.as_view(), name="workflowroute-list"),
    path("workflow-routes/<int:pk>/", WorkflowRouteDetailView.as_view(), name="workflowroute-detail"),
    path("workflow-route-stages/", WorkflowRouteStageListCreateView.as_view(), name="workflowroutestage-list"),
    path("workflow-route-stages/<int:pk>/", WorkflowRouteStageDetailView.as_view(), name="workflowroutestage-detail"),
    path("escalation-rules/", EscalationRuleListCreateView.as_view(), name="escalationrule-list"),
    path("escalation-rules/<int:pk>/", EscalationRuleDetailView.as_view(), name="escalationrule-detail"),
]
