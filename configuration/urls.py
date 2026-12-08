from django.urls import path
from .route_handoff import RouteHandoffCorrectionView
from .archive_views import ArchiveStorageStatusView
from .budget_item_views import BudgetItemListView
from .organisation_imports import OrganisationImportPreviewView, OrganisationImportSubmitView
from .budget_documents import (
    BudgetDocumentOptionsView, BudgetDocumentExtractView, BudgetDocumentTemplateView, BudgetSubmissionListView,
    BudgetSubmissionReviewView, BudgetSubmissionDownloadView,
)


from .views import (
    ArchiveDocumentListView,
    ArchiveDocumentActionView,
    DocumentTemplateUploadView,
    DocumentTemplateDownloadView,
    DocumentTemplateGenerateView,
    ConfigurationOverviewView,
    EscalationRuleDetailView,
    EscalationRuleListCreateView,
    FinancialPeriodDetailView,
    FinancialPeriodListCreateView,
    ProcurementRuleDetailView,
    ProcurementRuleListCreateView,
    SystemSettingDetailView,
    SystemSettingListCreateView,
    WorkflowRouteDetailView,
    WorkflowRouteListCreateView,
    WorkflowRouteStageDetailView,
    WorkflowRouteStageListCreateView,
    ConfigurationWorkspaceView,
    ConfigurationCodeView,
    ConfigurationChangeListView,
    ConfigurationChangeDetailView,
    ConfigurationChangeReviewView,
    ConfigurationRouteSimulationView,
    ConfigurationNotificationPreviewView,
    RetentionPolicyDetailView,
    RetentionPolicyListCreateView,
    ArchiveRequisitionListView,
    ArchiveEligibleRequisitionListView,
    ArchiveRequisitionDetailView,
    ArchiveRequisitionView,
    RestoreRequisitionView,
)

urlpatterns = [
    path("archive/storage/", ArchiveStorageStatusView.as_view(), name="archive-storage-status"),
    path("archive/documents/", ArchiveDocumentListView.as_view(), name="archive-document-list"),
    path("archive/documents/<int:pk>/<str:action>/", ArchiveDocumentActionView.as_view(), name="archive-document-action"),
    path("budget-items/", BudgetItemListView.as_view(), name="budget-item-list"),
    path("configuration/organisation-import/preview/", OrganisationImportPreviewView.as_view(), name="organisation-import-preview"),
    path("configuration/organisation-import/submit/", OrganisationImportSubmitView.as_view(), name="organisation-import-submit"),
    path("budget-submissions/options/", BudgetDocumentOptionsView.as_view(), name="budget-submission-options"),
    path("budget-submissions/template/", BudgetDocumentTemplateView.as_view(), name="budget-submission-template"),
    path("budget-submissions/extract/", BudgetDocumentExtractView.as_view(), name="budget-submission-extract"),
    path("budget-submissions/", BudgetSubmissionListView.as_view(), name="budget-submission-list"),
    path("budget-submissions/<int:pk>/review/", BudgetSubmissionReviewView.as_view(), name="budget-submission-review"),
    path("budget-submissions/<int:pk>/download/", BudgetSubmissionDownloadView.as_view(), name="budget-submission-download"),
    path("configuration/document-templates/", DocumentTemplateUploadView.as_view(), name="document-template-upload"),
    path("configuration/document-templates/<int:pk>/download/", DocumentTemplateDownloadView.as_view(), name="document-template-download"),
    path("configuration/document-templates/generate/", DocumentTemplateGenerateView.as_view(), name="document-template-generate"),
    path("configuration/codes/", ConfigurationCodeView.as_view(), name="configuration-code"),
    path(
        "financial-periods/",
        FinancialPeriodListCreateView.as_view(),
        name="financialperiod-list",
    ),
    path(
        "financial-periods/<int:pk>/",
        FinancialPeriodDetailView.as_view(),
        name="financialperiod-detail",
    ),
    path(
        "configuration/notification-preview/",
        ConfigurationNotificationPreviewView.as_view(),
        name="configuration-notification-preview",
    ),
    path(
        "configuration/workspace/",
        ConfigurationWorkspaceView.as_view(),
        name="configuration-workspace",
    ),
    path(
        "configuration/changes/",
        ConfigurationChangeListView.as_view(),
        name="configuration-change-list",
    ),
    path(
        "configuration/changes/<int:pk>/",
        ConfigurationChangeDetailView.as_view(),
        name="configuration-change-detail",
    ),
    path(
        "configuration/changes/<int:pk>/review/",
        ConfigurationChangeReviewView.as_view(),
        name="configuration-change-review",
    ),
    path(
        "configuration/simulate/",
        ConfigurationRouteSimulationView.as_view(),
        name="configuration-simulate",
    ),
    path(
        "configuration/overview/",
        ConfigurationOverviewView.as_view(),
        name="configuration-overview",
    ),
    path(
        "system-settings/",
        SystemSettingListCreateView.as_view(),
        name="systemsetting-list",
    ),
    path(
        "system-settings/<int:pk>/",
        SystemSettingDetailView.as_view(),
        name="systemsetting-detail",
    ),
    path(
        "retention-policies/",
        RetentionPolicyListCreateView.as_view(),
        name="retention-policy-list",
    ),
    path(
        "retention-policies/<int:pk>/",
        RetentionPolicyDetailView.as_view(),
        name="retention-policy-detail",
    ),
    path(
        "archive/requisitions/",
        ArchiveRequisitionListView.as_view(),
        name="archive-requisition-list",
    ),
    path(
        "archive/requisitions/eligible/",
        ArchiveEligibleRequisitionListView.as_view(),
        name="archive-requisition-eligible-list",
    ),
    path(
        "archive/requisitions/<int:pk>/",
        ArchiveRequisitionDetailView.as_view(),
        name="archive-requisition-detail",
    ),
    path(
        "archive/requisitions/<int:pk>/archive/",
        ArchiveRequisitionView.as_view(),
        name="archive-requisition",
    ),
    path(
        "archive/requisitions/<int:pk>/restore/",
        RestoreRequisitionView.as_view(),
        name="restore-requisition",
    ),
    path(
        "procurement-rules/",
        ProcurementRuleListCreateView.as_view(),
        name="procurementrule-list",
    ),
    path(
        "procurement-rules/<int:pk>/",
        ProcurementRuleDetailView.as_view(),
        name="procurementrule-detail",
    ),
    path(
        "workflow-routes/",
        WorkflowRouteListCreateView.as_view(),
        name="workflowroute-list",
    ),
    path(
        "workflow-routes/<int:pk>/",
        WorkflowRouteDetailView.as_view(),
        name="workflowroute-detail",
    ),
    path("workflow-routes/<int:pk>/correct-handoff/", RouteHandoffCorrectionView.as_view(), name="workflowroute-correct-handoff"),
    path(
        "workflow-route-stages/",
        WorkflowRouteStageListCreateView.as_view(),
        name="workflowroutestage-list",
    ),
    path(
        "workflow-route-stages/<int:pk>/",
        WorkflowRouteStageDetailView.as_view(),
        name="workflowroutestage-detail",
    ),
    path(
        "escalation-rules/",
        EscalationRuleListCreateView.as_view(),
        name="escalationrule-list",
    ),
    path(
        "escalation-rules/<int:pk>/",
        EscalationRuleDetailView.as_view(),
        name="escalationrule-detail",
    ),
]
