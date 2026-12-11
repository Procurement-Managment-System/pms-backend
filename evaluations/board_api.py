import logging
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from approvals.routing import escalation_recipients
from core.email import send_procurement_mail as send_mail
from core.permissions import IsInternalUser, IsNotStoreManager, PROCUREMENT_ROLE_PATTERN
from notifications.models import NotificationEvent
from notifications.services import notify_users
from requisitions.models import Requisition
from requisitions.services import exception_authorization_valid, excluded_approver_ids, requisition_total
from requisitions.views import RequisitionApproveView, RequisitionRejectView
from users.auth_views import _session_data

from .board_access import (
    BOARD_ROLES, INVITED_ROLE, accepted_invitations, board_levels, is_board_level, is_invited_only, requires_board_value,
)
from .models import BoardBallot, BoardInvitation, BoardVote, BoardClarification, BoardReviewDeadline

User = get_user_model()
logger = logging.getLogger(__name__)


def display_name(user):
    return (user.get_full_name() or user.username) if user else ""


def board_members():
    return User.objects.filter(is_active=True, groups__name__iregex=BOARD_ROLES).exclude(
        groups__name__in=[INVITED_ROLE, "Supplier", "Store Manager"],
    ).exclude(email="").filter(Q(board_member__isnull=True) | Q(board_member__is_active=True)).distinct()


def request_summary(requisition):
    total = requisition_total(requisition)
    return {
        "id": requisition.pk,
        "reference": f"REQ-{requisition.pk:04d}",
        "title": requisition.title,
        "school": requisition.school.name if requisition.school_id else None,
        "department": requisition.department.name if requisition.department_id else None,
        "total": format(total, ".2f"),
        "required_date": requisition.required_date,
        "is_emergency": requisition.is_emergency,
        "exceptional": bool(requisition.is_emergency or requisition.exception_authorized_at
                            or requisition.budget_exception_requested_at
                            or (requisition.workflow_route_id and requisition.workflow_route.is_exception_path)),
        "review_reason": ("Emergency" if requisition.is_emergency else
                          "Budget exception" if requisition.budget_exception_requested_at or requisition.exception_authorized_at else
                          "Exception route" if requisition.workflow_route_id and requisition.workflow_route.is_exception_path else
                          "High value" if requires_board_value(total) else "Board approval"),
    }


def invitation_data(invitation):
    fields = (
        "id", "full_name", "email", "status", "invited_at", "last_sent_at", "expires_at",
        "decision_due", "delivery_status", "last_error", "accepted_at", "revoked_at",
    )
    return {
        **{field: getattr(invitation, field) for field in fields},
        "invited_by": display_name(invitation.invited_by),
    }


def eligible(requisition):
    if requisition.status != Requisition.Status.SUBMITTED:
        return False
    if board_levels(requisition):
        return True
    if not requisition.workflow_route_id or not requisition.current_level_id:
        return False
    stages = requisition.workflow_route.stages.select_related("approval_level")
    current = stages.filter(approval_level_id=requisition.current_level_id).first()
    return bool(current and any(
        is_board_level(stage.approval_level) and stage.is_required
        for stage in stages.filter(order__gt=current.order)
    ))


def overview(requisition):
    levels = board_levels(requisition)
    invitations = requisition.board_invitations.select_related("invited_by").order_by("-invited_at")
    ballot = BoardBallot.objects.filter(requisition=requisition, submitted_at=requisition.submitted_at).order_by("-pk").first()
    voted_emails = set(ballot.votes.values_list("email", flat=True)) if ballot else set()
    electorate = ballot.electorate if ballot else (electorate_for(requisition, levels[0]) if levels else [])
    member_list = board_members().exclude(pk=requisition.requester_id).order_by("pk")
    return {
        "decision_due": board_deadline(requisition),
        "ballot": ballot_summary(ballot, electorate),
        "clarifications": [clarification_data(question) for question in BoardClarification.objects.filter(
            requisition=requisition, submitted_at=requisition.submitted_at).select_related("member").order_by("-created_at")],
        "requisition": request_summary(requisition),
        "eligible": eligible(requisition),
        "reasons": [
            reason for condition, reason in (
                (requisition.is_emergency, "Emergency request"),
                (requisition.exception_authorized_at, "Exception authorised"),
                (levels, "Awaiting Board review"),
            ) if condition
        ],
        "at_board_stage": bool(levels),
        "board_stage": levels[0].name if levels else None,
        "members": [
            {"id": member.pk, "name": display_name(member), "email": member.email,
             "role": "Member", "has_signed_in": member.last_login is not None,
             "vote_recorded": member.email.lower() in voted_emails, "assigned": member.email.lower() in electorate}
            for member in member_list
        ],
        "invitations": [{**invitation_data(invitation), "vote_recorded": invitation.email.lower() in voted_emails} for invitation in invitations],
        "decisions": [
            {"decision": review.decision.lower(), "comment": review.comment,
             "reviewer": display_name(review.reviewer), "stage": review.level.name,
             "at": review.created_at}
            for review in requisition.reviews.select_related("reviewer", "level").order_by("-created_at")
            if is_board_level(review.level)
        ],
    }


def token_for(nonce):
    return f"{nonce.hex}.{salted_hmac('board-invitation-v1', nonce.hex, algorithm='sha256').hexdigest()}"


def verified_nonce(token):
    try:
        nonce = UUID(hex=token.split(".", 1)[0])
    except ValueError:
        raise NotFound("Invitation link is invalid.") from None
    if not constant_time_compare(token, token_for(nonce)):
        raise NotFound("Invitation link is invalid.")
    return nonce


def invitation_link(invitation):
    return f"{settings.FRONTEND_URL.rstrip('/')}/board-invitation/{token_for(invitation.nonce)}"


def deliver(invitation):
    link = invitation_link(invitation)
    greeting = f"Hello {invitation.full_name},"
    summary = (
        f"{display_name(invitation.invited_by)} invited you to review "
        f"REQ-{invitation.requisition_id:04d} in GreenHill PMS."
    )
    details = [f"Link expires: {invitation.expires_at.isoformat()}"]
    if invitation.decision_due:
        details.append(f"Decision due: {invitation.decision_due}")
    if invitation.message:
        details.append(invitation.message)
    body = "\n\n".join((greeting, summary, f"Accept your invitation: {link}", *details))
    try:
        sent = send_mail(
            "GreenHill PMS Board invitation", body, settings.DEFAULT_FROM_EMAIL, [invitation.email],
            branding={
                "title": "Board invitation",
                "greeting": greeting,
                "summary": summary,
                "body": "\n\n".join(details),
                "action_url": link,
                "action_label": "Accept invitation",
            },
        )
    except Exception:
        logger.warning("Board invitation delivery failed for invitation %s", invitation.pk)
        sent = 0
    BoardInvitation.objects.filter(pk=invitation.pk, nonce=invitation.nonce).update(
        delivery_status="SENT" if sent else "FAILED",
        last_error="" if sent else "Email delivery failed. Use Resend to try again.",
        **({"last_sent_at": timezone.now()} if sent else {}),
    )


class InviteeSerializer(serializers.Serializer):
    full_name = serializers.CharField(max_length=150)
    email = serializers.EmailField(max_length=254)


class InviteSerializer(serializers.Serializer):
    invitees = InviteeSerializer(many=True, allow_empty=False, max_length=50)
    expires_in_days = serializers.IntegerField(min_value=1, max_value=90)
    decision_due = serializers.DateField(allow_null=True, default=None)
    message = serializers.CharField(allow_blank=True, max_length=4000, default="")

    def validate_invitees(self, invitees):
        emails = [invitee["email"].lower() for invitee in invitees]
        if len(set(emails)) != len(emails):
            raise serializers.ValidationError("Each invitee must have a different email address.")
        return [dict(invitee, email=email) for invitee, email in zip(invitees, emails)]


class AcceptSerializer(serializers.Serializer):
    full_name = serializers.CharField(max_length=150, allow_blank=True)
    phone = serializers.CharField(max_length=40, allow_blank=True)
    password = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)
    password_confirm = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)
    confidentiality = serializers.BooleanField()

    def validate(self, data):
        if not data["confidentiality"]:
            raise serializers.ValidationError({"confidentiality": "Confirm confidentiality to continue."})
        if data["password"] != data["password_confirm"]:
            raise serializers.ValidationError({"password_confirm": "The passwords must match."})
        return data


class IsCFO(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return (
            user.is_authenticated and user.is_active and not is_invited_only(user)
            and user.groups.filter(name__iregex=r"^(cfo|chief financial officer)$").exists()
        )


def review_request(pk, *, lock=False):
    queryset = Requisition.objects.filter(archived_at__isnull=True)
    return get_object_or_404(queryset.select_for_update() if lock else queryset, pk=pk)


class BoardInvitationOverviewView(APIView):
    permission_classes = [IsInternalUser, IsNotStoreManager, IsCFO]

    def get(self, request, pk):
        return Response(overview(review_request(pk)))

    def post(self, request, pk):
        form = InviteSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        with transaction.atomic():
            requisition = review_request(pk, lock=True)
            if not eligible(requisition):
                raise ValidationError("This request has no pending or upcoming Board stage.")
            if BoardBallot.objects.filter(requisition=requisition, submitted_at=requisition.submitted_at).exists():
                raise ValidationError("The Board voter list is fixed once voting starts.")
            invitations = []
            for invitee in data["invitees"]:
                if requisition.board_invitations.filter(
                    email__iexact=invitee["email"], revoked_at__isnull=True,
                ).exists():
                    raise ValidationError({"invitees": f"{invitee['email']} already has an invitation."})
                invitation = requisition.board_invitations.create(
                    invited_by=request.user, **invitee,
                    expires_at=timezone.now() + timedelta(days=data["expires_in_days"]),
                    decision_due=data["decision_due"], message=data["message"],
                )
                invitations.append(invitation)
        for invitation in invitations:
            deliver(invitation)
        return Response(overview(requisition), status=201)


class BoardInvitationActionView(APIView):
    permission_classes = [IsInternalUser, IsNotStoreManager, IsCFO]

    def post(self, request, pk, invitation_id, action):
        with transaction.atomic():
            requisition = review_request(pk, lock=True)
            invitation = get_object_or_404(requisition.board_invitations.select_for_update(), pk=invitation_id)
            if action == "revoke":
                if BoardBallot.objects.filter(requisition=requisition, submitted_at=requisition.submitted_at, closed_at__isnull=True).exists():
                    raise ValidationError("The Board voter list is fixed once voting starts.")
                if not invitation.revoked_at:
                    invitation.revoked_at = timezone.now()
                    invitation.save(update_fields=["revoked_at"])
            else:
                if not eligible(requisition) or invitation.status not in {"PENDING", "EXPIRED"}:
                    raise ValidationError("This invitation can no longer be sent or replaced.")
                if action == "link" or invitation.status == "EXPIRED":
                    duration = invitation.expires_at - invitation.invited_at
                    if invitation.status == "EXPIRED":
                        invitation.expires_at = timezone.now() + min(duration, timedelta(days=90))
                    invitation.nonce = uuid4()
                    invitation.save(update_fields=["nonce", "expires_at"])
        if action == "resend":
            deliver(invitation)
        result = overview(requisition)
        if action == "link":
            result["link"] = invitation_link(invitation)
        return Response(result)


class BoardAcceptanceThrottle(AnonRateThrottle):
    scope = "board-invitation-accept"
    rate = "20/min"


class CanOpenBoardInvitation(BasePermission):
    def has_permission(self, request, view):
        return not request.user.is_authenticated or (
            IsInternalUser().has_permission(request, view)
            and IsNotStoreManager().has_permission(request, view)
        )


@method_decorator(ensure_csrf_cookie, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class PublicBoardInvitationView(APIView):
    permission_classes = [CanOpenBoardInvitation]

    def get_throttles(self):
        return [BoardAcceptanceThrottle()] if self.request.method == "POST" else []

    def get(self, request, token):
        invitation = get_object_or_404(BoardInvitation, nonce=verified_nonce(token), requisition__archived_at__isnull=True)
        return Response({
            **{key: value for key, value in invitation_data(invitation).items() if key in {
                "status", "full_name", "email", "invited_by", "invited_at", "expires_at", "decision_due",
            }},
            "account_exists": User.objects.filter(email__iexact=invitation.email).exists(),
            "request": request_summary(invitation.requisition),
        }, headers={"Cache-Control": "no-store"})

    def post(self, request, token):
        form = AcceptSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        nonce = verified_nonce(token)
        original = get_object_or_404(BoardInvitation, nonce=nonce)
        with transaction.atomic():
            requisition = review_request(original.requisition_id, lock=True)
            invitation = get_object_or_404(requisition.board_invitations.select_for_update(), nonce=nonce)
            if invitation.status != "PENDING" or not eligible(requisition):
                raise ValidationError("This invitation is no longer available.")

            # Serialize account creation across invitations to different requisitions.
            group, _ = Group.objects.get_or_create(name=INVITED_ROLE)
            Group.objects.select_for_update().get(pk=group.pk)
            users = list(User.objects.filter(email__iexact=invitation.email)[:2])
            if users:
                candidate = users[0]
                if len(users) != 1 or not (
                    is_invited_only(candidate) or board_members().filter(pk=candidate.pk).exists()
                ) or candidate.pk == requisition.requester_id:
                    raise PermissionDenied("This email cannot be used for Board invitation access.")
                user = authenticate(request, username=candidate.username, password=data["password"])
                if user is None:
                    raise PermissionDenied("Invalid password.")
            else:
                full_name = data["full_name"]
                if not full_name:
                    raise ValidationError({"full_name": "Enter your full name."})
                first_name, _, last_name = full_name.partition(" ")
                user = User(username=f"board-{uuid4().hex}", email=invitation.email,
                            first_name=first_name, last_name=last_name, phone=data["phone"])
                try:
                    validate_password(data["password"], user)
                except DjangoValidationError as error:
                    raise ValidationError({"password": error.messages}) from error
                user.set_password(data["password"])
                user.save()
                user.groups.add(group)
            invitation.accepted_by = user
            invitation.accepted_at = timezone.now()
            invitation.save(update_fields=["accepted_by", "accepted_at"])
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return Response({**_session_data(request), "request_id": requisition.pk},
                        headers={"Cache-Control": "no-store"})


class MyBoardInvitationsView(APIView):
    def get(self, request):
        invitations = accepted_invitations(request.user).select_related("requisition", "invited_by")
        return Response({
            "invited_only": is_invited_only(request.user),
            "invitations": [
                {"id": item.pk, "invited_by": display_name(item.invited_by),
                 "decision_due": item.decision_due, "accepted_at": item.accepted_at,
                 "request": {"id": item.requisition_id, "reference": f"REQ-{item.requisition_id:04d}",
                             "title": item.requisition.title}}
                for item in invitations.order_by("-accepted_at")
                if board_levels(item.requisition)
            ],
        })


def eligible_for_level(user, requisition, level):
    if not user.is_authenticated or not user.is_active or user.pk == requisition.requester_id:
        return False
    if not IsInternalUser().has_permission(SimpleNamespace(user=user), None) or not IsNotStoreManager().has_permission(SimpleNamespace(user=user), None):
        return False
    rule, recipients = escalation_recipients(requisition, level)
    return user.pk not in excluded_approver_ids(level, requisition) and not (
        rule and rule.transfer_approval and recipients
    )


def board_decision_level(user, requisition):
    if not user.is_authenticated or not exception_authorization_valid(requisition):
        return None
    if not (board_members().filter(pk=user.pk).exists() or (is_invited_only(user) and active_assignment(user, requisition))):
        return None
    for level in board_levels(requisition):
        if eligible_for_level(user, requisition, level):
            return level
    return None


def electorate_for(requisition, level):
    """Freeze the eligible permanent members and valid invitees on the first vote."""
    emails = {member.email.lower() for member in board_members()
              if eligible_for_level(member, requisition, level)}
    for invitation in requisition.board_invitations.filter(revoked_at__isnull=True):
        if invitation.status not in {"PENDING", "ACCEPTED"}:
            continue
        if invitation.accepted_by_id and not eligible_for_level(invitation.accepted_by, requisition, level):
            continue
        if not invitation.accepted_by_id:
            existing = User.objects.filter(email__iexact=invitation.email)
            if existing.exists() and not all(
                (is_invited_only(user) or board_members().filter(pk=user.pk).exists())
                and eligible_for_level(user, requisition, level) for user in existing
            ):
                continue
        if User.objects.filter(pk=requisition.requester_id, email__iexact=invitation.email).exists():
            continue
        emails.add(invitation.email.lower())
    return sorted(emails)


def voter_email(user, requisition):
    invitation = active_assignment(user, requisition)
    return (invitation.email if invitation else user.email).lower()


def board_deadline(requisition):
    return BoardReviewDeadline.objects.filter(requisition=requisition, submitted_at=requisition.submitted_at).values_list("decision_due", flat=True).first()


def ballot_summary(ballot, electorate=None):
    electorate = ballot.electorate if ballot else (electorate or [])
    superseded = bool(ballot and not ballot.closed_at and
        (ballot.requisition.submitted_at != ballot.submitted_at or not any(level.pk == ballot.level_id for level in board_levels(ballot.requisition))))
    return {
        "assigned_count": len(electorate),
        "votes_cast": ballot.votes.count() if ballot else 0,
        "required_majority": len(electorate) // 2 + 1 if electorate else 0,
        "closed": bool(ballot and ballot.closed_at) or superseded,
        "outcome": "superseded" if superseded else (ballot.outcome if ballot else ""),
    }


class BoardReviewQueueView(APIView):
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    def get(self, request):
        queryset = Requisition.objects.filter(
            status=Requisition.Status.SUBMITTED, archived_at__isnull=True,
        ).select_related("current_level", "requester", "department").prefetch_related("items")
        if is_invited_only(request.user):
            queryset = queryset.filter(pk__in=accepted_invitations(request.user).values("requisition_id"))
        elif not board_members().filter(pk=request.user.pk).exists():
            raise PermissionDenied("Board access is required.")
        rows = []
        for requisition in queryset.order_by("-submitted_at", "-pk"):
            level = board_decision_level(request.user, requisition)
            if level is None:
                continue
            ballot = find_ballot(requisition, level)
            email = voter_email(request.user, requisition)
            electorate = ballot.electorate if ballot else electorate_for(requisition, level)
            if email not in electorate or (ballot and (ballot.closed_at or ballot.votes.filter(member=request.user).exists())):
                continue
            invitation = active_assignment(request.user, requisition)
            rows.append({
                **request_summary(requisition), "status": requisition.status,
                "requester": display_name(requisition.requester), "submitted_at": requisition.submitted_at,
                "board_level": level.name, "requires_board_attention": True,
                "decision_due": board_deadline(requisition) or (invitation.decision_due if invitation else None),
                "clarifications": [clarification_data(entry) for entry in BoardClarification.objects.filter(
                    requisition=requisition, level=level, submitted_at=requisition.submitted_at, member=request.user
                ).order_by("-created_at")],
                **ballot_summary(ballot, electorate),
            })
        paginator = PageNumberPagination()
        return paginator.get_paginated_response(paginator.paginate_queryset(rows, request, view=self))


class BoardPersonalDecisionHistoryView(APIView):
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    def get(self, request):
        if not (is_invited_only(request.user) or board_members().filter(pk=request.user.pk).exists()):
            raise PermissionDenied("Board access is required.")
        votes = BoardVote.objects.filter(member=request.user, ballot__requisition__archived_at__isnull=True)
        if is_invited_only(request.user):
            votes = votes.filter(ballot__requisition_id__in=accepted_invitations(request.user).values("requisition_id"))
        votes = votes.select_related("ballot__requisition", "ballot__level").order_by("-created_at")
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(votes, request, view=self)
        return paginator.get_paginated_response([
            {**request_summary(vote.ballot.requisition), **ballot_summary(vote.ballot),
             "board_level": vote.ballot.level.name, "my_vote": vote.choice,
             "submitted_at": vote.ballot.submitted_at, "status": vote.ballot.requisition.status,
             "comment": vote.comment, "receipt": str(vote.receipt), "voted_at": vote.created_at,
             "closed_at": vote.ballot.closed_at}
            for vote in page
        ])


class BoardDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approved", "rejected", "abstained"])
    comment = serializers.CharField(required=False, allow_blank=True, max_length=4000)


def active_assignment(user, requisition):
    return accepted_invitations(user).filter(requisition=requisition).first()


def find_ballot(requisition, level):
    return BoardBallot.objects.filter(
        requisition=requisition, level=level, submitted_at=requisition.submitted_at,
    ).first()


class BoardDecisionView(APIView):
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    @transaction.atomic
    def post(self, request, pk):
        form = BoardDecisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        decision = form.validated_data["decision"]
        comment = form.validated_data.get("comment", "")
        requisition = review_request(pk, lock=True)
        level = board_decision_level(request.user, requisition)
        invitation = active_assignment(request.user, requisition)
        if level is None or requisition.submitted_at is None:
            raise PermissionDenied("You have no pending Board decision for this request.")
        if decision == "rejected" and not comment.strip():
            raise ValidationError({"comment": "Give a reason for voting No."})
        due = board_deadline(requisition) or (invitation.decision_due if invitation else None)
        if due and timezone.localdate(timezone=ZoneInfo("Africa/Kampala")) > due:
            raise ValidationError("The Board decision deadline has passed.")

        ballot = find_ballot(requisition, level)
        if ballot is None:
            electorate = electorate_for(requisition, level)
            if len(electorate) < 3:
                raise ValidationError("At least three eligible Board reviewers are required before voting starts.")
            ballot = BoardBallot.objects.create(
                requisition=requisition, level=level, submitted_at=requisition.submitted_at, electorate=electorate,
            )

        email = voter_email(request.user, requisition)
        if ballot.closed_at or email not in ballot.electorate:
            raise PermissionDenied("This Board ballot is closed or unavailable to you.")
        if ballot.votes.filter(email=email).exists() or ballot.votes.filter(member=request.user).exists():
            raise ValidationError("Your vote has already been recorded.")
        vote = ballot.votes.create(member=request.user, email=email, choice=decision, comment=comment)
        choices = list(ballot.votes.values_list("choice", flat=True))
        needed = len(ballot.electorate) // 2 + 1
        yes = choices.count("approved")
        remaining = len(ballot.electorate) - len(choices)

        if yes >= needed or yes + remaining < needed:
            outcome = "approved" if yes >= needed else "rejected"
            handler = RequisitionApproveView() if outcome == "approved" else RequisitionRejectView()
            summary = (
                "The Board approved this request by majority vote."
                if outcome == "approved" else "The Board did not reach the required majority."
            )
            response = handler.record_decision(
                request, requisition, {"comment": summary, "reason": summary}, board_level=level,
            )
            if response.status_code != 200:
                transaction.set_rollback(True)
                return response
            ballot.closed_at = timezone.now()
            ballot.outcome = outcome
            ballot.save(update_fields=["closed_at", "outcome"])
            if requisition.status == Requisition.Status.APPROVED:
                procurement = User.objects.filter(
                    is_active=True, groups__name__iregex=PROCUREMENT_ROLE_PATTERN,
                ).exclude(pk=requisition.requester_id).distinct()
                notify_users(
                    procurement, event=NotificationEvent.GENERAL,
                    title="Board-approved requisition ready for procurement",
                    message=f"{requisition.title} is ready for sourcing after Board approval.",
                    related=requisition,
                )

        return Response({
            "id": pk, "status": requisition.status, "decision": decision,
            "receipt": str(vote.receipt), "votes_cast": len(choices),
            **ballot_summary(ballot),
        })


def clarification_data(question):
    return {"id": question.pk, "question": question.question, "member": display_name(question.member),
            "response": question.response, "created_at": question.created_at, "resolved_at": question.resolved_at}


class BoardClarificationView(APIView):
    permission_classes = [IsAuthenticated, IsInternalUser, IsNotStoreManager]

    @transaction.atomic
    def post(self, request, pk):
        requisition = review_request(pk, lock=True)
        level = board_decision_level(request.user, requisition)
        if level is None or not requisition.submitted_at:
            raise PermissionDenied("No pending Board review.")
        ballot = find_ballot(requisition, level)
        if ballot and (ballot.closed_at or voter_email(request.user, requisition) not in ballot.electorate
                       or ballot.votes.filter(member=request.user).exists()):
            raise PermissionDenied("Your Board review is no longer pending.")
        form = serializers.CharField(max_length=4000, trim_whitespace=True)
        question = form.run_validation(request.data.get("question", ""))
        entry = BoardClarification.objects.create(requisition=requisition, level=level,
            submitted_at=requisition.submitted_at, member=request.user, question=question)
        notify_users(User.objects.filter(is_active=True, groups__name__iregex=r"^(cfo|chief financial officer)$").distinct(),
            event=NotificationEvent.GENERAL, title="Board clarification requested",
            message=f"Additional information requested for {requisition.title}.", related=requisition)
        return Response(clarification_data(entry), status=201)


class BoardClarificationResponseView(APIView):
    permission_classes = [IsInternalUser, IsNotStoreManager, IsCFO]

    @transaction.atomic
    def post(self, request, pk, question_id):
        requisition = review_request(pk, lock=True)
        entry = get_object_or_404(BoardClarification, pk=question_id, requisition=requisition,
                                  submitted_at=requisition.submitted_at, resolved_at__isnull=True)
        entry.response = serializers.CharField(max_length=4000).run_validation(request.data.get("response", ""))
        entry.resolved_at = timezone.now()
        entry.resolved_by = request.user
        entry.save(update_fields=["response", "resolved_at", "resolved_by"])
        notify_users([entry.member], event=NotificationEvent.GENERAL, title="Board clarification answered",
                     message=f"Additional information is available for {requisition.title}.", related=requisition)
        return Response(overview(requisition))


class BoardReminderView(APIView):
    permission_classes = [IsInternalUser, IsNotStoreManager, IsCFO]

    @transaction.atomic
    def post(self, request, pk, member_id):
        requisition = review_request(pk, lock=True)
        levels = board_levels(requisition)
        member = get_object_or_404(User, pk=member_id, is_active=True)
        if not levels or not board_decision_level(member, requisition):
            raise ValidationError("This member has no pending Board review.")
        ballot = find_ballot(requisition, levels[0])
        if ballot and (ballot.closed_at or voter_email(member, requisition) not in ballot.electorate
                       or ballot.votes.filter(member=member).exists()):
            raise ValidationError("This member has no pending Board review.")
        notify_users([member], event=NotificationEvent.GENERAL, title="Board vote reminder",
                     message=f"Your Board review of {requisition.title} is pending.", related=requisition,
                     deduplication_key=f"board-reminder:{pk}:{requisition.submitted_at}:{member_id}:{timezone.localdate()}")
        return Response(overview(requisition))


class BoardDeadlineView(APIView):
    permission_classes = [IsInternalUser, IsNotStoreManager, IsCFO]

    @transaction.atomic
    def post(self, request, pk):
        requisition = review_request(pk, lock=True)
        if not eligible(requisition) or not requisition.submitted_at:
            raise ValidationError("This request has no pending or upcoming Board stage.")
        due = serializers.DateField().run_validation(request.data.get("decision_due"))
        if due < timezone.localdate(timezone=ZoneInfo("Africa/Kampala")):
            raise ValidationError("Choose a current or future deadline.")
        BoardReviewDeadline.objects.update_or_create(requisition=requisition, submitted_at=requisition.submitted_at,
            defaults={"decision_due": due, "updated_by": request.user})
        return Response(overview(requisition))
