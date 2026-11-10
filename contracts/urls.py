from django.urls import path
from .views import (
    ContractView,
    ContractActionView,
    ContractResourceView,
    ResourceActionView,
    ContractFileView,
    ContractExtractView,
)

urlpatterns = [
    path("", ContractView.as_view(), name="contract-list"),
    path("extract/", ContractExtractView.as_view(), name="contract-extract"),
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
