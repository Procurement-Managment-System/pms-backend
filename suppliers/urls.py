from django.urls import path
from contracts.supplier import (
    SupplierContractAcknowledgeView, SupplierContractDetailView, SupplierContractDocumentView, SupplierContractListView,
)

from .sage_sync import SageSupplierPreviewView

from .views import (
    SupplierApproveView,
    SupplierPerformanceView,
    SupplierFollowUpListView,
    SupplierFollowUpDetailView,
    FrontendSupplierDetailView,
    FrontendSupplierListView,
    SupplierAccountLinkView,
    SupplierDetailView,
    SupplierListCreateView,
    SupplierProfileView,
    SupplierRegistrationView,
    SupplierOnboardingRequestCodeView,
    SupplierOnboardingVerifyView,
    SupplierPasswordResetConfirmView,
    SupplierPasswordResetRequestView,
    SupplierRejectView,
    SupplierPurchaseOrderListView,
    SupplierPurchaseOrderDetailView,
    SupplierPurchaseOrderAcknowledgeView,
    SupplierPurchaseOrderDisputeView,
    SupplierDocumentListView,
    SupplierDocumentDetailView,
    SupplierDocumentDownloadView,
    StaffSupplierDocumentListView,
    StaffSupplierDocumentDownloadView,
    StaffSupplierDocumentReviewView,
    SupplierRFQListView,
    SupplierPublicTenderClaimView,
    SupplierRFQDetailView,
    SupplierRFQClarificationListView,
    SupplierRFQQuoteView,
    SupplierRFQQuoteAttachmentView,
    SupplierQuotationListView,
    SupplierQuotationDetailView,
    SupplierQuoteNegotiationView,
    SupplierAwardListView,
    SupplierAwardDetailView,
    SupplierPurchaseOrderDeliveryUpdateListView,
)

from requisitions.attachment_downloads import SupplierQuotationAttachmentDownloadView

from .invitation_views import (
    SupplierInvitationListView,
    SupplierInvitationLookupView,
    SupplierInvitationResendView,
    SupplierInvitationRevokeView,
)

urlpatterns = [
    path("suppliers/sage-sync/", SageSupplierPreviewView.as_view(), name="supplier-sage-sync"),
    path("suppliers/invitations/", SupplierInvitationListView.as_view(), name="supplier-invitation-list"),
    path("suppliers/invitations/<int:pk>/resend/", SupplierInvitationResendView.as_view(), name="supplier-invitation-resend"),
    path("suppliers/invitations/<int:pk>/revoke/", SupplierInvitationRevokeView.as_view(), name="supplier-invitation-revoke"),
    path("suppliers/register/invitation/<str:token>/", SupplierInvitationLookupView.as_view(), name="supplier-invitation-lookup"),
    path(
        "suppliers/register/",
        SupplierRegistrationView.as_view(),
        name="supplier-register",
    ),
    path(
        "suppliers/register/request-code/",
        SupplierOnboardingRequestCodeView.as_view(),
        name="supplier-register-request-code",
    ),
    path("suppliers/password-reset/request-code/", SupplierPasswordResetRequestView.as_view(),
         name="supplier-password-reset-request"),
    path("suppliers/password-reset/confirm/", SupplierPasswordResetConfirmView.as_view(),
         name="supplier-password-reset-confirm"),
    path(
        "suppliers/register/verify/",
        SupplierOnboardingVerifyView.as_view(),
        name="supplier-register-verify",
    ),
    path("suppliers/me/", SupplierProfileView.as_view(), name="supplier-profile"),
    path("suppliers/me/documents/", SupplierDocumentListView.as_view(), name="supplier-document-list"),
    path("suppliers/me/documents/<int:pk>/", SupplierDocumentDetailView.as_view(), name="supplier-document-detail"),
    path("suppliers/me/documents/<int:pk>/download/", SupplierDocumentDownloadView.as_view(), name="supplier-document-download"),
    path("suppliers/me/rfqs/", SupplierRFQListView.as_view(), name="supplier-rfq-list"),
    path("suppliers/me/public-tender/claim/", SupplierPublicTenderClaimView.as_view(), name="supplier-public-tender-claim"),
    path("suppliers/me/rfqs/<int:invitation_id>/", SupplierRFQDetailView.as_view(), name="supplier-rfq-detail"),
    path("suppliers/me/rfqs/<int:invitation_id>/clarifications/", SupplierRFQClarificationListView.as_view(), name="supplier-rfq-clarification-list"),
    path("suppliers/me/rfqs/<int:invitation_id>/quote/", SupplierRFQQuoteView.as_view(), name="supplier-rfq-quote"),
    path("suppliers/me/rfqs/<int:invitation_id>/quote/attachments/", SupplierRFQQuoteAttachmentView.as_view(), name="supplier-rfq-quote-attachments"),
    path("suppliers/me/quotations/", SupplierQuotationListView.as_view(), name="supplier-quotation-list"),
    path("suppliers/me/quotations/<int:pk>/", SupplierQuotationDetailView.as_view(), name="supplier-quotation-detail"),
    path("suppliers/me/quotations/<int:pk>/negotiations/", SupplierQuoteNegotiationView.as_view(), name="supplier-quotation-negotiations"),
    path("suppliers/me/quotations/<int:quotation_id>/attachments/<int:attachment_id>/download/", SupplierQuotationAttachmentDownloadView.as_view(), name="supplier-quotation-attachment-download"),
    path("suppliers/me/contracts/", SupplierContractListView.as_view(), name="supplier-contract-list"),
    path("suppliers/me/contracts/<int:pk>/", SupplierContractDetailView.as_view(), name="supplier-contract-detail"),
    path("suppliers/me/contracts/<int:pk>/acknowledge/", SupplierContractAcknowledgeView.as_view(),
         name="supplier-contract-acknowledge"),
    path("suppliers/me/contracts/<int:pk>/documents/<int:document_id>/download/", SupplierContractDocumentView.as_view(),
         name="supplier-contract-document"),
    path("suppliers/me/awards/", SupplierAwardListView.as_view(), name="supplier-award-list"),
    path("suppliers/me/awards/<int:pk>/", SupplierAwardDetailView.as_view(), name="supplier-award-detail"),
    path(
        "suppliers/me/purchase-orders/<int:pk>/delivery-updates/",
        SupplierPurchaseOrderDeliveryUpdateListView.as_view(),
        name="supplier-purchase-order-delivery-update-list",
    ),
    path("suppliers/<int:pk>/documents/", StaffSupplierDocumentListView.as_view(), name="staff-supplier-document-list"),
    path("suppliers/<int:pk>/documents/<int:doc_id>/download/", StaffSupplierDocumentDownloadView.as_view(), name="staff-supplier-document-download"),
    path("suppliers/<int:pk>/documents/<int:doc_id>/review/", StaffSupplierDocumentReviewView.as_view(), name="staff-supplier-document-review"),
    path(
        "suppliers/me/purchase-orders/",
        SupplierPurchaseOrderListView.as_view(),
        name="supplier-purchase-order-list",
    ),
    path(
        "suppliers/me/purchase-orders/<int:pk>/",
        SupplierPurchaseOrderDetailView.as_view(),
        name="supplier-purchase-order-detail",
    ),
    path(
        "suppliers/me/purchase-orders/<int:pk>/acknowledge/",
        SupplierPurchaseOrderAcknowledgeView.as_view(),
        name="supplier-purchase-order-acknowledge",
    ),
    path(
        "suppliers/me/purchase-orders/<int:pk>/dispute/",
        SupplierPurchaseOrderDisputeView.as_view(),
        name="supplier-purchase-order-dispute",
    ),
    path(
        "suppliers/performance/",
        SupplierPerformanceView.as_view(),
        name="supplier-performance",
    ),
    path(
        "suppliers/performance/follow-ups/",
        SupplierFollowUpListView.as_view(),
        name="supplier-follow-ups",
    ),
    path(
        "suppliers/performance/follow-ups/<int:pk>/",
        SupplierFollowUpDetailView.as_view(),
        name="supplier-follow-up-detail",
    ),
    path(
        "suppliers/<int:pk>/accounts/",
        SupplierAccountLinkView.as_view(),
        name="supplier-account-links",
    ),
    path(
        "suppliers/<int:pk>/approve/",
        SupplierApproveView.as_view(),
        name="supplier-approve",
    ),
    path(
        "suppliers/<int:pk>/reject/",
        SupplierRejectView.as_view(),
        name="supplier-reject",
    ),
    path("suppliers/", SupplierListCreateView.as_view(), name="supplier-list"),
    path("suppliers/<int:pk>/", SupplierDetailView.as_view(), name="supplier-detail"),
]


frontend_urlpatterns = [
    path(
        "suppliers/", FrontendSupplierListView.as_view(), name="frontend-supplier-list"
    ),
    path(
        "suppliers/<int:pk>/",
        FrontendSupplierDetailView.as_view(),
        name="frontend-supplier-detail",
    ),
]
