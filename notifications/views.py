from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from audit.services import audited_create, audited_delete, audited_update
from core.permissions import IsAdminOrReadOnly
from core.temp_auth import current_user

from .models import Notification, NotificationEvent, NotificationRule, NotificationTemplate
from .serializers import (
    NotificationRuleSerializer,
    NotificationSerializer,
    NotificationTemplateSerializer,
)


def _user_notifications(user):
    queryset = Notification.objects.filter(recipient=user)
    if user.groups.filter(name__iexact="Reviewer").exists():
        queryset = queryset.exclude(event=NotificationEvent.BUDGET_EXHAUSTION)
    return queryset


# ---------------------------------------------------------------- templates
class NotificationTemplateListView(GenericAPIView):
    queryset = NotificationTemplate.objects.all()
    serializer_class = NotificationTemplateSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        event = self.request.query_params.get("event")
        if event:
            queryset = queryset.filter(event=event)
        return queryset

    @extend_schema(
        tags=["NOTIFICATION TEMPLATES"],
        summary="List notification templates",
        parameters=[OpenApiParameter("event", OpenApiTypes.STR, description="Filter by event")],
        responses=NotificationTemplateSerializer(many=True),
    )
    def get(self, request):
        page = self.paginate_queryset(self.get_queryset())
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(self.get_queryset(), many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["NOTIFICATION TEMPLATES"],
        summary="Create a notification template",
        request=NotificationTemplateSerializer,
        responses={201: NotificationTemplateSerializer},
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_create(serializer, request, "notifications", notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class NotificationTemplateDetailView(GenericAPIView):
    queryset = NotificationTemplate.objects.all()
    serializer_class = NotificationTemplateSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    @extend_schema(
        tags=["NOTIFICATION TEMPLATES"],
        summary="Retrieve a notification template",
        responses=NotificationTemplateSerializer,
    )
    def get(self, request, pk):
        template = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(template).data)

    @extend_schema(
        tags=["NOTIFICATION TEMPLATES"],
        summary="Replace a notification template",
        request=NotificationTemplateSerializer,
        responses=NotificationTemplateSerializer,
    )
    def put(self, request, pk):
        template = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(template, data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "notifications", notify=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["NOTIFICATION TEMPLATES"],
        summary="Update a notification template",
        request=NotificationTemplateSerializer,
        responses=NotificationTemplateSerializer,
    )
    def patch(self, request, pk):
        template = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(template, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "notifications", notify=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["NOTIFICATION TEMPLATES"],
        summary="Delete a notification template",
        responses={204: None},
    )
    def delete(self, request, pk):
        template = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(template, request, "notifications", notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# -------------------------------------------------------------------- rules
class NotificationRuleListView(GenericAPIView):
    queryset = NotificationRule.objects.select_related("template")
    serializer_class = NotificationRuleSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    def get_queryset(self):
        queryset = super().get_queryset()
        event = self.request.query_params.get("event")
        if event:
            queryset = queryset.filter(event=event)
        active = self.request.query_params.get("is_active")
        if active is not None:
            queryset = queryset.filter(is_active=active.lower() == "true")
        return queryset

    @extend_schema(
        tags=["NOTIFICATION RULES"],
        summary="List notification rules",
        parameters=[
            OpenApiParameter("event", OpenApiTypes.STR, description="Filter by event"),
            OpenApiParameter("is_active", OpenApiTypes.BOOL, description="Filter by active state"),
        ],
        responses=NotificationRuleSerializer(many=True),
    )
    def get(self, request):
        page = self.paginate_queryset(self.get_queryset())
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(self.get_queryset(), many=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["NOTIFICATION RULES"],
        summary="Create a notification rule",
        request=NotificationRuleSerializer,
        responses={201: NotificationRuleSerializer},
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_create(serializer, request, "notifications", notify=True)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class NotificationRuleDetailView(GenericAPIView):
    queryset = NotificationRule.objects.select_related("template")
    serializer_class = NotificationRuleSerializer
    permission_classes = [AllowAny]  # NOTE: Change to IsAdminOrReadOnly before wider deployment.

    @extend_schema(
        tags=["NOTIFICATION RULES"],
        summary="Retrieve a notification rule",
        responses=NotificationRuleSerializer,
    )
    def get(self, request, pk):
        rule = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(rule).data)

    @extend_schema(
        tags=["NOTIFICATION RULES"],
        summary="Replace a notification rule",
        request=NotificationRuleSerializer,
        responses=NotificationRuleSerializer,
    )
    def put(self, request, pk):
        rule = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(rule, data=request.data)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "notifications", notify=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["NOTIFICATION RULES"],
        summary="Update a notification rule",
        request=NotificationRuleSerializer,
        responses=NotificationRuleSerializer,
    )
    def patch(self, request, pk):
        rule = get_object_or_404(self.get_queryset(), pk=pk)
        serializer = self.get_serializer(rule, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        audited_update(serializer, request, "notifications", notify=True)
        return Response(serializer.data)

    @extend_schema(
        tags=["NOTIFICATION RULES"],
        summary="Delete a notification rule",
        responses={204: None},
    )
    def delete(self, request, pk):
        rule = get_object_or_404(self.get_queryset(), pk=pk)
        audited_delete(rule, request, "notifications", notify=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------ notifications
class NotificationListView(GenericAPIView):
    """A user's own notifications."""

    serializer_class = NotificationSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = current_user(self.request)
        if user is None:
            return Notification.objects.none()
        queryset = _user_notifications(user)
        unread = self.request.query_params.get("unread")
        if unread is not None and unread.lower() == "true":
            queryset = queryset.filter(is_read=False)
        event = self.request.query_params.get("event")
        if event:
            queryset = queryset.filter(event=event)
        return queryset

    @extend_schema(
        tags=["NOTIFICATIONS"],
        summary="List my notifications",
        parameters=[
            OpenApiParameter("unread", OpenApiTypes.BOOL, description="Only unread"),
            OpenApiParameter(
                "event", OpenApiTypes.STR, description="Filter by event (e.g. delivered)"
            ),
        ],
        responses=NotificationSerializer(many=True),
    )
    def get(self, request):
        page = self.paginate_queryset(self.get_queryset())
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(self.get_queryset(), many=True)
        return Response(serializer.data)


class NotificationDetailView(GenericAPIView):
    serializer_class = NotificationSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = current_user(self.request)
        if user is None:
            return Notification.objects.none()
        return _user_notifications(user)

    @extend_schema(
        tags=["NOTIFICATIONS"],
        summary="Retrieve one of my notifications",
        responses=NotificationSerializer,
    )
    def get(self, request, pk):
        notification = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(self.get_serializer(notification).data)


class NotificationReadView(GenericAPIView):
    serializer_class = NotificationSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = current_user(self.request)
        if user is None:
            return Notification.objects.none()
        return _user_notifications(user)

    @extend_schema(
        tags=["NOTIFICATIONS"],
        summary="Mark a notification as read",
        request=None,
        responses=NotificationSerializer,
    )
    def post(self, request, pk):
        notification = get_object_or_404(self.get_queryset(), pk=pk)
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(update_fields=["is_read", "read_at"])
        return Response(self.get_serializer(notification).data)


class NotificationReadAllView(GenericAPIView):
    serializer_class = NotificationSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["NOTIFICATIONS"],
        summary="Mark all notifications as read",
        request=None,
        responses={200: {"type": "object", "properties": {"updated": {"type": "integer"}}}},
    )
    def post(self, request):
        user = current_user(request)
        if user is None:
            return Response({"updated": 0}, status=status.HTTP_200_OK)
        updated = _user_notifications(user).filter(is_read=False).update(
            is_read=True, read_at=timezone.now()
        )
        return Response({"updated": updated}, status=status.HTTP_200_OK)
