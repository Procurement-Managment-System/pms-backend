from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import (
    Avg,
    Count,
    DurationField,
    ExpressionWrapper,
    F,
    Q,
    Sum,
)
from django.db.models.functions import Coalesce, TruncDate, TruncMonth
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

ACTIVITY_DAYS = 30
USER_ACTIVITY_LIMIT = 3
RECENT_ADMIN_LIMIT = 10

# Change these labels if your apps use different names.
ROLE_MODEL = "accounts.Role"
AUDIT_MODEL = "audit.AuditLog"
APPROVAL_MATRIX_MODEL = "approvals.ApprovalRule"
DELEGATION_MODEL = "approvals.Delegation"
NOTIFICATION_RULE_MODEL = "notifications.NotificationRule"
CAMPUS_MODEL = "organisations.Campus"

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
# Admin sections (original)
# ---------------------------------------------------------------------------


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
        current.annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Count("id"))
        .order_by("day")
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
    return {
        "approval_matrix_enabled": None if matrix_rules is None else matrix_rules > 0,
        "active_delegations": _count(DELEGATION_MODEL, is_active=True),
        "active_notification_rules": _count(NOTIFICATION_RULE_MODEL, is_active=True),
        "campuses": _count(CAMPUS_MODEL),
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
from django.contrib.auth.models import Group
from rest_framework import status
from rest_framework.test import APITestCase

from departments.models import Department
from departments.models import Campus, CostCenter
from audit.models import AuditLog
from notifications.models import Notification

User = get_user_model()
URL = "/api/admin/dashboard/summary/"
FRONTEND_URL = "/api/admin/dashboard/"
SECTIONS = (
    "stats",
    "system_activity",
    "user_activity",
    "system_configuration",
    "recent_admin_activity",
    "assign_role_url",
)


class AdminDashboardTests(APITestCase):
    def test_dashboard_requires_admin(self):
        user = User.objects.create_user(username="dashboard-user", password="pass12345")
        self.client.force_authenticate(user)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_is_rejected(self):
        self.assertIn(self.client.get(URL).status_code, (401, 403))

    def test_non_admin_is_forbidden(self):
        user = User.objects.create_user(username="staff", password="pass12345")
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(URL).status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_receives_dashboard_sections_and_user_totals(self):
        User.objects.create_user(username="active-account", password="pass12345")
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for section in SECTIONS:
            self.assertIn(section, response.data)
        self.assertEqual(response.data["stats"]["total_users"], 2)
        self.assertEqual(response.data["stats"]["active_users"], 2)
        self.assertEqual(len(response.data["user_activity"]["items"]), 2)

    def test_unbuilt_sections_are_flagged_not_broken(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)
        with patch("dashboard.services._get_model", return_value=None):
            response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        self.assertFalse(data["system_activity"]["available"])
        self.assertEqual(data["system_activity"]["total"], 0)
        self.assertEqual(data["system_activity"]["series"], [])
        self.assertFalse(data["recent_admin_activity"]["available"])
        self.assertEqual(data["recent_admin_activity"]["items"], [])
        self.assertIsNone(data["stats"]["configured_roles"])
        self.assertIsNone(data["system_configuration"]["approval_matrix_enabled"])
        self.assertIsNone(data["system_configuration"]["campuses"])

    def test_frontend_dashboard_contract_and_days_parameter(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)

        response = self.client.get(FRONTEND_URL, {"days": 7})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            set(response.data),
            {
                "stats", "users", "roles", "activity", "configuration",
                "notifications", "workspaces", "currentWorkspaceId", "profile",
            },
        )
        self.assertEqual(len(response.data["activity"]["points"]), 7)
        self.assertEqual(response.data["stats"]["totalUsers"], 1)
        self.assertEqual(response.data["profile"]["name"], "dashboard-admin")

    def test_frontend_dashboard_rejects_invalid_days(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        self.client.force_authenticate(admin)

        response = self.client.get(FRONTEND_URL, {"days": "many"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_frontend_dashboard_returns_roles_notifications_and_campuses(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        role = Group.objects.create(name="Procurement Officer")
        Department.objects.create(name="Finance", code="FIN", campus="Main Campus")
        Notification.objects.create(
            recipient=admin, title="Welcome", message="Your account is ready."
        )
        self.client.force_authenticate(admin)

        response = self.client.get(FRONTEND_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["roles"], [{"id": str(role.id), "name": role.name}])
        self.assertEqual(response.data["workspaces"], [{"id": "Main Campus", "name": "Main Campus"}])
        self.assertIn("Welcome: Your account is ready.", [row["message"] for row in response.data["notifications"]])

    def test_frontend_dashboard_scopes_users_and_activity_to_selected_campus(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        main_owner = User.objects.create_user(username="main-owner", password="pass12345")
        department_head = User.objects.create_user(username="main-head", password="pass12345")
        cost_center_owner = User.objects.create_user(username="main-cost-owner", password="pass12345")
        other_owner = User.objects.create_user(username="other-owner", password="pass12345")
        Campus.objects.create(name="Main Campus", code="GH-CEN-0001", owner=main_owner)
        Campus.objects.create(name="Other Campus", code="GH-CEN-0002", owner=other_owner)
        department = Department.objects.create(
            name="Finance", code="FIN", campus="Main Campus", head=department_head
        )
        CostCenter.objects.create(
            name="Finance Operations", code="CC-001", department=department,
            campus="Main Campus", owner=cost_center_owner,
        )
        AuditLog.objects.create(actor=main_owner, action=AuditLog.Action.LOGIN, module="users")
        AuditLog.objects.create(actor=other_owner, action=AuditLog.Action.LOGIN, module="users")
        self.client.force_authenticate(admin)

        main_response = self.client.get(FRONTEND_URL, {"days": 7, "workspaceId": "Main Campus"})
        other_response = self.client.get(FRONTEND_URL, {"days": 7, "workspaceId": "Other Campus"})

        self.assertEqual(main_response.status_code, status.HTTP_200_OK, main_response.data)
        self.assertEqual(main_response.data["stats"]["totalUsers"], 3)
        self.assertEqual(main_response.data["stats"]["activeUsers"], 3)
        self.assertEqual(main_response.data["activity"]["total"], 1, main_response.data["activity"])
        self.assertEqual(
            {item["name"] for item in main_response.data["users"]},
            {"main-owner", "main-head", "main-cost-owner"},
        )
        self.assertEqual(other_response.data["stats"]["totalUsers"], 1)
        self.assertEqual(other_response.data["activity"]["total"], 1)

    def test_admin_can_assign_existing_group_as_user_role(self):
        admin = User.objects.create_user(
            username="dashboard-admin", password="pass12345", is_staff=True
        )
        target = User.objects.create_user(username="target", password="pass12345")
        role = Group.objects.create(name="Finance Officer")
        self.client.force_authenticate(admin)

        response = self.client.patch(
            f"/admin/users/{target.id}/role",
            {"roleId": str(role.id), "workspaceId": "Main Campus"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, {"success": True})
        self.assertEqual(list(target.groups.all()), [role])

    def test_non_admin_cannot_assign_role(self):
        admin = User.objects.create_user(username="ordinary-user", password="pass12345")
        target = User.objects.create_user(username="target", password="pass12345")
        role = Group.objects.create(name="Finance Officer")
        self.client.force_authenticate(admin)

        response = self.client.patch(
            f"/admin/users/{target.id}/role",
            {"roleId": str(role.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
