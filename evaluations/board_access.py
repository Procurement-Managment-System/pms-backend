from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.deprecation import MiddlewareMixin

from requisitions.models import Requisition
from requisitions.services import pending_approval_levels

from .models import BoardInvitation

INVITED_ROLE = "Board member (invited)"
BOARD_ROLES = r"^board([ _-]members?)?$"


def is_board_level(level):
    return bool(level and level.is_active and (
        "board" in level.name.lower() or "committee" in level.name.lower()
        or "board" in level.role.lower()
    ))


def board_levels(requisition):
    return [level for level in pending_approval_levels(requisition) if is_board_level(level)]


def is_invited_only(user):
    return user.is_authenticated and user.groups.filter(name=INVITED_ROLE).exists()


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
            "board-my-invitations", "board-review-queue", "board-decision",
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
