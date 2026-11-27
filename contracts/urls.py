from django.urls import path
from .views import (
    ContractView,
    ContractActionView,
    ContractResourceView,
    ResourceActionView,
    ContractFileView,
    ContractExtractView,
    ContractLookupView,
)

urlpatterns = [
    path("", ContractView.as_view(), name="contract-list"),
    path("extract/", ContractExtractView.as_view(), name="contract-extract"),
    path("lookups/suppliers/", ContractLookupView.as_view(), {"resource": "suppliers"}, name="contract-supplier-lookup"),
    path("lookups/departments/", ContractLookupView.as_view(), {"resource": "departments"}, name="contract-department-lookup"),
    path("<int:pk>/", ContractView.as_view(), name="contract-detail"),
    path("<int:pk>/actions/", ContractActionView.as_view(), name="contract-action"),
    path(
        "<int:pk>/<str:resource>/",
        ContractResourceView.as_view(),
        name="contract-resource",
    ),
    path(
        "<int:pk>/<str:resource>/<int:item_id>/actions/",
        ResourceActionView.as_view(),
        name="contract-resource-action",
    ),
    path(
        "<int:pk>/<str:resource>/<int:item_id>/download/",
        ContractFileView.as_view(),
        name="contract-file",
    ),
]
