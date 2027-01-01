from django.urls import path
from .views import (
    ContractView,
    ContractGenerateView,
    ContractActionView,
    MilestoneView,
    ContractResourceView,
    ResourceActionView,
    ContractFileView,
    ContractExtractView,
    ContractLookupView,
    ContractTemplateView,
    ContractExportView,
)

urlpatterns = [
    path("", ContractView.as_view(), name="contract-list"),
    path("generate/<int:requisition_id>/", ContractGenerateView.as_view(), name="contract-generate"),
    path("extract/", ContractExtractView.as_view(), name="contract-extract"),
    path("lookups/suppliers/", ContractLookupView.as_view(), {"resource": "suppliers"}, name="contract-supplier-lookup"),
    path("lookups/departments/", ContractLookupView.as_view(), {"resource": "departments"}, name="contract-department-lookup"),
    path("lookups/officers/", ContractLookupView.as_view(), {"resource": "officers"}, name="contract-officer-lookup"),
    path("templates/", ContractTemplateView.as_view(), name="contract-template"),
    path("<int:pk>/", ContractView.as_view(), name="contract-detail"),
    path("<int:pk>/export/", ContractExportView.as_view(), name="contract-export"),
    path("<int:pk>/actions/", ContractActionView.as_view(), name="contract-action"),
    path("<int:pk>/milestones/<int:item_id>/", MilestoneView.as_view(), name="contract-milestone"),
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
