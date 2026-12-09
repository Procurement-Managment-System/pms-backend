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
    BoardMemberListCreateView,
    BoardMemberDetailView,
    BoardMeetingListCreateView,
    BoardMeetingDetailView,
    BoardAgendaItemListCreateView,
    BoardAgendaItemDetailView,
    BoardRequisitionsForReviewView,
    BoardRequisitionDecisionView,
    BoardRequisitionPackageView,
    BoardRequisitionHistoryView,
    BoardExceptionsView,
    BoardExceptionDecisionView,
    BoardReportsView,
    BoardNotificationsView,
    BoardDocumentDownloadView,
    BoardQuoteDocumentDownloadView,
)
from .committee_api import (
    CommitteeOverviewView, CommitteeCriteriaView, CommitteeAssignmentCreateView,
    CommitteeAssignmentActionView, CommitteeRecommendationView, CommitteeMemberView,
    CommitteeMemberScoresView, CommitteeMemberSubmitView,
)

from .board_api import (
    BoardDecisionView, BoardInvitationActionView, BoardInvitationOverviewView,
    BoardClarificationView, BoardClarificationResponseView, BoardReminderView, BoardDeadlineView,
    BoardReviewQueueView, BoardPersonalDecisionHistoryView, MyBoardInvitationsView, PublicBoardInvitationView,
)

urlpatterns = [
    path("board/requisitions/<int:pk>/deadline/", BoardDeadlineView.as_view(), name="board-deadline"),
    path("board/requisitions/<int:pk>/clarifications/", BoardClarificationView.as_view(), name="board-clarification"),
    path("board/requisitions/<int:pk>/clarifications/<int:question_id>/respond/", BoardClarificationResponseView.as_view(), name="board-clarification-response"),
    path("board/requisitions/<int:pk>/remind/<int:member_id>/", BoardReminderView.as_view(), name="board-reminder"),
    path("board/my-decisions/", BoardPersonalDecisionHistoryView.as_view(), name="board-my-decisions"),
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
    path(
        "board/members/",
        BoardMemberListCreateView.as_view(),
        name="board-member-list",
    ),
    path(
        "board/members/<int:pk>/",
        BoardMemberDetailView.as_view(),
        name="board-member-detail",
    ),
    path(
        "board/meetings/",
        BoardMeetingListCreateView.as_view(),
        name="board-meeting-list",
    ),
    path(
        "board/meetings/<int:pk>/",
        BoardMeetingDetailView.as_view(),
        name="board-meeting-detail",
    ),
    path(
        "board/agenda-items/",
        BoardAgendaItemListCreateView.as_view(),
        name="board-agenda-item-list",
    ),
    path(
        "board/agenda-items/<int:pk>/",
        BoardAgendaItemDetailView.as_view(),
        name="board-agenda-item-detail",
    ),
    path(
        "board/member/requisitions-for-review/",
        BoardRequisitionsForReviewView.as_view(),
        name="board-requisitions-for-review",
    ),
    path(
        "board/member/requisitions/<int:pk>/decision/",
        BoardRequisitionDecisionView.as_view(),
        name="board-requisition-decision",
    ),
    path("board/requisitions/<int:pk>/", BoardRequisitionPackageView.as_view(), name="board-requisition-package"),
    path("board/requisitions/<int:pk>/history/", BoardRequisitionHistoryView.as_view(), name="board-requisition-history"),
    path("board/requisitions/<int:pk>/documents/<int:attachment_id>/download/", BoardDocumentDownloadView.as_view(), name="board-document-download"),
    path("board/requisitions/<int:pk>/quotes/<int:quote_id>/documents/<int:attachment_id>/download/", BoardQuoteDocumentDownloadView.as_view(), name="board-quote-document-download"),
    path("board/exceptions/", BoardExceptionsView.as_view(), name="board-exceptions"),
    path("board/exceptions/<int:pk>/decision/", BoardExceptionDecisionView.as_view(), name="board-exception-decision"),
    path("board/reports/", BoardReportsView.as_view(), name="board-reports"),
    path("board/notifications/", BoardNotificationsView.as_view(), name="board-notifications"),
]

for action in ("resend", "revoke", "link"):
    urlpatterns.append(path(
        f"board/requisitions/<int:pk>/invitations/<int:invitation_id>/{action}/",
        BoardInvitationActionView.as_view(), {"action": action}, name=f"board-invitation-{action}",
    ))
