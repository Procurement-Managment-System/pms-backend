from django.urls import path

from .views import AuditLogDetailView, AuditLogListView, FinanceAuditLogListView

urlpatterns = [
    path("audit-logs/", AuditLogListView.as_view(), name="audit-log-list"),
    path("audit-logs/<int:pk>/", AuditLogDetailView.as_view(), name="audit-log-detail"),
    path("finance/audit-logs/", FinanceAuditLogListView.as_view(), name="finance-audit-log-list"),
]
