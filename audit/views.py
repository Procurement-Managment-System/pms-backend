from django.db.models import Q
from rest_framework.viewsets import ReadOnlyModelViewSet

from core.permissions import IsSystemAdmin

from .models import AuditLog
from .serializers import AuditLogSerializer


class AuditLogViewSet(ReadOnlyModelViewSet):
    """Read-only audit trail browsing (AD-009 extends this view)."""

    permission_classes = [IsSystemAdmin]
    serializer_class = AuditLogSerializer
    queryset = AuditLog.objects.select_related("actor")

    def get_queryset(self):
        queryset = super().get_queryset()
        params = self.request.query_params

        module = params.get("module")
        if module:
            queryset = queryset.filter(module=module)

        action = params.get("action")
        if action:
            queryset = queryset.filter(action=action)

        object_type = params.get("object_type")
        if object_type:
            queryset = queryset.filter(object_type=object_type)

        object_id = params.get("object_id")
        if object_id:
            queryset = queryset.filter(object_id=object_id)

        actor = params.get("actor")
        if actor:
            queryset = queryset.filter(actor_id=actor)

        search = params.get("search")
        if search:
            queryset = queryset.filter(
                Q(object_repr__icontains=search) | Q(details__icontains=search)
            )

        date_from = params.get("date_from")
        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        date_to = params.get("date_to")
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset
