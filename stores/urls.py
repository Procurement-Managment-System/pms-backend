from django.urls import path
from .consumption_views import ConsumptionReportView
from .sage_views import (
    SageSyncDetailView, SageSyncExportView, SageSyncListView, SageSyncMarkSyncedView, SageSyncRetryView,
)

from .views import (
    DeliveryDiscrepancyListView,
    DiscrepancyPhotoDownloadView,
    DiscrepancyPhotoUploadView,
    GoodsReceiptDetailView,
    GoodsReceiptListView,
    ResolveDeliveryDiscrepancyView,
    StorePurchaseOrderDetailView,
    StorePurchaseOrderListView,
    VendorScoreView,
    VerifyGoodsReceiptView,
)

from .stock_views import (
    StockAdjustmentView, StockIssueDetailView, StockIssueListView, StockItemDetailView, StockItemListView, StockMovementListView,
)

urlpatterns = [
    path("sage-sync/", SageSyncListView.as_view(), name="stores-sage-sync-list"),
    path("sage-sync/export/", SageSyncExportView.as_view(), name="stores-sage-sync-export"),
    path("sage-sync/<int:pk>/", SageSyncDetailView.as_view(), name="stores-sage-sync-detail"),
    path("sage-sync/<int:pk>/mark-synced/", SageSyncMarkSyncedView.as_view(), name="stores-sage-sync-mark-synced"),
    path("reports/consumption/", ConsumptionReportView.as_view(), name="stores-consumption-report"),
    path("stock/adjustments/", StockAdjustmentView.as_view(), name="stores-stock-adjustments"),
    path("stock/", StockItemListView.as_view(), name="stores-stock-list"),
    path("stock/<int:pk>/", StockItemDetailView.as_view(), name="stores-stock-detail"),
    path("stock/<int:pk>/movements/", StockMovementListView.as_view(), name="stores-stock-movements"),
    path("issues/", StockIssueListView.as_view(), name="stores-issue-list"),
    path("issues/<int:pk>/", StockIssueDetailView.as_view(), name="stores-issue-detail"),
    path("purchase-orders/", StorePurchaseOrderListView.as_view(), name="stores-purchase-order-list"),
    path("purchase-orders/<int:pk>/", StorePurchaseOrderDetailView.as_view(), name="stores-purchase-order-detail"),
    path("receipts/", GoodsReceiptListView.as_view(), name="stores-receipt-list"),
    path("receipts/<int:pk>/", GoodsReceiptDetailView.as_view(), name="stores-receipt-detail"),
    path("receipts/<int:pk>/discrepancies/", DeliveryDiscrepancyListView.as_view(), name="stores-receipt-discrepancies"),
    path("discrepancies/<int:pk>/photos/", DiscrepancyPhotoUploadView.as_view(), name="stores-discrepancy-photos"),
    path("discrepancies/<int:pk>/photos/<int:photo_id>/", DiscrepancyPhotoDownloadView.as_view(), name="stores-discrepancy-photo-download"),
    path("discrepancies/<int:pk>/resolve/", ResolveDeliveryDiscrepancyView.as_view(), name="stores-discrepancy-resolve"),
    path("receipts/<int:pk>/verify/", VerifyGoodsReceiptView.as_view(), name="stores-receipt-verify"),
    path("receipts/<int:pk>/sage/retry/", SageSyncRetryView.as_view(), name="stores-sage-sync-retry"),
    path("receipts/<int:pk>/score/", VendorScoreView.as_view(), name="stores-receipt-score"),
]
