from django.urls import path

from .auditor_api import (
    AuditDocumentDownloadView, AuditExceptionDetailView, AuditExceptionListCreateView,
    AuditEvidenceUploadView, AuditEvidenceDownloadView, AuditFindingDetailView, AuditFindingListCreateView,
    AuditFinancialRecordsView, AuditFormOptionsView, AuditRecordDetailView, AuditRecordListView,
)

from .issues_api import (
    AuditIssueCloseView,
    AuditIssueDetailView,
    AuditIssueFollowUpView,
    AuditIssueListCreateView,
    AuditIssueReplyView,
)
from .requests_api import AuditRequestHistoryExportView, AuditRequestHistoryView, AuditRequestPanelView
from .views import (
    AuditLogDetailView,
    AuditLogListView,
    AuditRoleCountsView,
    AuditorOverviewView,
    FinanceAuditLogDetailView,
    FinanceAuditLogListView,
)

urlpatterns = [
    path("audit-logs/", AuditLogListView.as_view(), name="audit-log-list"),
    path("audit-logs/<int:pk>/", AuditLogDetailView.as_view(), name="audit-log-detail"),
    path("audit-logs/role-counts/", AuditRoleCountsView.as_view(), name="audit-role-counts"),
    path("finance/audit-logs/", FinanceAuditLogListView.as_view(), name="finance-audit-log-list"),
    path("finance/audit-logs/<int:pk>/", FinanceAuditLogDetailView.as_view(), name="finance-audit-log-detail"),
    path("audit/overview/", AuditorOverviewView.as_view(), name="auditor-overview"),
    path("audit/records/", AuditRecordListView.as_view(), name="audit-record-list"),
    path("audit/records/<str:record_type>/<int:pk>/", AuditRecordDetailView.as_view(), name="audit-record-detail"),
    path("audit/documents/<int:pk>/download/", AuditDocumentDownloadView.as_view(), name="audit-document-download"),
    path("audit/requests/<int:pk>/", AuditRequestPanelView.as_view(), name="audit-request-panel"),
    path("audit/requests/<int:pk>/history/", AuditRequestHistoryView.as_view(), name="audit-request-history"),
    path("audit/requests/<int:pk>/history/export/", AuditRequestHistoryExportView.as_view(), name="audit-request-history-export"),
    path("audit/issues/", AuditIssueListCreateView.as_view(), name="audit-issue-list"),
    path("audit/issues/<int:pk>/", AuditIssueDetailView.as_view(), name="audit-issue-detail"),
    path("audit/issues/<int:pk>/reply/", AuditIssueReplyView.as_view(), name="audit-issue-reply"),
    path("audit/issues/<int:pk>/follow-up/", AuditIssueFollowUpView.as_view(), name="audit-issue-follow-up"),
    path("audit/issues/<int:pk>/close/", AuditIssueCloseView.as_view(), name="audit-issue-close"),
    path("audit/financial-records/", AuditFinancialRecordsView.as_view(), name="audit-financial-summary"),
    path("audit/financial-records/<str:section>/", AuditFinancialRecordsView.as_view(), name="audit-financial-section"),
    path("audit/form-options/", AuditFormOptionsView.as_view(), name="audit-form-options"),
    path("audit/findings/", AuditFindingListCreateView.as_view(), name="audit-finding-list"),
    path("audit/findings/<int:pk>/", AuditFindingDetailView.as_view(), name="audit-finding-detail"),
    path("audit/exceptions/", AuditExceptionListCreateView.as_view(), name="audit-exception-list"),
    path("audit/exceptions/<int:pk>/", AuditExceptionDetailView.as_view(), name="audit-exception-detail"),
    path("audit/evidence/", AuditEvidenceUploadView.as_view(), name="audit-evidence-upload"),
    path("audit/evidence/<int:pk>/download/", AuditEvidenceDownloadView.as_view(), name="audit-evidence-download"),
]
