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
    CommercialSubmissionScoreListCreateView,
    CommercialSubmissionScoreDetailView,
)
from .committee_api import (
    CommitteeOverviewView, CommitteeCriteriaView, CommitteeAssignmentCreateView,
    CommitteeAssignmentActionView, CommitteeRecommendationView, CommitteeMemberView,
    CommitteeMemberScoresView, CommitteeMemberSubmitView,
)

from .board_api import (
    BoardDecisionView, BoardInvitationActionView, BoardInvitationOverviewView,
    BoardReviewQueueView, MyBoardInvitationsView, PublicBoardInvitationView,
)

urlpatterns = [
    path("board/my-invitations/", MyBoardInvitationsView.as_view(), name="board-my-invitations"),
    path("board/requisitions-for-review/", BoardReviewQueueView.as_view(), name="board-review-queue"),
    path("board/requisitions/<int:pk>/decision/", BoardDecisionView.as_view(), name="board-decision"),
    path("board/requisitions/<int:pk>/invitations/", BoardInvitationOverviewView.as_view(),
         name="board-invitation-overview"),
    path("board-invitations/<str:token>/", PublicBoardInvitationView.as_view(),
         name="board-invitation-public"),
    path("committee/<str:token>/", CommitteeMemberView.as_view(), name="committee-member-detail"),
    path("committee/<str:token>/declaration/", CommitteeMemberView.as_view(), name="committee-member-declaration"),
    path("committee/<str:token>/scores/", CommitteeMemberScoresView.as_view(), name="committee-member-scores"),
    path("committee/<str:token>/submit/", CommitteeMemberSubmitView.as_view(), name="committee-member-submit"),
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
    path(
        "<uuid:token>/evaluations/commercial-scores/",
        CommercialSubmissionScoreListCreateView.as_view(),
        name="commercial-submission-score-list",
    ),
    path(
        "<uuid:token>/evaluations/commercial-scores/<int:pk>/",
        CommercialSubmissionScoreDetailView.as_view(),
        name="commercial-submission-score-detail",
    ),
]

for action in ("resend", "revoke", "link"):
    urlpatterns.append(path(
        f"board/requisitions/<int:pk>/invitations/<int:invitation_id>/{action}/",
        BoardInvitationActionView.as_view(), {"action": action}, name=f"board-invitation-{action}",
    ))
