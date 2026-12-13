from django.urls import path

from .views import (
    CatalogueSubmissionView, CatalogueReviewView, CatalogueSourceView,
    CatalogueSuggestionView, CatalogueReviewerCategoriesView,
    CatalogueCategoryDetailView,
    CatalogueCategoryListView,
    FrontendCatalogueDetailView,
    FrontendCatalogueListView,
    CatalogueItemDetailView,
    CatalogueItemListView,
)


urlpatterns = [
    path("catalogue/submissions/", CatalogueSubmissionView.as_view(), name="catalogue-submissions"),
    path("catalogue/suggestions/", CatalogueSuggestionView.as_view(), name="catalogue-suggestions"),
    path("catalogue/reviewer-categories/", CatalogueReviewerCategoriesView.as_view(), name="catalogue-reviewer-categories"),
    path("catalogue/submissions/<int:pk>/review/", CatalogueReviewView.as_view(), name="catalogue-review"),
    path("catalogue/submissions/<int:pk>/source/", CatalogueSourceView.as_view(), name="catalogue-source"),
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
