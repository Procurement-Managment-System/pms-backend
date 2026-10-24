from django.urls import path

from .views import (
    MyRequisitionDetailView,
    MyRequisitionListCreateView,
    MyRequisitionSubmitView,
    RequisitionApproveView,
    RequisitionApprovalHistoryView,
    RequisitionDetailView,
    RequisitionListCreateView,
    RequisitionReceiveView,
    RequisitionRejectView,
    RequisitionReturnView,
    RequisitionSubmitView,
    RequisitionTrackingView,
    SpecificationDelegateView,
    SpecificationDelegationListView,
    TechnicalSpecificationView,
    RequisitionTrackingView,
)

urlpatterns = [
    # My requisitions (DH-003): a Department Head's own requests, drafts
    # included. The owner-only scoping lives in the views.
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
    path("", RequisitionListCreateView.as_view(), name="requisition-list"),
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
    path("<int:pk>/tracking/", 
         RequisitionTrackingView.as_view(), 
         name="requisition-tracking"
         ),

]
