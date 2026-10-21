from django.urls import path

from .views import (
    DeliveryConfirmView,
    DeliveryDetailView,
    DeliveryListAPIView,
    DeliveryRecordView,
    DeliveryReportView,
)

urlpatterns = [
    path("deliveries/", DeliveryListAPIView.as_view(), name="delivery-list"),
    path(
        "requisitions/<int:pk>/delivery/",
        DeliveryDetailView.as_view(),
        name="requisition-delivery-detail",
    ),
    path(
        "requisitions/<int:pk>/delivery/record/",
        DeliveryRecordView.as_view(),
        name="requisition-delivery-record",
    ),
    path(
        "requisitions/<int:pk>/delivery/confirm/",
        DeliveryConfirmView.as_view(),
        name="requisition-delivery-confirm",
    ),
    path(
        "requisitions/<int:pk>/delivery/report/",
        DeliveryReportView.as_view(),
        name="requisition-delivery-report",
    ),
]
