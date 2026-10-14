from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView
from django.utils import timezone

from audit.models import AuditLog
from audit.services import record_audit
from departments.models import Campus, Department
from .permissions import IsSystemAdmin
from .serializers import DashboardSerializer
from .services import build_dashboard

User = get_user_model()


def _workspace_users(campus_name):
    """Return users explicitly linked to this campus by ownership or department head."""
    return User.objects.filter(
        Q(owned_campuses__name=campus_name)
        | Q(headed_department__campus=campus_name)
        | Q(owned_cost_centers__campus=campus_name)
    ).distinct()


def _workspace_activity(user_ids, days):
    """Build the dashboard activity series from actions by campus-linked users."""
    today = timezone.localdate()
    start = today - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)
    current = AuditLog.objects.filter(
        actor_id__in=user_ids,
        created_at__date__gte=start,
        created_at__date__lte=today,
    )
    previous_total = AuditLog.objects.filter(
        actor_id__in=user_ids,
        created_at__date__gte=previous_start,
        created_at__date__lt=start,
    ).count()
    per_day = {
        row["day"]: row["total"]
        for row in current.annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Count("id"))
        .order_by("day")
    }
    points = [
        {"date": start + timedelta(days=offset), "count": per_day.get(start + timedelta(days=offset), 0)}
        for offset in range(days)
    ]
    total = sum(point["count"] for point in points)
    change_percent = round((total - previous_total) / previous_total * 100) if previous_total else None
    return {
        "total": total,
        "change_percent": change_percent,
        "series": points,
    }


class AdminDashboardSummaryView(APIView):
    permission_classes = [IsSystemAdmin]

    @extend_schema(
        tags=["ADMIN DASHBOARD"],
        summary="Admin dashboard summary",
        parameters=[DashboardFilterSerializer],
        responses=DashboardSerializer,
    )
    def get(self, request):
        return Response(build_dashboard())