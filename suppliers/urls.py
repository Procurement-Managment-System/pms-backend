from django.urls import path

from .views import (
    FrontendSupplierDetailView,
    FrontendSupplierListView,
    SupplierDetailView,
    SupplierListCreateView,
)


urlpatterns = [
    path("suppliers/", SupplierListCreateView.as_view(), name="supplier-list"),
    path("suppliers/<int:pk>/", SupplierDetailView.as_view(), name="supplier-detail"),
]


frontend_urlpatterns = [
    path("suppliers/", FrontendSupplierListView.as_view(), name="frontend-supplier-list"),
    path("suppliers/<int:pk>/", FrontendSupplierDetailView.as_view(), name="frontend-supplier-detail"),
]
