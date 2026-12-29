from datetime import timedelta

from core.read_cache import cached_read
from django.db import transaction
from django.db.models import CharField, Q
from django.db.models.functions import Cast
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from audit.models import AuditLog
from audit.services import audited_create, audited_delete, audited_update, record_audit
from core.permissions import CanAccessFinance, FINANCE_ROLE_PATTERN, IsActiveUser, IsAdminOrReadOnly

from .models import Notification, NotificationEvent, NotificationRule, NotificationTemplate
from .serializers import (
    NotificationFilterSerializer,
    NotificationRuleSerializer,
    NotificationSerializer,
    NotificationTemplateSerializer,
)

from .services import approval_notice_visible, mark_notification_read, notification_action_required, notification_requisitions


# ---------------------------------------------------------------- templates
class NotificationTemplateListView(GenericAPIView):
    queryset = NotificationTemplate.objects.all()
    serializer_class = NotificationTemplateSerializer
    permission_classes = [IsAdminOrReadOnly]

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
    permission_classes = [IsAdminOrReadOnly]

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
    permission_classes = [IsAdminOrReadOnly]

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
    permission_classes = [IsAdminOrReadOnly]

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
class NotificationAccessMixin:
    serializer_class = NotificationSerializer
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsActiveUser]
    finance_only = False

    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return Notification.objects.none()
        queryset = Notification.objects.filter(recipient=self.request.user).select_related("approval_level")
        candidates = list(queryset.filter(event__in=[NotificationEvent.APPROVAL_REQUEST, NotificationEvent.APPROVAL_OVERDUE]))
        requests = notification_requisitions(candidates)
        denied = [alert.pk for alert in candidates
                  if not approval_notice_visible(alert, requests.get(alert.related_id), self.request.user)]
        queryset = queryset.exclude(pk__in=denied)
        if self.finance_only:
            queryset = queryset.filter(
                Q(approval_level__role__iregex=FINANCE_ROLE_PATTERN) | Q(event=NotificationEvent.FINANCE_ESCALATION) | Q(related_type="catalogue.CatalogueSubmission", event=NotificationEvent.APPROVAL_REQUEST),
            )
        elif not CanAccessFinance().has_permission(self.request, self):
            candidates = list(queryset.filter(approval_level__role__iregex=FINANCE_ROLE_PATTERN))
            requests = notification_requisitions(candidates)
            allowed = [item.pk for item in candidates if notification_action_required(
                item, requests.get(item.related_id), self.request.user, {})]
            queryset = queryset.exclude(Q(approval_level__role__iregex=FINANCE_ROLE_PATTERN) & ~Q(pk__in=allowed))
        # Plain mappings keep absent optional booleans absent (QueryDict uses HTML defaults).
        filters = NotificationFilterSerializer(data=self.request.query_params.dict())
        filters.is_valid(raise_exception=True)
        data = filters.validated_data
        if data.get("unread"):
            queryset = queryset.filter(is_read=False)
        for name in ("is_read", "event"):
            if name in data:
                queryset = queryset.filter(**{name: data[name]})
        now = timezone.now()
        if "min_age_days" in data:
            queryset = queryset.filter(created_at__lte=now - timedelta(days=data["min_age_days"]))
        if "max_age_days" in data:
            queryset = queryset.filter(created_at__gte=now - timedelta(days=data["max_age_days"]))
        from requisitions.models import Requisition
        requests = Requisition.objects.annotate(notification_id=Cast("pk", CharField()))
        if "department" in data or "status" in data:
            if "department" in data:
                requests = requests.filter(department_id=data["department"])
            if "status" in data:
                requests = requests.filter(status=data["status"])
            queryset = queryset.filter(related_type="requisitions.Requisition", related_id__in=requests.values("notification_id"))
        if "overdue" in data or "urgency" in data:
            candidates = list(queryset.filter(due_at__lte=now, resolved_at__isnull=True))
            requisitions = notification_requisitions(candidates)
            decisions = {}
            overdue_ids = [item.pk for item in candidates if notification_action_required(
                item, requisitions.get(item.related_id), self.request.user, decisions,
            )]
            if "overdue" in data:
                queryset = queryset.filter(pk__in=overdue_ids) if data["overdue"] else queryset.exclude(pk__in=overdue_ids)
            if "urgency" in data:
                emergency_ids = Requisition.objects.filter(is_emergency=True).annotate(notification_id=Cast("pk", CharField()))
                urgent = Q(pk__in=overdue_ids) | Q(
                    related_type="requisitions.Requisition", related_id__in=emergency_ids.values("notification_id"),
                )
                queryset = queryset.filter(urgent) if data["urgency"] == "high" else queryset.exclude(urgent)
        return queryset

    def get_serializer(self, instance=None, *args, **kwargs):
        context = kwargs.pop("context", self.get_serializer_context())
        if instance is not None:
            rows = list(instance) if kwargs.get("many") else [instance]
            context.update(requisitions=notification_requisitions(rows), now=timezone.now(), decision_levels={})
            instance = rows if kwargs.get("many") else instance
        return super().get_serializer(instance, *args, context=context, **kwargs)


class NotificationListView(NotificationAccessMixin, GenericAPIView):
    @extend_schema(
        tags=["NOTIFICATIONS"], summary="List my notifications",
        parameters=[NotificationFilterSerializer], responses=NotificationSerializer(many=True),
    )
    @cached_read
    def get(self, request):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(queryset, many=True).data)


class NotificationDetailView(NotificationAccessMixin, GenericAPIView):
    @extend_schema(tags=["NOTIFICATIONS"], summary="Retrieve one of my notifications", responses=NotificationSerializer)
    def get(self, request, pk):
        notification = get_object_or_404(self.get_queryset(), pk=pk)
        data = self.get_serializer(notification).data
        record_audit(
            action=AuditLog.Action.VIEW, module="notifications", request=request,
            instance=notification, details="Notification viewed.",
        )
        return Response(data)


class NotificationReadView(NotificationAccessMixin, GenericAPIView):
    @extend_schema(tags=["NOTIFICATIONS"], summary="Mark a notification as read", request=None, responses=NotificationSerializer)
    def post(self, request, pk):
        notification, _ = mark_notification_read(get_object_or_404(self.get_queryset(), pk=pk), request)
        return Response(self.get_serializer(notification).data)


class NotificationReadAllView(NotificationAccessMixin, GenericAPIView):
    @extend_schema(
        tags=["NOTIFICATIONS"], summary="Mark my matching notifications as read", request=None,
        responses={200: {"type": "object", "properties": {"updated": {"type": "integer"}}}},
    )
    @transaction.atomic
    def post(self, request):
        updated = 0
        for notification in self.get_queryset().filter(is_read=False).select_for_update(of=("self",)):
            _, changed = mark_notification_read(notification, request)
            updated += changed
        return Response({"updated": updated})


class NotificationOpenView(NotificationReadView):
    @extend_schema(
        tags=["NOTIFICATIONS"], summary="Record opening a notification's request",
        description="Marks the alert read, audits the click and returns request_url. The request endpoint enforces its own access rules.",
        request=None, responses=NotificationSerializer,
    )
    @transaction.atomic
    def post(self, request, pk):
        notification, _ = mark_notification_read(get_object_or_404(self.get_queryset(), pk=pk), request)
        record_audit(
            action=AuditLog.Action.VIEW, module="notifications", request=request,
            instance=notification, details="Notification request link opened.",
        )
        return Response(self.get_serializer(notification).data)


@extend_schema_view(get=extend_schema(tags=["FINANCE"], operation_id="finance_notifications_list"))
class FinanceNotificationListView(NotificationListView):
    permission_classes = [CanAccessFinance]
    finance_only = True


@extend_schema_view(get=extend_schema(tags=["FINANCE"], operation_id="finance_notifications_retrieve"))
class FinanceNotificationDetailView(NotificationDetailView):
    permission_classes = [CanAccessFinance]
    finance_only = True


@extend_schema_view(post=extend_schema(tags=["FINANCE"], operation_id="finance_notifications_read"))
class FinanceNotificationReadView(NotificationReadView):
    permission_classes = [CanAccessFinance]
    finance_only = True


@extend_schema_view(post=extend_schema(tags=["FINANCE"], operation_id="finance_notifications_read_all"))
class FinanceNotificationReadAllView(NotificationReadAllView):
    permission_classes = [CanAccessFinance]
    finance_only = True


@extend_schema_view(post=extend_schema(tags=["FINANCE"], operation_id="finance_notifications_open"))
class FinanceNotificationOpenView(NotificationOpenView):
    permission_classes = [CanAccessFinance]
    finance_only = True
