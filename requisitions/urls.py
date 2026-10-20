from django.urls import path

from .views import (
    RequisitionApproveView,
    RequisitionDetailView,
    RequisitionListCreateView,
    RequisitionReceiveView,
    RequisitionRejectView,
    RequisitionSubmitView,
    SpecificationDelegateView,
    SpecificationDelegationListView,
    TechnicalSpecificationView,
    RequisitionTrackingView,
)

urlpatterns = [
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
