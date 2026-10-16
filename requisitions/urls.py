from django.urls import path

from .views import (
    RequisitionDetailView,
    RequisitionListCreateView,
    RequisitionSubmitView,
)

urlpatterns = [
    path("requisitions/", RequisitionListCreateView.as_view(), name="requisition-list"),
    path(
        "requisitions/<int:pk>/",
        RequisitionDetailView.as_view(),
        name="requisition-detail",
    ),
    path(
        "requisitions/<int:pk>/submit/",
        RequisitionSubmitView.as_view(),
        name="requisition-submit",
    ),
]
