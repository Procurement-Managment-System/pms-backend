from django.urls import path
from requisitions.views import PurchaseOrderListCreateView, PurchaseOrderDetailView, PurchaseOrderDocumentView, PurchaseOrderDispatchView
from requisitions.views import PaymentConfirmView, PaymentListView, PaymentDetailView, PaymentEvidenceView
from requisitions.views import FinanceReviewListView, FinanceReviewDetailView
from requisitions.views import FinanceRequisitionRejectView
from requisitions.views import FinanceRequisitionReturnView
from requisitions.views import BidEvaluationListCreateView, BidEvaluationDetailView
from requisitions.views import ConflictOfInterestDeclarationListCreateView, ConflictOfInterestDeclarationDetailView
from requisitions.views import ExternalApprovalLinkListCreateView, ExternalApprovalLinkDetailView, ExternalApprovalDecisionView

from requisitions.views import (
    FinanceDocumentVerificationListView,
    FinanceDocumentVerificationDecisionView,
)

from .views import (
    FinanceBudgetDashboardView,
    AdminDashboardSummaryView,
    DepartmentDashboardView,
    FrontendAdminDashboardView,
)

urlpatterns = [
    path("", FrontendAdminDashboardView.as_view(), name="frontend-admin-dashboard"),
    path("summary/", AdminDashboardSummaryView.as_view(), name="admin-dashboard-summary"),
]


# Included separately so department routes keep their established API prefix.
department_urlpatterns = [
    path("dashboard/", DepartmentDashboardView.as_view(), name="department-dashboard"),
]


finance_urlpatterns = [
    path("review/", FinanceReviewListView.as_view(), name="finance-review-list"),
    path("review/<int:pk>/", FinanceReviewDetailView.as_view(), name="finance-review-detail"),
    path("review/<int:pk>/reject/", FinanceRequisitionRejectView.as_view(), name="finance-requisition-reject"),
    path("review/<int:pk>/return/", FinanceRequisitionReturnView.as_view(), name="finance-requisition-return"),
    path("payments/confirm/", PaymentConfirmView.as_view(), name="finance-payment-confirm"),
    path("payments/", PaymentListView.as_view(), name="finance-payment-list"),
    path("payments/<int:pk>/", PaymentDetailView.as_view(), name="finance-payment-detail"),
    path("payments/<int:pk>/evidence/", PaymentEvidenceView.as_view(), name="finance-payment-evidence"),
    
    path(
        "document-verifications/",
        FinanceDocumentVerificationListView.as_view(),
        name="finance-document-verification-list",
    ),
    path(
        "document-verifications/<int:pk>/decision/",
        FinanceDocumentVerificationDecisionView.as_view(),
        name="finance-document-verification-decision",
    ),
    
    path("budget-dashboard/", FinanceBudgetDashboardView.as_view(), name="finance-budget-dashboard"),
]


procurement_urlpatterns = [
    path("purchase-orders/", PurchaseOrderListCreateView.as_view(), name="purchase-order-list"),
    path("purchase-orders/<int:pk>/", PurchaseOrderDetailView.as_view(), name="purchase-order-detail"),
    path("purchase-orders/<int:pk>/document/", PurchaseOrderDocumentView.as_view(), name="purchase-order-document"),
    path("purchase-orders/<int:pk>/dispatch/", PurchaseOrderDispatchView.as_view(), name="purchase-order-dispatch"),
    path("bid-evaluations/", BidEvaluationListCreateView.as_view(), name="bid-evaluation-list"),
    path("bid-evaluations/<int:pk>/", BidEvaluationDetailView.as_view(), name="bid-evaluation-detail"),
    path("coi-declarations/", ConflictOfInterestDeclarationListCreateView.as_view(), name="coi-declaration-list"),
    path("coi-declarations/<int:pk>/", ConflictOfInterestDeclarationDetailView.as_view(), name="coi-declaration-detail"),
    path("external-approvals/", ExternalApprovalLinkListCreateView.as_view(), name="external-approval-link-list"),
    path("external-approvals/<int:pk>/", ExternalApprovalLinkDetailView.as_view(), name="external-approval-link-detail"),
    path("external-approvals/<uuid:token>/decision/", ExternalApprovalDecisionView.as_view(), name="external-approval-decision"),
]
