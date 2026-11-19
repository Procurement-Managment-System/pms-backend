from django.urls import path

from .views import (
    GoodsReceiptDetailView,
    GoodsReceiptListView,
    StorePurchaseOrderDetailView,
    StorePurchaseOrderListView,
)

urlpatterns = [
    path("purchase-orders/", StorePurchaseOrderListView.as_view(), name="stores-purchase-order-list"),
    path("purchase-orders/<int:pk>/", StorePurchaseOrderDetailView.as_view(), name="stores-purchase-order-detail"),
    path("receipts/", GoodsReceiptListView.as_view(), name="stores-receipt-list"),
    path("receipts/<int:pk>/", GoodsReceiptDetailView.as_view(), name="stores-receipt-detail"),
]
