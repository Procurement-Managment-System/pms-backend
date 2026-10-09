from rest_framework.routers import DefaultRouter

from .views import ApprovalLevelViewSet, ApprovalRuleViewSet, DelegationViewSet

router = DefaultRouter()
router.register("approval-levels", ApprovalLevelViewSet, basename="approvallevel")
router.register("approval-rules", ApprovalRuleViewSet, basename="approvalrule")
router.register("delegations", DelegationViewSet, basename="delegation")

urlpatterns = router.urls
