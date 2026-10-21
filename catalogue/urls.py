from django.urls import path

from .views import CatalogueItemDetailView, CatalogueItemListView

urlpatterns = [
    path("catalogue/items/", CatalogueItemListView.as_view(), name="catalogue-item-list"),
    path(
        "catalogue/items/<int:pk>/",
        CatalogueItemDetailView.as_view(),
        name="catalogue-item-detail",
    ),
]
