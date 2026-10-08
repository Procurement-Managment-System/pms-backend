from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models import Count
from django.urls import NoReverseMatch, reverse

RECENT_ACTIVITY_LIMIT = 10


def _get_model(label):
    #Return a model by 'app_label.ModelName', or None if that app isn't built yet.
    
    try:
        return apps.get_model(label)
    except (LookupError, ValueError):
        return None


def _url(url_name):
    # Return the list endpoint URL, or None if it isn't registered yet.
    
    try:
        return reverse(url_name)
    except NoReverseMatch:
        return None


def _counts_by(model, field):
    rows = model.objects.values(field).annotate(total=Count("id"))
    return {row[field]: row["total"] for row in rows}


def users_summary():
    User = get_user_model()
    total = User.objects.count()
    active = User.objects.filter(is_active=True).count()
    return {
        "available": True,
        "total": total,
        "active": active,
        "inactive": total - active,
        "list_url": _url("user-list"),
    }


def _status_summary(model_label, url_name):
    model = _get_model(model_label)
    if model is None:
        return {"available": False, "total": 0, "by_status": {}, "list_url": _url(url_name)}
    by_status = _counts_by(model, "status")
    return {
        "available": True,
        "total": sum(by_status.values()),
        "by_status": by_status,
        "list_url": _url(url_name),
    }


def requests_summary():
    return _status_summary("requisitions.Requisition", "requisition-list")


def suppliers_summary():
    return _status_summary("suppliers.Supplier", "supplier-list")


def alerts_summary():
    model = _get_model("notifications.Notification")
    if model is None:
        return {"available": False, "total": 0, "unread": 0, "list_url": _url("notification-list")}
    return {
        "available": True,
        "total": model.objects.count(),
        "unread": model.objects.filter(is_read=False).count(),
        "list_url": _url("notification-list"),
    }


def recent_activity():
    model = _get_model("audit.AuditLog")
    if model is None:
        return {"available": False, "items": [], "list_url": _url("auditlog-list")}
    items = list(
        model.objects.order_by("-created_at").values("id", "action", "created_at")[
            :RECENT_ACTIVITY_LIMIT
        ]
    )
    return {"available": True, "items": items, "list_url": _url("auditlog-list")}


def build_dashboard():
    return {
        "users": users_summary(),
        "requests": requests_summary(),
        "suppliers": suppliers_summary(),
        "alerts": alerts_summary(),
        "recent_activity": recent_activity(),
    }