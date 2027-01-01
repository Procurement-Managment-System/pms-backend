from django.urls import path
from .catalogue_workflow_api import (
    RoutingPreviewView, WorkflowQueueView, WorkflowDecisionHistoryView, WorkflowTaskView, WorkflowGroupView,
    WorkflowEscalationView, OrganisationBudgetView, OrganisationBudgetApprovalView, OrganisationBudgetDetailView,
)
from .quotation_files import QuotationCandidatesView, QuotationFilesView, QuotationFileDetailView, QuotationFileDownloadView
from .budget_exceptions import RequestBudgetExceptionView, BudgetExceptionQueueView
from .sourcing_downloads import SolicitationDownloadView, SupplierDocumentDownloadView, SupplierAttachmentDownloadView, SolicitationBatchView, SolicitationBatchPublishView, SolicitationOptionsView

from .views import (
    SolicitationListCreateView,
    SolicitationDetailView,
    SolicitationCloseView,
    SolicitationPublishView,
    SolicitationRetryView,
    SolicitationQuotesView,
    SupplierSolicitationView,
    SingleSourcePurchaseListCreateView,
    SingleSourcePurchaseDetailView,
    DepartmentBudgetView,
    MyRequisitionAttachmentDetailView,
    MyRequisitionAttachmentListCreateView,
    RequisitionAttachmentFileView,
    MyRequisitionDetailView,
    MyRequisitionListCreateView,
    MyRequisitionSubmitView,
    RequisitionApproveView,
    RequisitionAuthorizeExceptionView,
    RequisitionApprovalHistoryView,
    RequisitionDetailView,
    RequisitionFinanceBudgetValidationView,
    RequisitionListCreateView,
    RequisitionReceiveView,
    RequisitionRejectView,
    RequisitionReturnView,
    RequisitionReviewDetailView,
    RequisitionReviewListView,
    RequisitionReviewHistoryView,
    RequisitionSubmitView,
    RequisitionTrackingView,
    SpecificationDelegateView,
    SpecificationDelegationListView,
    TechnicalSpecificationView,
    RequisitionPurchaseOrderGenerateView,
    SolicitationClarificationListView,
    SolicitationClarificationRespondView,
    SolicitationStartEvaluationView,
    SolicitationAwardListCreateView,
    SolicitationAwardDetailView,
    SolicitationAwardFinalizeView,
    SolicitationAwardBudgetRevisionView,
    AwardBudgetRevisionQueueView,
)


from .clarifications import ClarificationView, RequisitionClarificationsView
from .messages import RequisitionMessagesView
from evaluations.committee_api import (
    CommitteeOverviewView, CommitteeCriteriaView, CommitteeAssignmentCreateView,
    CommitteeAssignmentActionView, CommitteeRecommendationView,
)

from .attachment_downloads import RequisitionAttachmentDownloadView, SolicitationQuoteAttachmentDownloadView
from .negotiations import ProcurementQuoteNegotiationView

urlpatterns = [
    path('catalogue-workflow/', WorkflowQueueView.as_view(), name='catalogue-workflow-queue'),
    path('catalogue-workflow/decisions/', WorkflowDecisionHistoryView.as_view(), name='catalogue-decision-history'),
    path('catalogue-review-tasks/<int:pk>/<str:action>/', WorkflowTaskView.as_view(), name='catalogue-review-task'),
    path('catalogue-approval-groups/<int:pk>/<str:action>/', WorkflowGroupView.as_view(), name='catalogue-approval-group'),
    path('catalogue-escalations/<int:pk>/decision/', WorkflowEscalationView.as_view(), name='catalogue-escalation-decision'),
    path('organisation-budgets/', OrganisationBudgetView.as_view(), name='organisation-budget-list'),
    path('organisation-budgets/<int:pk>/approve/', OrganisationBudgetApprovalView.as_view(), name='organisation-budget-approve'),
    path('organisation-budgets/<int:pk>/', OrganisationBudgetDetailView.as_view(), name='organisation-budget-detail'),
    path('<int:pk>/routing-preview/', RoutingPreviewView.as_view(), name='catalogue-routing-preview'),
    path('my/<int:pk>/routing-preview/', RoutingPreviewView.as_view(), name='my-catalogue-routing-preview'),
    path("quotation-files/items/", QuotationCandidatesView.as_view(), name="quotation-file-items"),
    path("quotation-files/", QuotationFilesView.as_view(), name="quotation-files"),
    path("quotation-files/<int:pk>/", QuotationFileDetailView.as_view(), name="quotation-file-detail"),
    path("quotation-files/<int:pk>/download/", QuotationFileDownloadView.as_view(), name="quotation-file-download"),
    path("solicitations/<int:pk>/committee/", CommitteeOverviewView.as_view(), name="solicitation-committee"),
    path("solicitations/<int:pk>/committee/criteria/", CommitteeCriteriaView.as_view(), name="solicitation-committee-criteria"),
    path("solicitations/<int:pk>/committee/assignments/", CommitteeAssignmentCreateView.as_view(), name="solicitation-committee-assignments"),
    path("solicitations/<int:pk>/committee/assignments/<int:aid>/resend/", CommitteeAssignmentActionView.as_view(), {"action": "resend"}, name="solicitation-committee-assignment-resend"),
    path("solicitations/<int:pk>/committee/assignments/<int:aid>/revoke/", CommitteeAssignmentActionView.as_view(), {"action": "revoke"}, name="solicitation-committee-assignment-revoke"),
    path("solicitations/<int:pk>/committee/recommendation/", CommitteeRecommendationView.as_view(), name="solicitation-committee-recommendation"),
    path("solicitations/<int:pk>/start-evaluation/", SolicitationStartEvaluationView.as_view(), name="solicitation-start-evaluation"),
    path("solicitations/<int:pk>/awards/", SolicitationAwardListCreateView.as_view(), name="solicitation-award-list"),
    path("solicitations/<int:pk>/awards/<int:award_id>/", SolicitationAwardDetailView.as_view(), name="solicitation-award-detail"),
    path("solicitations/<int:pk>/awards/<int:award_id>/finalize/", SolicitationAwardFinalizeView.as_view(), name="solicitation-award-finalize"),
    path("awards/budget-revisions/", AwardBudgetRevisionQueueView.as_view(), name="award-budget-revision-queue"),
    path("solicitations/<int:pk>/awards/<int:award_id>/budget-revision/", SolicitationAwardBudgetRevisionView.as_view(), name="solicitation-award-budget-revision"),
    path("solicitations/<int:pk>/clarifications/", SolicitationClarificationListView.as_view(), name="solicitation-clarification-list"),
    path("solicitations/<int:pk>/clarifications/<int:cid>/respond/", SolicitationClarificationRespondView.as_view(), name="solicitation-clarification-respond"),
    path("<int:pk>/purchase-order/generate/", RequisitionPurchaseOrderGenerateView.as_view(), name="requisition-purchase-order-generate"),
    path("budget-exceptions/", BudgetExceptionQueueView.as_view(), name="budget-exception-queue"),
    path("<int:pk>/budget-exception/", RequestBudgetExceptionView.as_view(), name="requisition-budget-exception"),
    path("<int:pk>/clarifications/", RequisitionClarificationsView.as_view(), name="requisition-clarifications"),
    path("clarifications/<int:pk>/", ClarificationView.as_view(), name="clarification-detail"),
    path("<int:pk>/messages/", RequisitionMessagesView.as_view(), name="requisition-messages"),
    path("solicitations/options/", SolicitationOptionsView.as_view(), name="solicitation-options"),
    path("solicitations/batch/", SolicitationBatchView.as_view(), name="solicitation-batch"),
    path("solicitations/batch/publish/", SolicitationBatchPublishView.as_view(), name="solicitation-batch-publish"),
    path("solicitations/<int:pk>/document/", SolicitationDownloadView.as_view(), name="solicitation-document"),
    path("supplier-invitations/<uuid:token>/document/", SupplierDocumentDownloadView.as_view(), name="supplier-solicitation-document"),
    path("supplier-invitations/<uuid:token>/attachments/<int:pk>/", SupplierAttachmentDownloadView.as_view(), name="supplier-solicitation-attachment"),
    path("solicitations/", SolicitationListCreateView.as_view(), name="solicitation-list"),
    path("solicitations/<int:pk>/", SolicitationDetailView.as_view(), name="solicitation-detail"),
    path("solicitations/<int:pk>/publish/", SolicitationPublishView.as_view(), name="solicitation-publish"),
    path("solicitations/<int:pk>/close/", SolicitationCloseView.as_view(), name="solicitation-close"),
    path("solicitations/<int:pk>/retry-invitations/", SolicitationRetryView.as_view(), name="solicitation-retry"),
    path("solicitations/<int:pk>/quotes/", SolicitationQuotesView.as_view(), name="solicitation-quotes"),
    path("quotes/<int:pk>/negotiations/", ProcurementQuoteNegotiationView.as_view(), name="quote-negotiations"),
    path("solicitations/<int:pk>/quotes/<int:quote_id>/attachments/<int:attachment_id>/download/", SolicitationQuoteAttachmentDownloadView.as_view(), name="solicitation-quote-attachment-download"),
    path("supplier-invitations/<uuid:token>/", SupplierSolicitationView.as_view(), name="supplier-solicitation"),
    path("single-source/", SingleSourcePurchaseListCreateView.as_view(), name="single-source-list"),
    path("single-source/<int:pk>/", SingleSourcePurchaseDetailView.as_view(), name="single-source-detail"),
    path("<int:pk>/authorize-exception/", RequisitionAuthorizeExceptionView.as_view(), name="requisition-authorize-exception"),
    # My requisitions (DH-002 / DH-003): a Department Head's own requests,
    # drafts included. The owner-only scoping lives in the views.
    path("my/", MyRequisitionListCreateView.as_view(), name="my-requisition-list"),
    path(
        "my/<int:pk>/",
        MyRequisitionDetailView.as_view(),
        name="my-requisition-detail",
    ),
    path(
        "my/<int:pk>/submit/",
        MyRequisitionSubmitView.as_view(),
        name="my-requisition-submit",
    ),
    # Supporting documents (DH-002): the requester attaches files to a draft.
    path(
        "my/<int:pk>/attachments/",
        MyRequisitionAttachmentListCreateView.as_view(),
        name="my-requisition-attachments",
    ),
    path(
        "my/<int:pk>/attachments/<int:attachment_id>/",
        MyRequisitionAttachmentDetailView.as_view(),
        name="my-requisition-attachment-detail",
    ),
    path(
        "<int:pk>/attachments/<int:attachment_id>/file/",
        RequisitionAttachmentFileView.as_view(),
        name="requisition-attachment-file",
    ),
    path(
        "<int:pk>/attachments/<int:attachment_id>/download/",
        RequisitionAttachmentDownloadView.as_view(),
        name="requisition-attachment-download",
    ),
    # Request review (DH-004): a Department Head reviews their department's
    # submitted requests.
    path(
        "review/",
        RequisitionReviewListView.as_view(),
        name="requisition-review-list",
    ),
    path(
        "review/history/",
        RequisitionReviewHistoryView.as_view(),
        name="requisition-review-history",
    ),
    path(
        "review/<int:pk>/",
        RequisitionReviewDetailView.as_view(),
        name="requisition-review-detail",
    ),
    # Department budget (DH-008): a Department Head views their budget.
    path(
        "budget/", 
         DepartmentBudgetView.as_view(), 
         name="department-budget"
    ),
    path(
        "", 
        RequisitionListCreateView.as_view(), 
        name="requisition-list"
    ),
    path(
        "<int:pk>/",
        RequisitionDetailView.as_view(),
        name="requisition-detail",
    ),
    path(
        "<int:pk>/submit/",
        RequisitionSubmitView.as_view(),
        name="requisition-submit",
    ),
    path(
        "<int:pk>/tracking/",
        RequisitionTrackingView.as_view(),
        name="requisition-tracking",
    ),
    path(
        "<int:pk>/approval-history/",
        RequisitionApprovalHistoryView.as_view(),
        name="requisition-approval-history",
    ),
    path(
        "<int:pk>/approve/",
        RequisitionApproveView.as_view(),
        name="requisition-approve",
    ),
    path(
        "<int:pk>/finance-budget-validation/",
        RequisitionFinanceBudgetValidationView.as_view(),
        name="requisition-finance-budget-validation",
    ),
    path(
        "<int:pk>/reject/",
        RequisitionRejectView.as_view(),
        name="requisition-reject",
    ),
    path(
        "<int:pk>/return/",
        RequisitionReturnView.as_view(),
        name="requisition-return",
    ),
    path(
        "<int:pk>/receive/",
        RequisitionReceiveView.as_view(),
        name="requisition-receive",
    ),
    path(
        "<int:pk>/delegate/",
        SpecificationDelegateView.as_view(),
        name="requisition-delegate",
    ),
    path(
        "<int:pk>/specifications/",
        TechnicalSpecificationView.as_view(),
        name="requisition-specifications",
    ),
    path(
        "specification-delegations/",
        SpecificationDelegationListView.as_view(),
        name="specification-delegation-list",
    ),
]
