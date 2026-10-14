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
        "available": True,
        "total_expenses": approved.aggregate(t=Sum(REQUEST_AMOUNT))["t"] or 0,
        "approved_requests": approved.count(),
        "pending_requests": qs.filter(**{f"{REQUEST_STATUS}__in": PENDING_STATUSES}).count(),
        "rejected_requests": qs.filter(**{f"{REQUEST_STATUS}__in": REJECTED_STATUSES}).count(),
    }


def expense_analytics(filters):
    # Expense per month for one year (the line chart).
    year = filters.get("year") or timezone.localdate().year
    qs = _filtered_requests(filters, use_dates=False)
    if qs is None:
        return {"available": False, "year": year, "series": []}
    rows = (
        qs.filter(**{f"{REQUEST_DATE}__year": year, f"{REQUEST_STATUS}__in": APPROVED_STATUSES})
        .annotate(month=TruncMonth(REQUEST_DATE))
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
    year = filters.get("year") or timezone.localdate().year
    items = _filtered_items(filters)
    if items is None:
        return {"available": False, "items_category": 0, "series": []}
    request_date = f"{ITEM_REQUEST}__{REQUEST_DATE}"
    rows = (
        items.filter(**{f"{request_date}__year": year})
        .annotate(month=TruncMonth(request_date))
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
            "id" if False else f"{REQUEST_REQUESTER}_id",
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


def build_dashboard(filters=None):
    filters = filters or {}
    return {
        "stats": stats_summary(),
        "system_activity": system_activity(),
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