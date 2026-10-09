from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from core.permissions import IsAdminOrReadOnly
from audit.mixins import AuditedViewSetMixin

from .models import Notification, NotificationRule, NotificationTemplate
from .serializers import (
    NotificationRuleSerializer,
    NotificationSerializer,
    NotificationTemplateSerializer,
)


class NotificationTemplateViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = NotificationTemplate.objects.all()
    serializer_class = NotificationTemplateSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "notifications"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        event = self.request.query_params.get("event")
        if event:
            queryset = queryset.filter(event=event)
        return queryset


class NotificationRuleViewSet(AuditedViewSetMixin, ModelViewSet):
    queryset = NotificationRule.objects.select_related("template")
    serializer_class = NotificationRuleSerializer
    permission_classes = [IsAdminOrReadOnly]
    audit_module = "notifications"
    audit_notify = True

    def get_queryset(self):
        queryset = super().get_queryset()
        event = self.request.query_params.get("event")
        if event:
            queryset = queryset.filter(event=event)
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        return queryset


class NotificationViewSet(ReadOnlyModelViewSet):
    """A user's own notifications."""

    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = Notification.objects.filter(recipient=self.request.user)
        unread = self.request.query_params.get("unread")
        if unread is not None and unread.lower() == "true":
            queryset = queryset.filter(is_read=False)
        return queryset

    @extend_schema(
        tags=["Notifications"],
        summary="Mark a notification as read",
        request=None,
        responses=NotificationSerializer,
    )
    @action(detail=True, methods=["post"])
    def read(self, request, pk=None):
        notification = self.get_object()
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(update_fields=["is_read", "read_at"])
        return Response(NotificationSerializer(notification).data)

    @extend_schema(
        tags=["Notifications"],
        summary="Mark all notifications as read",
        request=None,
        responses={200: None},
    )
    @action(detail=False, methods=["post"])
    def read_all(self, request):
        updated = self.get_queryset().filter(is_read=False).update(
            is_read=True, read_at=timezone.now()
        )
        return Response({"updated": updated}, status=status.HTTP_200_OK)
