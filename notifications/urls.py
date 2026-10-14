from django.urls import path

from .views import (
    NotificationDetailView,
    NotificationListView,
    NotificationReadAllView,
    NotificationReadView,
    NotificationRuleDetailView,
    NotificationRuleListView,
    NotificationTemplateDetailView,
    NotificationTemplateListView,
)

urlpatterns = [
    path("notification-templates/", NotificationTemplateListView.as_view(), name="notification-template-list"),
    path("notification-templates/<int:pk>/", NotificationTemplateDetailView.as_view(), name="notification-template-detail"),
    path("notification-rules/", NotificationRuleListView.as_view(), name="notification-rule-list"),
    path("notification-rules/<int:pk>/", NotificationRuleDetailView.as_view(), name="notification-rule-detail"),
    path("notifications/", NotificationListView.as_view(), name="notification-list"),
    path("notifications/read-all/", NotificationReadAllView.as_view(), name="notification-read-all"),
    path("notifications/<int:pk>/", NotificationDetailView.as_view(), name="notification-detail"),
    path("notifications/<int:pk>/read/", NotificationReadView.as_view(), name="notification-read"),
]