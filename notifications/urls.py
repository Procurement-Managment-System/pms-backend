from rest_framework.routers import DefaultRouter

from .views import (
    NotificationRuleViewSet,
    NotificationTemplateViewSet,
    NotificationViewSet,
)

router = DefaultRouter()
router.register("notification-templates", NotificationTemplateViewSet, basename="notificationtemplate")
router.register("notification-rules", NotificationRuleViewSet, basename="notificationrule")
router.register("notifications", NotificationViewSet, basename="notification")

urlpatterns = router.urls
