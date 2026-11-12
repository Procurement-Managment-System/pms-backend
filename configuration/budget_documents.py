"""Budget document preview, independent review and atomic allocation publication."""
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.document_tables import read_document_table
from core.permissions import IsActiveUser
from departments.models import CostCenter
from notifications.models import Notification
from audit.services import record_audit
from .models import BudgetSubmission, BudgetAllocation, BudgetLine, FinancialYear

FINANCE = r"^(finance|finance officer)$"
CFO = r"^(cfo|chief financial officer)$"


def has_role(user, pattern):
    return user.is_active and user.groups.filter(name__iregex=pattern).exists()


def reviewers(pattern):
    return get_user_model().objects.filter(is_active=True, groups__name__iregex=pattern).distinct()


def can_decide(user, item):
    return (
        item.submitted_by_id != user.pk
        and not any(d["user_id"] == user.pk for d in item.decisions)
        and ((item.status == "Pending Finance" and has_role(user, FINANCE))
             or (item.status == "Pending CFO" and has_role(user, CFO)))
    )


def visible(user):
    items = BudgetSubmission.objects.select_related("submitted_by", "financial_year")
    if has_role(user, FINANCE) or has_role(user, CFO) or user.is_staff or user.is_superuser:
        return items
    return items.filter(submitted_by=user)


def options(user):
    centers = CostCenter.objects.filter(owner=user, is_active=True, department__is_active=True)
    return {
        "cost_centers": list(centers.values("id", "code", "name", "department_id", "department__name")),
        "financial_years": list(FinancialYear.objects.filter(is_closed=False).values("id", "name")),
    }


def normalize_rows(user, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
        raise ValidationError({"rows": "Include between 1 and 2,000 budget lines."})
    centers = {c.code.casefold(): c for c in CostCenter.objects.filter(
        owner=user, is_active=True, department__is_active=True).select_related("department")}
    clean, seen = [], set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValidationError({"rows": f"Row {index}: use a budget line record."})
        center = centers.get(str(row.get("cost_center_code", "")).strip().casefold())
        name = str(row.get("name", "")).strip()
        if not center or not name or len(name) > 150:
            raise ValidationError({"rows": f"Row {index}: choose an active cost centre assigned to you and a budget line name (up to 150 characters)."})
        try:
            amount = Decimal(str(row.get("amount", "")).replace(",", "").strip())
            if not amount.is_finite() or amount <= 0 or amount >= Decimal("100000000000000") or amount != amount.quantize(Decimal("0.01")):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            raise ValidationError({"rows": f"Row {index}: use a positive amount with at most two decimal places."})
        code = str(row.get("code") or f"{center.code}-BL-{index:03d}").strip()
        gl = str(row.get("gl_code", "")).strip()
        key = (center.pk, code.casefold())
        if len(code) > 50 or len(gl) > 50 or key in seen:
            raise ValidationError({"rows": f"Row {index}: budget line codes must be unique per cost centre and at most 50 characters."})
        seen.add(key)
        clean.append({"cost_center": center.pk, "cost_center_code": center.code,
                      "department": center.department.name, "name": name, "code": code,
                      "gl_code": gl, "amount": str(amount)})
    return clean


def extract(user, upload):
    table = read_document_table(upload)
    aliases = {"cost centre code": "cost_center_code", "cost center code": "cost_center_code",
               "cost centre": "cost_center_code", "cost center": "cost_center_code",
               "budget line": "name", "budget line name": "name", "line name": "name",
               "amount (ugx)": "amount", "allocated": "amount", "budget line code": "code", "gl code": "gl_code"}
    headers = [aliases.get(str(cell or "").strip().lower(), str(cell or "").strip().lower()) for cell in table[0]]
    if not {"cost_center_code", "name", "amount"}.issubset(headers):
        raise ValidationError({"file": "Include Cost centre code, Budget line and Amount columns. Optional: Code and GL code. Amounts are in UGX."})
    return normalize_rows(user, [dict(zip(headers, row)) for row in table[1:]])


def data(item, user):
    return {"id": item.pk, "title": item.title, "financial_year": item.financial_year_id,
            "financial_year_name": item.financial_year.name, "rows": item.rows,
            "total": str(sum((Decimal(r["amount"]) for r in item.rows), Decimal(0))),
            "status": item.status, "submitted_by": item.submitted_by.get_full_name() or item.submitted_by.get_username(),
            "created_at": item.created_at, "decisions": item.decisions,
            "original_name": item.original_name, "has_document": bool(item.source_file),
            "can_decide": can_decide(user, item)}


def notify(item, users, message):
    Notification.objects.bulk_create([Notification(recipient=u, title=f"Budget: {item.title}",
        message=message, related_type="configuration.BudgetSubmission", related_id=str(item.pk)) for u in users])


class BudgetDocumentOptionsView(APIView):
    permission_classes = [IsActiveUser]

    def get(self, request):
        return Response(options(request.user))


class BudgetDocumentExtractView(APIView):
    permission_classes = [IsActiveUser]

    def post(self, request):
        return Response({"rows": extract(request.user, request.FILES.get("file"))})


class BudgetSubmissionListView(APIView):
    permission_classes = [IsActiveUser]

    def get(self, request):
        return Response([data(item, request.user) for item in visible(request.user)[:100]])

    @transaction.atomic
    def post(self, request):
        raw = request.data.get("rows")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raise ValidationError({"rows": "Use valid budget rows."})
        rows = normalize_rows(request.user, raw)
        try:
            year_id = int(request.data.get("financial_year", ""))
        except (ValueError, TypeError):
            raise ValidationError({"financial_year": "Choose an open financial year."})
        year = get_object_or_404(FinancialYear.objects.select_for_update(), pk=year_id, is_closed=False)
        title = str(request.data.get("title", "")).strip()
        if not title or len(title) > 150:
            raise ValidationError({"title": "Enter a budget title of up to 150 characters."})
        finance = list(reviewers(FINANCE).exclude(pk=request.user.pk))
        cfo = list(reviewers(CFO).exclude(pk=request.user.pk))
        if not finance or not cfo or not any(f.pk != c.pk for f in finance for c in cfo):
            raise ValidationError({"detail": "Assign independent active Finance and CFO reviewers before submitting this budget."})
        ids = {r["cost_center"] for r in rows}
        if BudgetAllocation.objects.filter(financial_year=year, cost_center_id__in=ids).exists():
            raise ValidationError({"rows": "An approved allocation already exists for a selected cost centre and year. Existing budgets are not overwritten by imports."})
        for pending in BudgetSubmission.objects.filter(financial_year=year, status__in=["Pending Finance", "Pending CFO"]):
            if ids.intersection(r["cost_center"] for r in pending.rows):
                raise ValidationError({"rows": "A budget for a selected cost centre is already awaiting approval."})
        upload = request.FILES.get("file")
        if upload:
            read_document_table(upload)  # Validate the retained original, too.
        item = BudgetSubmission.objects.create(title=title, financial_year=year, submitted_by=request.user,
            rows=rows, source_file=upload or "", original_name=Path(upload.name).name[:255] if upload else "")
        notify(item, finance, "A Budget Holder submitted a budget. Review it in your Approval queue; CFO approval follows Finance review.")
        record_audit(action="create", module="configuration", request=request, instance=item, details="Budget submitted for Finance review.")
        return Response(data(item, request.user), status=201)


class BudgetSubmissionReviewView(APIView):
    permission_classes = [IsActiveUser]

    @transaction.atomic
    def post(self, request, pk):
        item = get_object_or_404(BudgetSubmission.objects.select_for_update(), pk=pk)
        if not can_decide(request.user, item):
            raise PermissionDenied("Only an independent reviewer for the current budget stage can decide.")
        decision = request.data.get("decision")
        note = str(request.data.get("note", "")).strip()
        if decision not in ["approve", "reject"] or (decision == "reject" and not note):
            raise ValidationError({"detail": "Choose approve or reject; a reason is required for rejection."})
        old_status = item.status
        if decision == "reject":
            item.status = "Rejected"
        elif old_status == "Pending Finance":
            if not reviewers(CFO).exclude(pk__in=[request.user.pk, item.submitted_by_id]).exists():
                raise ValidationError({"detail": "Assign an independent CFO reviewer before approving."})
            item.status = "Pending CFO"
        else:
            year = FinancialYear.objects.select_for_update().get(pk=item.financial_year_id)
            if year.is_closed:
                raise ValidationError({"detail": "This financial year is closed."})
            rows = normalize_rows(item.submitted_by, item.rows)
            for center_id in sorted({r["cost_center"] for r in rows}):
                if BudgetAllocation.objects.filter(cost_center_id=center_id, financial_year=year).exists():
                    raise ValidationError({"detail": "An allocation was added during review. Reject this submission and upload the corrected budget."})
                lines = [r for r in rows if r["cost_center"] == center_id]
                total = sum((Decimal(r["amount"]) for r in lines), Decimal(0))
                if total >= Decimal("100000000000000"):
                    raise ValidationError({"detail": "The cost centre total exceeds the supported budget limit."})
                allocation = BudgetAllocation.objects.create(cost_center_id=center_id, financial_year=year, amount=total)
                BudgetLine.objects.bulk_create([BudgetLine(allocation=allocation, name=r["name"], code=r["code"],
                    gl_code=r["gl_code"], amount=r["amount"]) for r in lines])
            item.status = "Approved"
        item.decisions = [*item.decisions, {"user_id": request.user.pk,
            "name": request.user.get_full_name() or request.user.get_username(), "stage": old_status,
            "decision": decision, "note": note, "at": timezone.now().isoformat()}]
        item.save(update_fields=["status", "decisions", "updated_at"])
        notify(item, [item.submitted_by], f"Your budget is now {item.status}. {note}")
        if item.status == "Pending CFO":
            notify(item, reviewers(CFO).exclude(pk__in=[request.user.pk, item.submitted_by_id]), "Finance approved this budget. Review it in your Approval queue.")
        record_audit(action="update", module="configuration", request=request, instance=item, details=f"Budget {decision}: {old_status} → {item.status}.")
        return Response(data(item, request.user))


class BudgetSubmissionDownloadView(APIView):
    permission_classes = [IsActiveUser]

    def get(self, request, pk):
        item = get_object_or_404(visible(request.user), pk=pk)
        if not item.source_file:
            raise ValidationError({"detail": "This budget was entered manually."})
        return FileResponse(item.source_file.open("rb"), as_attachment=True, filename=item.original_name)
