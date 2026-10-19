from django.urls import path

from .views import (
    RequisitionDetailView,
    RequisitionListCreateView,
    RequisitionSubmitView,
    SpecificationDelegateView,
    SpecificationDelegationListView,
    TechnicalSpecificationView,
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
    path(
        "requisitions/<int:pk>/delegate/",
        SpecificationDelegateView.as_view(),
        name="requisition-delegate",
    ),
    path(
        "requisitions/<int:pk>/specifications/",
        TechnicalSpecificationView.as_view(),
        name="requisition-specifications",
    ),
    path(
        "specification-delegations/",
        SpecificationDelegationListView.as_view(),
        name="specification-delegation-list",
    ),
]
