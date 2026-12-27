"""Questions a requester asks a team while still preparing a request.

Drafts are private to their owner, so the people asked see the question and the
request's lines here, never the draft itself or any amount.
"""
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import IsRequester
from departments.reviewers import department_reviewer_q
from notifications.services import notify_user
from shared_auth.grants import (
    PROCUREMENT_OFFICER_PERMISSION, REVIEW_PERMISSION, STORE_PERMISSION, assignable_staff, users_with_permission,
)

from .models import ClarificationTeam, Requisition, RequisitionMessage
from .services import is_editable


def team_members(team, requisition):
    """The active staff who answer for ``team`` on this request."""
    if team == ClarificationTeam.TECHNICAL:
        reviewers = assignable_staff(REVIEW_PERMISSION)
        departments = set(requisition.items.filter(
            catalogue_item__reviewer_category__isnull=False,
        ).values_list("catalogue_item__reviewer_category__department_id", flat=True))
        # The reviewers of the chosen items know them best; before any item is
        # chosen, or when none has a reviewer, any reviewer may help.
        relevant = reviewers.filter(department_reviewer_q(pk__in=departments)).exclude(pk=requisition.requester_id)
        members = relevant if relevant.exists() else reviewers
    else:
        permission = PROCUREMENT_OFFICER_PERMISSION if team == ClarificationTeam.PROCUREMENT else STORE_PERMISSION
        members = users_with_permission(permission)
    return members.exclude(pk=requisition.requester_id).distinct()


def _name(user):
    return (user.get_full_name().strip() or user.get_username())[:150]


class ClarificationInputSerializer(serializers.Serializer):
    team = serializers.ChoiceField(choices=ClarificationTeam.choices)
    message = serializers.CharField(max_length=2000, trim_whitespace=True)


class ClarificationReplyInputSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=2000, trim_whitespace=True)


class ClarificationMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = RequisitionMessage
        fields = ["id", "author", "author_name", "body", "created_at"]


class ClarificationSerializer(ClarificationMessageSerializer):
    team_name = serializers.CharField(source="get_team_display")
    replies = ClarificationMessageSerializer(many=True)
    requisition_title = serializers.CharField(source="requisition.title")
    items = serializers.SerializerMethodField()

    class Meta(ClarificationMessageSerializer.Meta):
        fields = [*ClarificationMessageSerializer.Meta.fields, "team", "team_name", "replies",
                  "requisition", "requisition_title", "items"]

    def get_items(self, obj) -> list[dict]:
        return [
            {"id": item.pk, "name": item.display_name, "quantity": item.quantity, "unit": item.unit,
             "specification": item.custom_details or item.notes}
            for item in obj.requisition.items.all()
        ]


def _questions():
    return RequisitionMessage.objects.exclude(team="").filter(
        question__isnull=True, requisition__archived_at__isnull=True,
    ).select_related("requisition").prefetch_related("replies", "requisition__items__catalogue_item")


class RequisitionClarificationsView(APIView):
    """A requester's own questions about one request."""

    permission_classes = [IsRequester]

    @extend_schema(tags=["REQUISITIONS"], summary="List my clarification questions",
                   responses=ClarificationSerializer(many=True))
    def get(self, request, pk):
        requisition = get_object_or_404(Requisition, pk=pk, requester=request.user)
        return Response(ClarificationSerializer(_questions().filter(requisition=requisition), many=True).data)

    @extend_schema(tags=["REQUISITIONS"], summary="Ask a team to clarify a specification",
                   request=ClarificationInputSerializer, responses={201: ClarificationSerializer})
    @transaction.atomic
    def post(self, request, pk):
        requisition = get_object_or_404(
            Requisition.objects.select_for_update(), pk=pk, requester=request.user, archived_at__isnull=True,
        )
        if not is_editable(requisition):
            raise ValidationError({"detail": "Clarification can only be requested while you can still edit the request."})
        form = ClarificationInputSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        team = ClarificationTeam(form.validated_data["team"])
        members = list(team_members(team, requisition))
        if not members:
            raise ValidationError({"detail": f"Nobody is available in the {team.label}. Choose another team or ask your administrator."})
        question = RequisitionMessage.objects.create(
            requisition=requisition, author=request.user, author_name=_name(request.user),
            body=form.validated_data["message"], team=team,
        )
        question.recipients.set(members)
        record_audit(action=AuditLog.Action.CREATE, module="requisitions", request=request, instance=requisition,
                     details=f"Clarification requested from the {team.label}.", changes={"message_id": question.pk})
        for member in members:
            notify_user(member, title=f"Clarification needed: {requisition.title}"[:255],
                        message=f"{question.author_name}: {question.body}", related=question,
                        deduplication_key=f"clarification:{question.pk}")
        return Response(ClarificationSerializer(_questions().get(pk=question.pk)).data, status=status.HTTP_201_CREATED)


class ClarificationView(APIView):
    """One question, for the requester and the people it was sent to."""

    permission_classes = [IsRequester]

    def get_question(self, pk):
        question = get_object_or_404(_questions(), pk=pk)
        user = self.request.user
        if question.requisition.requester_id != user.pk and not question.recipients.filter(pk=user.pk).exists():
            raise Http404
        return question

    @extend_schema(tags=["REQUISITIONS"], summary="Read a clarification question", responses=ClarificationSerializer)
    def get(self, request, pk):
        return Response(ClarificationSerializer(self.get_question(pk)).data)

    @extend_schema(tags=["REQUISITIONS"], summary="Reply to a clarification question",
                   request=ClarificationReplyInputSerializer, responses={201: ClarificationSerializer})
    @transaction.atomic
    def post(self, request, pk):
        question = self.get_question(pk)
        form = ClarificationReplyInputSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        requisition = question.requisition
        reply = RequisitionMessage.objects.create(
            requisition=requisition, question=question, author=request.user,
            author_name=_name(request.user), body=form.validated_data["message"],
        )
        record_audit(action=AuditLog.Action.CREATE, module="requisitions", request=request, instance=requisition,
                     details="Clarification reply added.", changes={"message_id": reply.pk})
        if request.user.pk == requisition.requester_id:
            recipients = question.recipients.filter(is_active=True)
        else:
            recipients = [requisition.requester] if requisition.requester.is_active else []
        for recipient in recipients:
            notify_user(recipient, title=f"Clarification reply: {requisition.title}"[:255],
                        message=f"{reply.author_name}: {reply.body}", related=question,
                        deduplication_key=f"clarification-reply:{reply.pk}")
        return Response(ClarificationSerializer(_questions().get(pk=question.pk)).data, status=status.HTTP_201_CREATED)
