from django.urls import path

from .views import (
    EvaluationAccessTokenListCreateView,
    EvaluationCommitteeMemberListCreateView,
    SupplierEvaluationDetailView,
    SupplierEvaluationListCreateView,
)

urlpatterns = [
    path(
        "<uuid:token>/evaluations/",
        SupplierEvaluationListCreateView.as_view(),
        name="supplier-evaluation-list",
    ),
    path(
        "<uuid:token>/evaluations/<int:pk>/",
        SupplierEvaluationDetailView.as_view(),
        name="supplier-evaluation-detail",
    ),
    path(
        "committee-members/",
        EvaluationCommitteeMemberListCreateView.as_view(),
        name="committee-member-list",
    ),
    path(
        "access-tokens/",
        EvaluationAccessTokenListCreateView.as_view(),
        name="access-token-list",
    ),
]
