from django.urls import path

from .views import (
    RequisitionDetailView,
    RequisitionListCreateView,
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
]
