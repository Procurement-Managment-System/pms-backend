from django.urls import path

from .views import (
    SupplierPerformanceView,
    SupplierFollowUpListView,
    SupplierFollowUpDetailView,
    FrontendSupplierDetailView,
    FrontendSupplierListView,
    SupplierDetailView,
    SupplierListCreateView,
)

urlpatterns = [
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
