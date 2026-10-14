from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count, F, Q
from django.db.models.functions import Coalesce, TruncDate
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

ACTIVITY_DAYS = 30
USER_ACTIVITY_LIMIT = 3
RECENT_ADMIN_LIMIT = 10

# Change these labels if your apps use different names.
ROLE_MODEL = "auth.Group"
AUDIT_MODEL = "audit.AuditLog"
APPROVAL_MATRIX_MODEL = "approvals.ApprovalRule"
DELEGATION_MODEL = "approvals.Delegation"
NOTIFICATION_RULE_MODEL = "notifications.NotificationRule"


def _get_model(label):
    # Return a model by 'app_label.ModelName', or None if that app isn't built yet.
    try:
        return apps.get_model(label)
    except (LookupError, ValueError):
        return None


def _url(url_name):
    # Return the endpoint URL, or None if it isn't registered yet.
    try:
        return reverse(url_name)
    except NoReverseMatch:
        return None


def _count(model_label, **filters):
    # Count rows in a model, or return None if the model doesn't exist yet.
    model = _get_model(model_label)
    if model is None:
        return None
    return model.objects.filter(**filters).count()


def _user_status(user):
    if user.is_active:
        return "active"
    if user.last_login is None:
        return "pending"
    return "inactive"


def _initials(name):
    parts = name.split()
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def stats_summary():
    User = get_user_model()

    active_q = Q(is_active=True)
    pending_q = Q(is_active=False, last_login__isnull=True)
    inactive_q = Q(is_active=False, last_login__isnull=False)

    counts = User.objects.aggregate(
        total=Count("id"),
        active=Count("id", filter=active_q),
        pending=Count("id", filter=pending_q),
        inactive=Count("id", filter=inactive_q),
    )

    return {
        "total_users": counts["total"],
        "active_users": counts["active"],
        "pending_activation": counts["pending"],
        "inactive_users": counts["inactive"],
        "configured_roles": _count(ROLE_MODEL),
        "users_url": _url("user-list"),
        "roles_url": _url("role-list"),
    }


def system_activity(days=ACTIVITY_DAYS):
    model = _get_model(AUDIT_MODEL)
    if model is None:
        return {
            "available": False,
            "days": days,
            "total": 0,
            "previous_total": 0,
            "change_percent": None,
            "series": [],
            "list_url": _url("auditlog-list"),
        }

    today = timezone.localdate()
    start = today - timedelta(days=days - 1)
    previous_start = start - timedelta(days=days)

    current = model.objects.filter(created_at__date__gte=start, created_at__date__lte=today)
    previous_total = model.objects.filter(
        created_at__date__gte=previous_start, created_at__date__lt=start
    ).count()

    rows = (
        current.annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Count("id"))
        .order_by("day")
    )
    per_day = {row["day"]: row["total"] for row in rows}

    series = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        series.append({"date": day, "count": per_day.get(day, 0)})

    total = sum(point["count"] for point in series)
    if previous_total:
        change_percent = round((total - previous_total) / previous_total * 100)
    else:
        change_percent = None

    return {
        "available": True,
        "days": days,
        "total": total,
        "previous_total": previous_total,
        "change_percent": change_percent,
        "series": series,
        "list_url": _url("auditlog-list"),
    }


def user_activity():
    User = get_user_model()
    users = (
        User.objects.annotate(last_seen=Coalesce("last_login", "date_joined"))
        .prefetch_related("groups")
        .order_by("-last_seen")[:USER_ACTIVITY_LIMIT]
    )

    items = []
    for user in users:
        name = user.get_full_name() or user.get_username()
        groups = list(user.groups.all())
        items.append(
            {
                "id": user.id,
                "name": name,
                "initials": _initials(name),
                "email": user.email,
                "role": groups[0].name if groups else None,
                "status": _user_status(user),
                "last_seen": user.last_seen,
            }
        )

    return {"available": True, "items": items, "list_url": _url("user-list")}


def system_configuration():
    matrix_rules = _count(APPROVAL_MATRIX_MODEL, is_active=True)
    campus_model = _get_model("departments.Campus")
    department_model = _get_model("departments.Department")
    campus_count = None
    if campus_model is not None:
        campus_count = campus_model.objects.filter(is_active=True).count()
    elif department_model is not None:
        campus_count = (
            department_model.objects.exclude(campus="")
            .values("campus")
            .distinct()
            .count()
        )
    return {
        "approval_matrix_enabled": None if matrix_rules is None else matrix_rules > 0,
        "active_delegations": _count(DELEGATION_MODEL, is_active=True),
        "active_notification_rules": _count(NOTIFICATION_RULE_MODEL, is_active=True),
        "campuses": campus_count,
        "system_version": getattr(settings, "SYSTEM_VERSION", None),
    }


def recent_admin_activity():
    model = _get_model(AUDIT_MODEL)
    if model is None:
        return {"available": False, "items": [], "list_url": _url("auditlog-list")}

    items = list(
        model.objects.order_by("-created_at")
        .values(
            "id",
            "created_at",
            "action",
            "module",
            "details",
            "status",
            performed_by=F("actor__username"),
        )[:RECENT_ADMIN_LIMIT]
    )
    return {"available": True, "items": items, "list_url": _url("auditlog-list")}


def build_dashboard(days=ACTIVITY_DAYS):
    return {
        "stats": stats_summary(),
        "system_activity": system_activity(days=days),
        "user_activity": user_activity(),
        "system_configuration": system_configuration(),
        "recent_admin_activity": recent_admin_activity(),
        "assign_role_url": _url("role-assign"),
    }
