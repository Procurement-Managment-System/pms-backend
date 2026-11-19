from django.urls import path

from .views import (
    EvaluationAccessTokenListCreateView,
    EvaluationCommitteeMemberListCreateView,
    SupplierEvaluationDetailView,
    SupplierEvaluationListCreateView,
    EvaluationConflictOfInterestDeclarationDetailView,
    EvaluationConflictOfInterestDeclarationListCreateView,
    TechnicalSubmissionScoreListCreateView,
    TechnicalSubmissionScoreDetailView,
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
    path(
        "<uuid:token>/evaluations/coi-declarations/",
        EvaluationConflictOfInterestDeclarationListCreateView.as_view(),
        name="evaluation-coi-declaration-list",
    ),
    path(
        "<uuid:token>/evaluations/coi-declarations/<int:pk>/",
        EvaluationConflictOfInterestDeclarationDetailView.as_view(),
        name="evaluation-coi-declaration-detail",
    ),
    path(
        "<uuid:token>/evaluations/technical-scores/",
        TechnicalSubmissionScoreListCreateView.as_view(),
        name="technical-submission-score-list",
    ),
    path(
        "<uuid:token>/evaluations/technical-scores/<int:pk>/",
        TechnicalSubmissionScoreDetailView.as_view(),
        name="technical-submission-score-detail",
    ),
]
