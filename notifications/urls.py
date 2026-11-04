from django.urls import path

from .views import (
    NotificationDetailView,
    NotificationListView,
    NotificationReadAllView,
    NotificationReadView,
    NotificationOpenView,
    FinanceNotificationListView,
    FinanceNotificationDetailView,
    FinanceNotificationReadView,
    FinanceNotificationReadAllView,
    FinanceNotificationOpenView,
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
    path("notifications/<int:pk>/open/", NotificationOpenView.as_view(), name="notification-open"),
]

finance_urlpatterns = [
    path("notifications/", FinanceNotificationListView.as_view(), name="finance-notification-list"),
    path("notifications/read-all/", FinanceNotificationReadAllView.as_view(), name="finance-notification-read-all"),
    path("notifications/<int:pk>/", FinanceNotificationDetailView.as_view(), name="finance-notification-detail"),
    path("notifications/<int:pk>/read/", FinanceNotificationReadView.as_view(), name="finance-notification-read"),
    path("notifications/<int:pk>/open/", FinanceNotificationOpenView.as_view(), name="finance-notification-open"),
]
