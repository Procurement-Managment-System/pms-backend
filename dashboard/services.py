from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import (
    Avg,
    CharField,
    Subquery,
    Count,
    DurationField,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Sum,
)
from django.db.models.functions import Cast, Coalesce, TruncDate, TruncMonth
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from audit.models import AuditLog
from audit.services import record_audit
from departments.models import Department
from configuration.models import WorkflowRouteStage
from configuration.services import ORGANISATION_TIME_ZONE, filter_organisation_dates, organisation_today
from requisitions.models import Requisition
from requisitions.services import get_first_level

ACTIVITY_DAYS = 30
USER_ACTIVITY_LIMIT = 5
RECENT_ADMIN_LIMIT = 10

# Change these labels if your apps use different names.
ROLE_MODEL = "auth.Group"
AUDIT_MODEL = "audit.AuditLog"
APPROVAL_MATRIX_MODEL = "approvals.ApprovalRule"
DELEGATION_MODEL = "approvals.Delegation"
NOTIFICATION_RULE_MODEL = "notifications.NotificationRule"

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


# ---------------------------------------------------------------------------
# Admin sections
# ---------------------------------------------------------------------------


def stats_summary():
    User = get_user_model()

    active_q = Q(is_active=True)
    pending_q = Q(is_active=False, last_login__isnull=True)
    inactive_q = Q(is_active=False, last_login__isnull=False)

    from shared_auth.auth_admin import listed_users

    counts = listed_users(User.objects.all()).aggregate(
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


def system_activity(days=ACTIVITY_DAYS, start=None, end=None, actor_ids=None, module=None, status=None):
    activity_zone = ZoneInfo('Africa/Kampala')
    end = end or timezone.localdate(timezone=activity_zone)
    start = start or end - timedelta(days=days - 1)
    days = (end - start).days + 1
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

    previous_start = start - timedelta(days=days)
    logs = model.objects.all()
    if actor_ids is not None:
        logs = logs.filter(actor_id__in=actor_ids)
    if module:
        logs = logs.filter(module=module)
    if status:
        logs = logs.filter(status=status)
    lower = datetime.combine(start, time.min, tzinfo=activity_zone)
    upper = datetime.combine(end + timedelta(days=1), time.min, tzinfo=activity_zone)
    current = logs.filter(created_at__gte=lower, created_at__lt=upper)
    previous_total = logs.filter(
        created_at__gte=datetime.combine(previous_start, time.min, tzinfo=activity_zone),
        created_at__lt=lower,
    ).count()

    rows = (
        current.annotate(day=TruncDate("created_at", tzinfo=activity_zone))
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
    from shared_auth.auth_admin import listed_users

    users = (
        listed_users(User.objects.all()).annotate(last_seen=Coalesce("last_login", "date_joined"))
        .prefetch_related("groups")
        .order_by("-last_seen", "pk")[:USER_ACTIVITY_LIMIT]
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

    from shared_auth.grants import SYSTEM_ADMIN_PERMISSION, users_with_permission

    logs = model.objects.filter(
        actor__in=users_with_permission(SYSTEM_ADMIN_PERMISSION, account_flags=True),
    ).exclude(action__in=["view", "login", "logout"]).select_related("actor").order_by(
        "-created_at", "-pk",
    )[:RECENT_ADMIN_LIMIT]
    items = [
        {
            "id": log.pk,
            "created_at": log.created_at,
            "action": log.action,
            "module": log.module,
            "details": log.details,
            "status": log.status,
            "performed_by": (log.actor.get_full_name().strip() or log.actor.email
                             or log.actor.get_username()),
        }
        for log in logs
    ]
    return {"available": True, "items": items, "list_url": _url("auditlog-list")}


# ---------------------------------------------------------------------------
# Procurement sections (the dashboard design)
# ---------------------------------------------------------------------------


def _filtered_requests(filters, use_dates=True):
    # Base Request queryset with the dashboard's filter bar applied.
    model = _get_model(REQUEST_MODEL)
    if model is None:
        return None
    qs = model.objects.all()
    if use_dates:
        qs = filter_organisation_dates(qs, REQUEST_DATE, filters)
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
        "available": True,
        "total_expenses": approved.aggregate(t=Sum(REQUEST_AMOUNT))["t"] or 0,
        "approved_requests": approved.count(),
        "pending_requests": qs.filter(**{f"{REQUEST_STATUS}__in": PENDING_STATUSES}).count(),
        "rejected_requests": qs.filter(**{f"{REQUEST_STATUS}__in": REJECTED_STATUSES}).count(),
    }


def expense_analytics(filters):
    # Expense per month for one year (the line chart).
    year = filters.get("year") or organisation_today().year
    qs = _filtered_requests(filters, use_dates=False)
    if qs is None:
        return {"available": False, "year": year, "series": []}
    qs = filter_organisation_dates(qs, REQUEST_DATE, {"date_from": date(year, 1, 1), "date_to": date(year, 12, 31)})
    rows = (
        qs.filter(**{f"{REQUEST_STATUS}__in": APPROVED_STATUSES})
        .annotate(month=TruncMonth(REQUEST_DATE, tzinfo=ORGANISATION_TIME_ZONE))
        .values("month")
        .annotate(total=Sum(REQUEST_AMOUNT))
    )
    per_month = {row["month"].month: row["total"] for row in rows}
    series = [
        {"month": MONTH_LABELS[m - 1], "amount": per_month.get(m, 0)} for m in range(1, 13)
    ]
    return {"available": True, "year": year, "series": series}


def expense_by_department(filters):
    qs = _filtered_requests(filters)
    if qs is None:
        return {"available": False, "items": []}
    rows = (
        qs.filter(**{f"{REQUEST_STATUS}__in": APPROVED_STATUSES})
        .values(name=F(f"{REQUEST_DEPARTMENT}__name"))
        .annotate(amount=Sum(REQUEST_AMOUNT))
        .order_by("-amount")
    )
    return {"available": True, "items": list(rows)}


def monthly_order_overview(filters):
    # Items ordered per month (the bar chart) and number of categories.
    year = filters.get("year") or organisation_today().year
    items = _filtered_items(filters)
    if items is None:
        return {"available": False, "items_category": 0, "series": []}
    request_date = f"{ITEM_REQUEST}__{REQUEST_DATE}"
    items_in_year = filter_organisation_dates(items, request_date, {"date_from": date(year, 1, 1), "date_to": date(year, 12, 31)})
    rows = (
        items_in_year.annotate(month=TruncMonth(request_date, tzinfo=ORGANISATION_TIME_ZONE))
        .values("month")
        .annotate(total=Sum(ITEM_QUANTITY))
    )
    per_month = {row["month"].month: row["total"] for row in rows}
    categories = items.values(ITEM_CATEGORY).distinct().count()
    series = [
        {"month": MONTH_LABELS[m - 1], "items": per_month.get(m, 0)} for m in range(1, 13)
    ]
    return {"available": True, "items_category": categories, "series": series}


def top_requesters(filters):
    qs = _filtered_requests(filters)
    if qs is None:
        return {"available": False, "items": []}
    rows = (
        qs.values(
            f"{REQUEST_REQUESTER}_id",
            first_name=F(f"{REQUEST_REQUESTER}__first_name"),
            last_name=F(f"{REQUEST_REQUESTER}__last_name"),
            username=F(f"{REQUEST_REQUESTER}__username"),
        )
        .annotate(requests=Count("id"), amount=Sum(REQUEST_AMOUNT))
        .order_by("-amount")[:TOP_REQUESTERS_LIMIT]
    )
    items = []
    for row in rows:
        name = f"{row['first_name']} {row['last_name']}".strip() or row["username"]
        items.append(
            {
                "user_id": row[f"{REQUEST_REQUESTER}_id"],
                "name": name,
                "initials": _initials(name),
                "requests": row["requests"],
                "amount": row["amount"] or 0,
            }
        )
    return {"available": True, "items": items}


def most_requested_items(filters):
    items = _filtered_items(filters)
    if items is None:
        return {"available": False, "items": []}
    rows = list(
        items.values(name=F(ITEM_NAME), category=F(ITEM_CATEGORY))
        .annotate(requests=Count(ITEM_REQUEST, distinct=True))
        .order_by("-requests")[:TOP_ITEMS_LIMIT]
    )
    top = rows[0]["requests"] if rows else 0
    for row in rows:
        row["percent"] = round(row["requests"] / top * 100) if top else 0
    return {"available": True, "items": rows}


def expense_by_category(filters):
    items = _filtered_items(filters)
    if items is None:
        return {"available": False, "items": []}
    rows = (
        items.values(name=F(ITEM_CATEGORY))
        .annotate(amount=Sum(ITEM_AMOUNT))
        .order_by("-amount")
    )
    return {"available": True, "items": list(rows)}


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
        avg = qs.filter(
            **{f"{start}__isnull": False, f"{end}__isnull": False}
        ).aggregate(a=Avg(duration))["a"]
        items.append(
            {
                "stage": label,
                "average_days": None if avg is None else round(avg.total_seconds() / 86400, 1),
            }
        )
    return {"available": True, "items": items}


def build_dashboard(days=ACTIVITY_DAYS, filters=None, procurement=True, activity_options=None):
    # procurement=False skips the procurement sections (the frontend-format
    # endpoint doesn't use them, so it doesn't pay for their queries).
    data = {
        "stats": stats_summary(),
        "system_activity": system_activity(days=days, **(activity_options or {})),
        "user_activity": user_activity(),
        "system_configuration": system_configuration(),
        "recent_admin_activity": recent_admin_activity(),
        "assign_role_url": _url("role-assign"),
    }
    if procurement:
        filters = filters or {}
        data.update(
            {
                "request_stats": request_stats(filters),
                "expense_analytics": expense_analytics(filters),
                "expense_by_department": expense_by_department(filters),
                "monthly_order_overview": monthly_order_overview(filters),
                "top_requesters": top_requesters(filters),
                "most_requested_items": most_requested_items(filters),
                "expense_by_category": expense_by_category(filters),
                "average_time": average_time(filters),
            }
        )
    return data


def department_budget_summary(department):
    """Return the budget state for one already-authorized department.

    No zero balances are inferred while Budget Holder entry is unavailable.
    Spending and remaining balances also require an agreed expenditure source.
    """
    return {
        "department_id": department.pk,
        "managed_by": "budget_holder",
        "status": "awaiting_budget_holder",
        "available": False,
        "allocated": None,
        "spent": None,
        "remaining": None,
        "reason": "Budget information will be supplied through the Budget Holder workflow.",
    }


def build_reviewer_dashboard(*, request, assignments, department_id, limit):
    from configuration.models import BudgetItem
    from configuration.reviewer_budget_scope import reviewer_budget_scope
    from requisitions.budget import default_financial_year, item_scope_budget
    from requisitions.services import assigned_reviewer_queue

    candidates = Requisition.objects.all()
    year = default_financial_year()
    plans = BudgetItem.objects.filter(
        reviewer_budget_scope(assignments), line__allocation__financial_year=year,
    )
    if department_id:
        candidates = candidates.filter(department_id=department_id)
        plans = plans.filter(line__allocation__cost_center__department_id=department_id)
    pending = assigned_reviewer_queue(candidates, request.user)
    requests = candidates.filter(Q(pk__in=pending.values("pk")) | Q(requester=request.user))
    counts = dict.fromkeys(Requisition.Status.values, 0)
    counts.update({row["status"]: row["count"] for row in requests.values("status").annotate(count=Count("pk"))})
    budget = item_scope_budget(None, year, list(plans.select_related(
        "section", "line__allocation__cost_center",
    )))
    record_audit(action=AuditLog.Action.VIEW, module="dashboard", request=request,
                 details="Viewed reviewer dashboard.")
    return {
        "department": {"id": 0, "name": "Reviewer scope", "code": "", "campus": ""},
        "total_requests": sum(counts.values()),
        "requests_by_status": counts,
        "requests": requests.order_by("-created_at", "-pk")[:limit],
        "pending_approvals_count": pending.count(),
        "pending_approvals": pending.order_by("-created_at", "-pk")[:limit],
        "budget": {
            "department_id": 0, "managed_by": "budget_holder",
            "status": "available" if budget["has_budget"] else "awaiting_budget_holder",
            "available": budget["has_budget"],
            "allocated": budget["allocated"], "spent": budget["spent"], "remaining": budget["available"],
            "reason": "",
        },
        "recent_activity": [],
    }


def build_department_dashboard(*, department, limit, request):
    """Build request, approval, budget and audit data for an authorized department."""
    route_stage_name = WorkflowRouteStage.objects.filter(
        route_id=OuterRef("workflow_route_id"),
        approval_level_id=OuterRef("current_level_id"),
    ).order_by("order", "pk").values("name")[:1]
    requests = Requisition.objects.filter(department=department).annotate(
        current_route_stage=Subquery(route_stage_name),
    ).select_related("requester", "current_level")
    first = get_first_level()
    pending = requests.none()
    if department.is_active and department.head_id and department.head.is_active:
        first_route_level = WorkflowRouteStage.objects.filter(
            route_id=OuterRef("workflow_route_id"),
        ).order_by("order", "pk").values("approval_level_id")[:1]
        legacy_stage = Q(workflow_route__isnull=True, current_level=first) if first else Q(pk__in=[])
        pending = requests.annotate(
            first_route_level=Subquery(first_route_level),
        ).filter(
            legacy_stage | Q(
                workflow_route__is_active=True,
                workflow_route__is_emergency_path=False,
                current_level=F("first_route_level"),
            ),
            status=Requisition.Status.SUBMITTED,
            current_level__is_active=True,
        ).exclude(requester_id=department.head_id)
    counts = dict.fromkeys(Requisition.Status.values, 0)
    counts.update({
        row["status"]: row["count"]
        for row in requests.values("status").annotate(count=Count("id"))
    })
    # Object scope prevents cross-department leaks from a shared admin actor.
    request_ids = (
        requests.order_by()
        .annotate(text_id=Cast("pk", CharField()))
        .values("text_id")
    )
    activity = AuditLog.objects.filter(
        Q(object_type=Department._meta.label, object_id=str(department.pk))
        | Q(object_type=Requisition._meta.label, object_id__in=Subquery(request_ids))
    ).order_by("-created_at", "-pk")
    record_audit(
        action=AuditLog.Action.VIEW, module="dashboard", request=request,
        instance=department, details="Viewed department dashboard.",
    )
    return {
        "department": department,
        "total_requests": sum(counts.values()),
        "requests_by_status": counts,
        "requests": requests.order_by("-created_at", "-pk")[:limit],
        "pending_approvals_count": pending.count(),
        "pending_approvals": pending.order_by("-created_at", "-pk")[:limit],
        "budget": department_budget_summary(department),
        "recent_activity": activity[:limit],
    }
