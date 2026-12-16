from rest_framework.permissions import BasePermission, SAFE_METHODS

from core.permissions import IsInternalUser, IsNotStoreManager, IsNotSupplier, IsSystemAdmin
from core.permissions import is_store_manager


class IsNotSupplierOrStoreManager(BasePermission):
    """Keep anonymous token access while excluding internal supplier/store accounts."""

    message = "Supplier and Store Manager accounts cannot access evaluation endpoints."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return True
        return (
            IsNotSupplier().has_permission(request, view)
            and not is_store_manager(user)
        )


class IsEvaluationCommitteeMember(BasePermission):
    """Require an active evaluation committee member, authenticated by token.

    The view sets ``request.evaluation_committee_member`` after validating the
    access token, so committee members can evaluate suppliers without a full
    system account.
    """

    message = "Evaluation committee access is required."

    def has_permission(self, request, view):
        member = getattr(request, "evaluation_committee_member", None)
        return bool(member and member.is_active)

    def has_object_permission(self, request, view, obj):
        member = getattr(request, "evaluation_committee_member", None)
        if not member or not member.is_active:
            return False
        # Committee members may only access their own evaluations.
        if hasattr(obj, "committee_member_id"):
            return obj.committee_member_id == member.pk
        return True


class IsEvaluationCommitteeMemberOrAdmin(BasePermission):
    """Allow committee members (by token) or system admins."""

    message = "Evaluation committee or administrator access is required."

    def has_permission(self, request, view):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            return True
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )

    def has_object_permission(self, request, view, obj):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            if hasattr(obj, "committee_member_id"):
                return obj.committee_member_id == member.pk
            return True
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )


class EvaluationConflictOfInterestDeclarationPermission(BasePermission):
    """Permission for evaluation conflict-of-interest declarations (EVA-002).

    - Committee members can create their own declarations (via token).
    - Committee members can only view/edit their own declarations.
    - Admins can view/edit all declarations.
    """

    message = "Evaluation committee or administrator permission required."

    def has_permission(self, request, view):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            return True
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )

    def has_object_permission(self, request, view, obj):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            if hasattr(obj, "committee_member_id"):
                return obj.committee_member_id == member.pk
            return False
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )


class TechnicalSubmissionScorePermission(BasePermission):
    """Permission for technical submission scores (EVA-003).

    - Committee members can create their own scores (via token).
    - Committee members can only view/edit their own scores.
    - Admins can view/edit all scores.
    """

    message = "Evaluation committee or administrator permission required."

    def has_permission(self, request, view):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            return True
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )

    def has_object_permission(self, request, view, obj):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            if hasattr(obj, "committee_member_id"):
                return obj.committee_member_id == member.pk
            return False
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )


class IsBoardMember(BasePermission):
    """Require an active Board member account.

    Board membership is granted through the ``evaluations.BoardMember``
    profile linked to a system user. Administrators are treated as board
    members so they can inspect and manage the board queue.
    """

    message = "Board member access is required."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_active):
            return False
        if not IsInternalUser().has_permission(request, view):
            return False
        if user.is_staff or user.is_superuser:
            return True
        try:
            member = user.board_member
        except Exception:
            return False
        return bool(member and member.is_active)


class IsBoardMemberOrAdmin(BasePermission):
    """Board members may read; only administrators may change board records."""

    message = "Board member or administrator access is required."

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return IsBoardMember().has_permission(request, view)
        return IsSystemAdmin().has_permission(request, view)


class IsBoardAdmin(BasePermission):
    """Only administrators may manage board memberships and meetings."""

    message = "Administrator access is required to manage the Board."

    def has_permission(self, request, view):
        return bool(
            IsSystemAdmin().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
        )


class CommercialSubmissionScorePermission(BasePermission):
    """Permission for commercial submission scores (EVA-004).

    - Committee members can create their own scores (via token).
    - Committee members can only view/edit their own scores.
    - Admins can view/edit all scores.
    """

    message = "Evaluation committee or administrator permission required."

    def has_permission(self, request, view):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            return True
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )

    def has_object_permission(self, request, view, obj):
        member = getattr(request, "evaluation_committee_member", None)
        if member and member.is_active:
            if hasattr(obj, "committee_member_id"):
                return obj.committee_member_id == member.pk
            return False
        user = request.user
        return bool(
            user and user.is_authenticated and (user.is_staff or user.is_superuser)
        )