from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import acts_as_admin
from notifications.services import notify_user
from .models import RequisitionMessage
from .services import get_approvers, current_approval_levels
from .views import RequisitionAccessMixin


class RequestMessageSerializer(serializers.ModelSerializer):
    body = serializers.CharField(max_length=2000, allow_blank=False, trim_whitespace=True)

    class Meta:
        model = RequisitionMessage
        fields = ["id", "author", "author_name", "body", "created_at"]
        read_only_fields = ["id", "author", "author_name", "created_at"]


class RequisitionMessagesView(RequisitionAccessMixin, APIView):
    def participants(self, requisition):
        users = {requisition.requester_id: requisition.requester}
        for review in requisition.reviews.select_related("reviewer"):
            if review.reviewer:
                users[review.reviewer_id] = review.reviewer
        for level in current_approval_levels(requisition):
            for user in get_approvers(level, requisition):
                users[user.pk] = user
        return users

    def check_participant(self, requisition):
        participants = self.participants(requisition)
        user = self.request.user
        if user.pk not in participants and not acts_as_admin(user):
            raise PermissionDenied("Only the requester and reviewers can read or send messages.")
        return participants

    @extend_schema(tags=["REQUISITIONS"], summary="List request messages", responses=RequestMessageSerializer(many=True))
    def get(self, request, pk):
        requisition = self.get_object(pk)
        self.check_participant(requisition)
        return Response(RequestMessageSerializer(requisition.messages.all(), many=True).data)

    @extend_schema(
        tags=["REQUISITIONS"], summary="Send a request message",
        request=RequestMessageSerializer, responses={201: RequestMessageSerializer},
    )
    @transaction.atomic
    def post(self, request, pk):
        requisition = self.get_locked_object(pk)
        participants = self.check_participant(requisition)
        serializer = RequestMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        message = serializer.save(requisition=requisition, author=request.user,
                                  author_name=(request.user.get_full_name().strip() or request.user.username)[:150])
        record_audit(action=AuditLog.Action.CREATE, module="requisitions", request=request,
                     instance=requisition, details="Request message added.", changes={"message_id": message.pk})
        # A requester contacts the latest reviewer; a reviewer replies to the requester.
        recipients = [requisition.requester] if request.user.pk != requisition.requester_id else []
        if not recipients:
            if requisition.status == "SUBMITTED":
                recipients = [user for level in current_approval_levels(requisition) for user in get_approvers(level, requisition)]
            latest = requisition.reviews.select_related("reviewer").last()
            if not recipients and latest and latest.reviewer:
                recipients = [latest.reviewer]
            if not recipients:
                recipients = list(participants.values())
        for recipient in {user.pk: user for user in recipients}.values():
            if recipient.pk != request.user.pk and recipient.is_active:
                notify_user(recipient, title=f"New message: {requisition.title}", message=message.body,
                            related=requisition, deduplication_key=f"request-message:{message.pk}:{recipient.pk}")
        return Response(serializer.data, status=status.HTTP_201_CREATED)
