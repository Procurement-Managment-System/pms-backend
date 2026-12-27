import re

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.deprecation import MiddlewareMixin

from requisitions.models import Requisition
from requisitions.services import pending_approval_levels

from .models import BoardInvitation, BoardBallot

from shared_auth.authorization import INVITED_BOARD_MEMBER
from shared_auth.grants import BOARD_INVITED_PERMISSION, BOARD_PERMISSION, has_pms_permission, users_with_permission

#: The local role an invitation gives (it holds ``BOARD_INVITED_PERMISSION``).
INVITED_ROLE = INVITED_BOARD_MEMBER
#: The role names a Board approval step may carry (workflow configuration).
BOARD_ROLES = r"^board([ _-]members?)?$"


def is_board_level(level):
    return bool(level and level.is_active and (
        re.search(r"\bboard\b", level.name, re.I)
        or re.search(BOARD_ROLES, level.role.strip(), re.I)
    ))


def requires_board_value(total):
    """Use the administrator's active UGX Board-required procurement bands."""
    from configuration.models import ProcurementRule
    from django.db.models import Q
    return ProcurementRule.objects.filter(
        is_active=True, requires_board_approval=True, currency__iexact="UGX", min_amount__lte=total,
    ).filter(Q(max_amount__isnull=True) | Q(max_amount__gte=total)).exists()


def uses_collective_board(requisition, level):
    """Only explicit Board stages use collective voting; preserve legacy profile-only flows."""
    return bool(is_board_level(level) and (
        requisition.board_invitations.exists()
        or BoardBallot.objects.filter(requisition=requisition, submitted_at=requisition.submitted_at).exists()
        or users_with_permission(BOARD_PERMISSION).exists()
    ))


def board_levels(requisition):
    return [level for level in pending_approval_levels(requisition) if is_board_level(level)]


def is_invited_only(user):
    return user.is_authenticated and has_pms_permission(user, BOARD_INVITED_PERMISSION)


def accepted_invitations(user):
    return BoardInvitation.objects.filter(
        accepted_by=user, accepted_at__isnull=False, revoked_at__isnull=True,
        requisition__archived_at__isnull=True,
    )


class InvitedBoardAccessMiddleware(MiddlewareMixin):
    """Limit invitation accounts even on older endpoints open to internal users."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not is_invited_only(request.user):
            return None
        match = request.resolver_match
        name = match.url_name
        if name in {
            "auth-session", "auth-login", "auth-logout", "board-invitation-public",
            "board-my-invitations", "board-review-queue", "board-decision", "board-my-decisions", "board-clarification",
        }:
            return None
        if request.method in {"GET", "HEAD"} and name in {
            "requisition-detail", "requisition-tracking", "requisition-approval-history",
            "requisition-attachment-file",
        }:
            requisition = get_object_or_404(
                Requisition.objects.filter(
                    pk__in=accepted_invitations(request.user).values("requisition_id")
                ), pk=view_kwargs["pk"],
            )
            if board_levels(requisition):
                return None
        return JsonResponse({"detail": "This account is limited to invited Board reviews."}, status=403)
