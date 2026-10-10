from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    ConfigurationOverviewView,
    EscalationRuleViewSet,
    ProcurementRuleViewSet,
    SystemSettingViewSet,
    WorkflowRouteStageViewSet,
    WorkflowRouteViewSet,
)

router = DefaultRouter()
router.register("system-settings", SystemSettingViewSet, basename="systemsetting")
router.register("procurement-rules", ProcurementRuleViewSet, basename="procurementrule")
router.register("workflow-routes", WorkflowRouteViewSet, basename="workflowroute")
router.register("workflow-stages", WorkflowRouteStageViewSet, basename="workflowroutestage")
router.register("escalation-rules", EscalationRuleViewSet, basename="escalationrule")

urlpatterns = [
    path(
        "configuration/overview/",
        ConfigurationOverviewView.as_view(),
        name="configuration-overview",
    ),
] + router.urls
