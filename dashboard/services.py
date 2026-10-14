from django.db.models import Avg, DurationField, ExpressionWrapper, Sum
from django.db.models.functions import TruncMonth

# ---- Procurement dashboard config: CHANGE THESE to match your models ----
REQUEST_MODEL = "requests.Request"
REQUEST_ITEM_MODEL = "requests.RequestItem"

REQUEST_AMOUNT = "total_amount"        # Request: money field
REQUEST_DATE = "created_at"            # Request: date used for the charts
REQUEST_REQUESTER = "requester"        # Request: FK to user
REQUEST_DEPARTMENT = "department"      # Request: FK to department
REQUEST_PROJECT = "project"            # Request: FK to project
REQUEST_STATUS = "status"              # Request: status field
ITEM_REQUEST = "request"               # RequestItem: FK to Request
ITEM_NAME = "name"                     # RequestItem: item name
ITEM_CATEGORY = "category__name"       # RequestItem: category name
ITEM_QUANTITY = "quantity"
ITEM_AMOUNT = "line_total"             # RequestItem: cost of the line

APPROVED_STATUSES = ["approved"]
PENDING_STATUSES = ["pending", "submitted"]
REJECTED_STATUSES = ["rejected"]

# (label, start field, end field) on Request, for the "Average Time" card.
# Stages whose fields don't exist yet come back as None instead of crashing.
TIME_STAGES = [
    ("Approval", "submitted_at", "approved_at"),
    ("Procurement", "approved_at", "po_issued_at"),
    ("Accounting", "po_issued_at", "paid_at"),
    ("Delivery", "po_issued_at", "delivered_at"),
]
MONTH_LABELS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
TOP_REQUESTERS_LIMIT = 5
TOP_ITEMS_LIMIT = 4


def _filtered_requests(filters, use_dates=True):
    # Base Request queryset with the dashboard's filter bar applied.
    model = _get_model(REQUEST_MODEL)
    if model is None:
        return None
    qs = model.objects.all()
    if use_dates:
        if filters.get("date_from"):
            qs = qs.filter(**{f"{REQUEST_DATE}__date__gte": filters["date_from"]})
        if filters.get("date_to"):
            qs = qs.filter(**{f"{REQUEST_DATE}__date__lte": filters["date_to"]})
    if filters.get("project"):
        qs = qs.filter(**{f"{REQUEST_PROJECT}_id": filters["project"]})
    if filters.get("department"):
        qs = qs.filter(**{f"{REQUEST_DEPARTMENT}_id": filters["department"]})
    if filters.get("status"):
        qs = qs.filter(**{REQUEST_STATUS: filters["status"]})
    return qs


def _filtered_items(filters):
    # RequestItem rows that belong to the filtered requests.
    item_model = _get_model(REQUEST_ITEM_MODEL)
    requests_qs = _filtered_requests(filters)
    if item_model is None or requests_qs is None:
        return None
    return item_model.objects.filter(**{f"{ITEM_REQUEST}__in": requests_qs})


def request_stats(filters):
    qs = _filtered_requests(filters)
    if qs is None:
        return {"available": False}
    approved = qs.filter(**{f"{REQUEST_STATUS}__in": APPROVED_STATUSES})
    return {
        "total_users": counts["total"],
        "active_users": counts["active"],
        "pending_activation": counts["pending"],
        "inactive_users": counts["inactive"],
        "configured_roles": _count(ROLE_MODEL),
        "users_url": _url("user-list"),
        "roles_url": _url("role-list"),
    }


def system_activity():
    model = _get_model(AUDIT_MODEL)
    if model is None:
        return {
            "available": False,
            "days": ACTIVITY_DAYS,
            "total": 0,
            "previous_total": 0,
            "change_percent": None,
            "series": [],
            "list_url": _url("auditlog-list"),
        }

    today = timezone.localdate()
    start = today - timedelta(days=ACTIVITY_DAYS - 1)
    previous_start = start - timedelta(days=ACTIVITY_DAYS)

    current = model.objects.filter(created_at__date__gte=start, created_at__date__lte=today)
    previous_total = model.objects.filter(
        created_at__date__gte=previous_start, created_at__date__lt=start
    ).count()

    rows = (
        qs.filter(**{f"{REQUEST_STATUS}__in": APPROVED_STATUSES})
        .values(name=F(f"{REQUEST_DEPARTMENT}__name"))
        .annotate(amount=Sum(REQUEST_AMOUNT))
        .order_by("-amount")
    )
    per_day = {row["day"]: row["total"] for row in rows}

    series = []
    for offset in range(ACTIVITY_DAYS):
        day = start + timedelta(days=offset)
        series.append({"date": day, "count": per_day.get(day, 0)})

    total = sum(point["count"] for point in series)
    if previous_total:
        change_percent = round((total - previous_total) / previous_total * 100)
    else:
        change_percent = None

    return {
        "available": True,
        "days": ACTIVITY_DAYS,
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
    for row in rows:
        name = f"{row['first_name']} {row['last_name']}".strip() or row["username"]
        items.append(
            {
                "user_id": row[f"{REQUEST_REQUESTER}_id"],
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
    return {
        "approval_matrix_enabled": None if matrix_rules is None else matrix_rules > 0,
        "active_delegations": _count(DELEGATION_MODEL, is_active=True),
        "active_notification_rules": _count(NOTIFICATION_RULE_MODEL, is_active=True),
        "campuses": _count(CAMPUS_MODEL),
        "system_version": getattr(settings, "SYSTEM_VERSION", None),
    }


def average_time(filters):
    # Average days spent in each stage of a request.
    model = _get_model(REQUEST_MODEL)
    qs = _filtered_requests(filters)
    if model is None:
        return {"available": False, "items": []}
    items = []
    for label, start, end in TIME_STAGES:
        try:
            model._meta.get_field(start)
            model._meta.get_field(end)
        except Exception:
            items.append({"stage": label, "average_days": None})
            continue
        duration = ExpressionWrapper(F(end) - F(start), output_field=DurationField())
        avg = (
            qs.filter(**{f"{start}__isnull": False, f"{end}__isnull": False})
            .aggregate(a=Avg(duration))["a"]
        )
        items.append(
            {
                "stage": label,
                "average_days": None if avg is None else round(avg.total_seconds() / 86400, 1),
            }
        )
    return {"available": True, "items": items}


def build_dashboard():
    return {
        "stats": stats_summary(),
        "system_activity": system_activity(days=days),
        "user_activity": user_activity(),
        "system_configuration": system_configuration(),
        "recent_admin_activity": recent_admin_activity(),
        "assign_role_url": _url("role-assign"),
        # sections from the design
        "request_stats": request_stats(filters),
        "expense_analytics": expense_analytics(filters),
        "expense_by_department": expense_by_department(filters),
        "monthly_order_overview": monthly_order_overview(filters),
        "top_requesters": top_requesters(filters),
        "most_requested_items": most_requested_items(filters),
        "expense_by_category": expense_by_category(filters),
        "average_time": average_time(filters),
    }
