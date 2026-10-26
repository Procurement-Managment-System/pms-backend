from django.urls import path

from .views import (
    CatalogueCategoryDetailView,
    CatalogueCategoryListView,
    FrontendCatalogueDetailView,
    FrontendCatalogueListView,
    CatalogueItemDetailView,
    CatalogueItemListView,
)


urlpatterns = [
    path("catalogue/items/", CatalogueItemListView.as_view(), name="catalogue-item-list"),
    path(
        "catalogue/items/<int:pk>/",
        CatalogueItemDetailView.as_view(),
        name="catalogue-item-detail",
    ),
]


# UI contracts live alongside the existing catalogue API.

frontend_urlpatterns = [
    path("catalogue/", FrontendCatalogueListView.as_view(), name="frontend-catalogue-list"),
    path("catalogue/<int:pk>/", FrontendCatalogueDetailView.as_view(), name="frontend-catalogue-detail"),
    path("categories/", CatalogueCategoryListView.as_view(), name="frontend-category-list"),
    path("categories/<int:pk>/", CatalogueCategoryDetailView.as_view(), name="frontend-category-detail"),
]
