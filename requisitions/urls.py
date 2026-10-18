from django.urls import path

from .views import (
    RequisitionApproveView,
    RequisitionDetailView,
    RequisitionListCreateView,
    RequisitionReceiveView,
    RequisitionRejectView,
    RequisitionSubmitView,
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
]
