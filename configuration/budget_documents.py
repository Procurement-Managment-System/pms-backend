"""Budget document preview, independent review and atomic allocation publication."""
import json
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from openpyxl.utils.exceptions import InvalidFileException
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from datetime import date

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.document_tables import read_document_table
from core.permissions import IsActiveUser, IsInternalUser, IsNotStoreManager, acts_as_admin
from shared_auth.grants import CFO_PERMISSION, FINANCE_REVIEW_PERMISSION, has_pms_permission, users_with_permission
from departments.models import CostCenter, School, Section
from notifications.models import Notification
from audit.services import record_audit
from .models import BudgetSubmission, BudgetAllocation, BudgetLine, FinancialYear

# Budget documents go to Finance review, then to the CFO.
FINANCE = FINANCE_REVIEW_PERMISSION
CFO = CFO_PERMISSION


def has_role(user, permission):
    """Whether ``user`` holds ``permission`` (``FINANCE`` or ``CFO``)."""
    return bool(user.is_active and has_pms_permission(user, permission))


def reviewers(permission):
    return users_with_permission(permission).distinct()


def can_decide(user, item):
    return (
        item.submitted_by_id != user.pk
        and not any(d["user_id"] == user.pk for d in item.decisions)
        and user.pk in [actor.pk for _, actor, _ in budget_cover(item)]
    )


def budget_cover(item, pattern=None):
    from approvals.routing import covered_assignments
    pattern = pattern or (FINANCE if item.status == 'Pending Finance' else CFO if item.status == 'Pending CFO' else None)
    if not pattern:
        return []
    excluded = [item.submitted_by_id, *[d['user_id'] for d in item.decisions]]
    return covered_assignments(reviewers(pattern), school=item.school.name if item.school_id else '',
        area='budgets', excluded=excluded)


def visible(user):
    from requisitions.services import is_budget_holder
    items = BudgetSubmission.objects.select_related("submitted_by", "financial_year", "school")
    if has_role(user, FINANCE) or has_role(user, CFO) or acts_as_admin(user):
        return items
    delegated_ids = [item.pk for item in items.filter(status__in=['Pending Finance', 'Pending CFO']) if can_decide(user, item)]
    if not is_budget_holder(user) and not delegated_ids:
        raise PermissionDenied("Budget documents are only available to Budget Holders and budget reviewers.")
    from django.db.models import Q
    return items.filter(Q(submitted_by=user) | Q(pk__in=delegated_ids))


def holder_upload_scope(user, centers):
    from requisitions.services import BUDGET_HOLDER_PERMISSIONS
    from shared_auth.grants import has_any_pms_permission

    schools = School.objects.filter(is_active=True, activation_pending=False)
    if has_any_pms_permission(user, *BUDGET_HOLDER_PERMISSIONS):
        return centers, schools
    schools = schools.filter(owner=user)
    school_names = schools.values("name")
    return centers.filter(
        Q(campus__in=school_names)
        | (Q(campus="") & (Q(department__campus__in=school_names) | Q(department__campuses__in=schools))),
    ).filter(Q(owner=user) | Q(owner__isnull=True)).distinct(), schools


def options(user):
    require_budget_holder(user)
    centers = CostCenter.objects.filter(is_active=True, activation_pending=False, department__is_active=True, department__activation_pending=False)
    centers, schools = holder_upload_scope(user, centers)
    return {
        "cost_centers": [{"id": center.pk, "code": center.code, "name": center.name,
                          "department_id": center.department_id, "department__name": center.department.name,
                          "schools": [center.campus] if center.campus else list(center.department.campuses.values_list("name", flat=True)) or [center.department.campus]}
                         for center in centers.select_related("department").prefetch_related("department__campuses")],
        "schools": list(schools.values("id", "code", "name")),
        "sections": list(Section.objects.filter(school__in=schools).values("id", "name", "school_id")),
        "financial_years": list(FinancialYear.objects.filter(is_closed=False).values("id", "name")),
    }


def require_budget_holder(user):
    from requisitions.services import is_budget_holder
    if not is_budget_holder(user):
        raise PermissionDenied("Only a Budget Holder can upload or submit a budget.")


def normalize_rows(user, rows, allow_unassigned=False):
    require_budget_holder(user)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
        raise ValidationError({"rows": "Include between 1 and 2,000 budget lines."})
    center_queryset = CostCenter.objects.filter(
        is_active=True, activation_pending=False, department__is_active=True,
        department__activation_pending=False,
    )
    center_queryset, allowed_schools = holder_upload_scope(user, center_queryset)
    school_codes = set(allowed_schools.values_list("code", flat=True))
    centers = {c.code.casefold(): c for c in center_queryset.select_related("department")}
    from .budget_items import budget_lookups, item_fields
    lookups = budget_lookups(rows)
    clean, seen = [], set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValidationError({"rows": f"Row {index}: use a budget line record."})
        center = centers.get(str(row.get("cost_center_code", "")).strip().casefold())
        name = str(row.get("name", "")).strip()
        from core.procurement_policy import is_payroll
        if is_payroll(name):
            raise ValidationError({'rows': 'Salaries and allowances are not procurement budgets.'})
        unassigned = allow_unassigned and not str(row.get("cost_center_code", "")).strip()
        if (not center and not unassigned) or not name or len(name) > 150:
            raise ValidationError({"rows": f"Row {index}: choose an active cost centre and a budget line name (up to 150 characters)."})
        try:
            amount = Decimal(str(row.get("amount", "")).replace(",", "").strip())
            if not amount.is_finite() or amount <= 0 or amount >= Decimal("100000000000000") or amount != amount.quantize(Decimal("0.01")):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            raise ValidationError({"rows": f"Row {index}: use a positive amount with at most two decimal places."})
        code = str(row.get("code") or (f"{center.code}-BL-{index:03d}" if center else "")).strip()
        gl = str(row.get("gl_code", "")).strip()
        key = (center.pk if center else None, code.casefold() or index)
        if len(code) > 50 or len(gl) > 50 or key in seen:
            raise ValidationError({"rows": f"Row {index}: budget line codes must be unique per cost centre and at most 50 characters."})
        seen.add(key)
        clean.append({"cost_center": center.pk if center else None, "cost_center_code": center.code if center else "",
                      "department": center.department.name if center else "", "name": name, "code": code,
                      "gl_code": gl, "amount": str(amount)})
        clean[-1].update(item_fields(row, lookups))
        if clean[-1].get("school_code") and clean[-1]["school_code"] not in school_codes:
            raise PermissionDenied("Only include schools within your budget scope.")
        source = row.get("source")
        if source is not None:
            try:
                months = source["monthly_amounts"]
                if not isinstance(months, dict) or not 1 <= len(months) <= 12:
                    raise ValueError
                normalized = {}
                for period, value in months.items():
                    day = date.fromisoformat(period)
                    value = Decimal(str(value))
                    if day.day != 1 or not value.is_finite() or value < 0:
                        raise ValueError
                    normalized[day.isoformat()] = str(value)
                if sum((Decimal(v) for v in normalized.values()), Decimal(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != amount:
                    raise ValueError
                clean[-1]["source"] = {"sheet": str(source["sheet"])[:31], "row": int(source["row"]), "monthly_amounts": normalized}
            except (KeyError, TypeError, ValueError, InvalidOperation):
                raise ValidationError({"rows": f"Row {index}: check the monthly breakdown. Its total must match the budget amount."})
    return clean


INVALID_WORKBOOK = "This file could not be read as an Excel workbook."


def read_excel_data(reader, upload, *args, **kwargs):
    try:
        return reader(upload, *args, **kwargs)
    except (BadZipFile, ZlibError, InvalidFileException, ParseError, OSError, KeyError, ValueError) as exc:
        raise ValidationError({"file": INVALID_WORKBOOK}) from exc


def validate_excel(upload):
    if not upload.size or upload.size > 10 * 1024 * 1024:
        raise ValidationError({'file': 'Choose a workbook smaller than 10 MB.'})
    try:
        with ZipFile(upload) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 40 * 1024 * 1024:
                raise ValidationError({'file': 'The workbook is too large when unpacked.'})
    except BadZipFile as exc:
        raise ValidationError({"file": INVALID_WORKBOOK}) from exc
    finally:
        upload.seek(0)


def extract(user, upload, cost_center_code="", school=None, skipped=None):
    require_budget_holder(user)
    if upload and Path(upload.name).suffix.lower() == '.xlsx':
        validate_excel(upload)
        from .named_budget_workbook import read_named_budget
        named = read_excel_data(read_named_budget, upload)
        if named is not None:
            resolved = resolve_named_budget(named, school, skipped=skipped)
            if not resolved:
                raise ValidationError({'rows': 'No budget lines match an active cost centre. Check the departments and cost centres in the document.'})
            rows = normalize_rows(user, resolved)
            validate_school_rows(rows, school)
            return rows
    table = read_document_table(upload)
    aliases = {"cost centre code": "cost_center_code", "cost center code": "cost_center_code",
               "cost centre": "cost_center_code", "cost center": "cost_center_code",
               "budget line": "name", "budget line name": "name", "line name": "name",
               "amount (ugx)": "amount", "allocated": "amount", "budget line code": "code", "gl code": "gl_code",
               "item code": "item_code", "category code": "category_code", "school code": "school_code",
               "start date": "start_date", "end date": "end_date", "unit cost": "unit_cost",
               "unit cost (ugx)": "unit_cost", "unit price": "unit_cost", "unit of measure": "unit", "uom": "unit",
               "maximum quantity": "maximum_quantity", "max quantity": "maximum_quantity", "max. quantity": "maximum_quantity"}
    headers = [aliases.get(str(cell or "").strip().lower(), str(cell or "").strip().lower()) for cell in table[0]]
    if not {"cost_center_code", "name", "amount"}.issubset(headers):
        if upload and Path(upload.name).suffix.lower() == ".xlsx":
            from .budget_spreadsheets import read_monthly_budget
            rows = normalize_rows(user, read_excel_data(read_monthly_budget, upload, cost_center_code, allow_unassigned=bool(school)), allow_unassigned=bool(school))
            validate_school_rows(rows, school)
            return rows
        raise ValidationError({"file": "Include Cost centre code, Budget line and Amount columns. Optional: Code and GL code. Amounts are in UGX."})
    rows = normalize_rows(user, [dict(zip(headers, row)) for row in table[1:]])
    validate_school_rows(rows, school)
    return rows


def resolve_named_budget(rows, selected=None, skipped=None):
    """Resolve every named row to existing, active organisational and catalogue records."""
    from catalogue.models import CatalogueItem
    from catalogue.units import normalize_unit
    from catalogue.identity import name_key

    import re
    def school_key(value):
        return re.sub(r'[^\w]+', '', name_key(value))

    schools = list(School.objects.filter(is_active=True, activation_pending=False)
                   .select_related("physical_campus").prefetch_related("sections"))
    centers = list(CostCenter.objects.filter(is_active=True, activation_pending=False,
        department__is_active=True, department__activation_pending=False).select_related('department').prefetch_related('department__campuses'))
    items = {}
    for item in CatalogueItem.objects.filter(is_active=True, review_status='Approved').select_related('category_record').prefetch_related('categories'):
        items.setdefault(name_key(item.name), []).append(item)
    output = []
    for index, row in enumerate(rows, 1):
        document_school = row['school']
        campus = row.get('campus', '')
        full_name = f'{document_school} {campus}'.strip()
        matches = [candidate for candidate in schools if school_key(candidate.name) == school_key(full_name)]
        if campus:
            configured_matches = [
                candidate for candidate in schools
                if candidate.physical_campus and school_key(candidate.physical_campus.name) == school_key(campus)
                and school_key(document_school) in {
                    school_key(candidate.name), school_key(candidate.get_school_type_display()),
                }
            ]
            matches = configured_matches or matches
        if not matches and campus and school_key(document_school).endswith(school_key(campus)):
            matches = [candidate for candidate in schools if school_key(candidate.name) == school_key(document_school)]
        if len(matches) != 1:
            raise ValidationError({'rows': f"Row {index}: school '{document_school}'{f' / {campus}' if campus else ''} must match one active school. Check the school and campus names."})
        school = matches[0]
        if selected and school.pk != selected.pk:
            raise ValidationError({'rows': f"Row {index}: the document school '{school.name}' does not match the selected school '{selected.name}'."})
        matching = [c for c in centers if name_key(c.name) == name_key(row['cost_center_name'])
            and name_key(c.department.name) == name_key(row['department'])
            and (name_key(c.campus) == name_key(school.name) if c.campus else
                 any(s.pk == school.pk for s in c.department.campuses.all()) or name_key(c.department.campus) == name_key(school.name))]
        if len(matching) != 1:
            if len(matching) == 0 and skipped is not None:
                skipped.append({'row': index, 'school': school.name, 'department': row['department'],
                    'cost_center': row['cost_center_name'], 'item': row['item_name'], 'amount': row['amount']})
                continue
            raise ValidationError({'rows': f"Row {index}: cost centre '{row['cost_center_name']}' in department '{row['department']}' and school '{school.name}' must match one active cost centre."})
        matches = items.get(name_key(row['item_name']), [])
        if len(matches) != 1:
            raise ValidationError({'rows': f"Row {index}: item '{row['item_name']}' must match one approved catalogue item."})
        item = matches[0]
        category = item.category_record if item.category_record_id and item.category_record.is_active else next((c for c in item.categories.all() if c.is_active), None)
        if not category or not item.code:
            raise ValidationError({'rows': f"Row {index}: '{item.name}' needs an active category and item code."})
        unit = normalize_unit(row['unit'])
        if not item.unit or normalize_unit(item.unit) != unit:
            raise ValidationError({'rows': f"Row {index}: unit for '{item.name}' must match the catalogue unit ({item.unit or 'not set'})."})
        section = None
        if row.get("section"):
            sections = [entry for entry in school.sections.all() if name_key(entry.name) == name_key(row["section"])]
            if len(sections) != 1:
                raise ValidationError({"rows": f"Row {index}: choose one section in {school.name}."})
            section = sections[0]
        output.append({**({"section_id": section.pk} if section else {}),
            **({"shared_department": True} if row.get("shared_department") else {}),
            'cost_center_code': matching[0].code, 'name': item.name, 'amount': row['amount'],
            'item_code': item.code, 'category_code': category.code, 'school_code': school.code,
            'unit': item.unit, 'unit_cost': row['unit_cost'], 'maximum_quantity': row['maximum_quantity'],
            'start_date': row['start_date'], 'end_date': row['end_date']})
    return output


def selected_school(value):
    if value in (None, ""):
        return None
    try:
        return School.objects.get(pk=int(value), is_active=True)
    except (ValueError, TypeError, School.DoesNotExist):
        raise ValidationError({"school": "Choose an active school for this budget."})


def validate_school_rows(rows, school):
    if not school:
        return
    if not school.is_active:
        raise ValidationError({"school": "This school is no longer active."})
    centers = CostCenter.objects.filter(pk__in=[row["cost_center"] for row in rows if row.get("cost_center")]).select_related("department").prefetch_related("department__campuses")
    for center in centers:
        matches = center.campus == school.name if center.campus else center.department.campus == school.name or any(item.pk == school.pk for item in center.department.campuses.all())
        if not matches:
            raise ValidationError({"rows": f"Choose cost centres belonging to {school.name} for this school budget."})


def validate_source_year(rows, year):
    from calendar import monthrange
    for row in rows:
        for period in row.get("source", {}).get("monthly_amounts", {}):
            day = date.fromisoformat(period)
            last_day = day.replace(day=monthrange(day.year, day.month)[1])
            if day < year.start_date or last_day > year.end_date:
                raise ValidationError({"financial_year": "Choose a financial year covering all months in this document."})


def data(item, user):
    return {"id": item.pk, "title": item.title, "financial_year": item.financial_year_id,
            "financial_year_name": item.financial_year.name, "rows": item.rows,
            "school": item.school_id, "school_name": item.school.name if item.school else "",
            "total": str(sum((Decimal(r["amount"]) for r in item.rows), Decimal(0))),
            "status": item.status, "submitted_by": item.submitted_by.get_full_name() or item.submitted_by.get_username(),
            "created_at": item.created_at, "decisions": item.decisions,
            "original_name": item.original_name, "has_document": bool(item.source_file),
            "can_decide": can_decide(user, item)}


def notify(item, users, message):
    Notification.objects.bulk_create([Notification(recipient=u, title=f"Budget: {item.title}",
        message=message, related_type="configuration.BudgetSubmission", related_id=str(item.pk)) for u in users])


class BudgetDocumentOptionsView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    def get(self, request):
        return Response(options(request.user))


class BudgetDocumentTemplateView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    def get(self, request):
        require_budget_holder(request.user)
        from .budget_template import budget_template
        return FileResponse(budget_template(), as_attachment=True,
            filename='budget-upload-template.xlsx',
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


class BudgetDocumentExtractView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    def post(self, request):
        require_budget_holder(request.user)
        school = selected_school(request.data.get("school"))
        skipped = []
        rows = extract(request.user, request.FILES.get("file"), request.data.get("cost_center_code", ""), school, skipped=skipped)
        return Response({"rows": rows, "skipped": skipped})


class BudgetSubmissionListView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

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
        school = selected_school(request.data.get("school"))
        validate_school_rows(rows, school)
        try:
            year_id = int(request.data.get("financial_year", ""))
        except (ValueError, TypeError):
            raise ValidationError({"financial_year": "Choose an open financial year."})
        year = get_object_or_404(FinancialYear.objects.select_for_update(), pk=year_id, is_closed=False)
        validate_source_year(rows, year)
        from .budget_items import validate_item_rows
        validate_item_rows(rows, year, school)
        title = str(request.data.get("title", "")).strip()
        if not title or len(title) > 150:
            raise ValidationError({"title": "Enter a budget title of up to 150 characters."})
        from approvals.routing import covered_reviewers
        finance = covered_reviewers(reviewers(FINANCE), school=school.name if school else '', area='budgets', excluded=[request.user.pk])
        cfo = covered_reviewers(reviewers(CFO), school=school.name if school else '', area='budgets', excluded=[request.user.pk])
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
            if Path(upload.name).suffix.lower() == '.xlsx':
                validate_excel(upload)
                from .named_budget_workbook import read_named_budget
                if read_excel_data(read_named_budget, upload) is None:
                    read_document_table(upload)
            else:
                read_document_table(upload)
        item = BudgetSubmission.objects.create(title=title, financial_year=year, school=school, submitted_by=request.user,
            rows=rows, source_file=upload or "", original_name=Path(upload.name).name[:255] if upload else "")
        notify(item, finance, "A Budget Holder submitted a budget. Review it in your Approval queue; CFO approval follows Finance review.")
        record_audit(action="create", module="configuration", request=request, instance=item, details="Budget submitted for Finance review.")
        return Response(data(item, request.user), status=201)


class BudgetSubmissionReviewView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    @transaction.atomic
    def post(self, request, pk):
        item = get_object_or_404(BudgetSubmission.objects.select_for_update(), pk=pk)
        if not can_decide(request.user, item):
            raise PermissionDenied("Only an independent reviewer for the current budget stage can decide.")
        from approvals.routing import record_cover
        record_cover(request, item, budget_cover(item))
        decision = request.data.get("decision")
        note = str(request.data.get("note", "")).strip()
        if decision not in ["approve", "reject"] or (decision == "reject" and not note):
            raise ValidationError({"detail": "Choose approve or reject; a reason is required for rejection."})
        old_status = item.status
        if decision == "reject":
            item.status = "Rejected"
        elif old_status == "Pending Finance":
            if not [actor for _, actor, _ in budget_cover(item, CFO) if actor.pk != request.user.pk]:
                raise ValidationError({"detail": "Assign an independent CFO reviewer before approving."})
            item.status = "Pending CFO"
        else:
            year = FinancialYear.objects.select_for_update().get(pk=item.financial_year_id)
            if year.is_closed:
                raise ValidationError({"detail": "This financial year is closed."})
            rows = normalize_rows(item.submitted_by, item.rows)
            validate_school_rows(rows, item.school)
            validate_source_year(rows, year)
            from .budget_items import validate_item_rows, budget_lookups, build_item
            from .models import BudgetItem
            validate_item_rows(rows, year, item.school)
            center_ids = {row["cost_center"] for row in rows}
            if BudgetAllocation.objects.filter(cost_center_id__in=center_ids, financial_year=year).exists():
                raise ValidationError({"detail": "An allocation was added during review. Reject this submission and upload the corrected budget."})
            grouped = {center_id: [] for center_id in center_ids}
            for row in rows:
                grouped[row["cost_center"]].append(row)
            allocations = []
            for center_id, lines in grouped.items():
                total = sum((Decimal(row["amount"]) for row in lines), Decimal(0))
                if total >= Decimal("100000000000000"):
                    raise ValidationError({"detail": "The cost centre total exceeds the supported budget limit."})
                allocations.append(BudgetAllocation(cost_center_id=center_id, financial_year=year, amount=total))
            BudgetAllocation.objects.bulk_create(allocations)
            by_center = {allocation.cost_center_id: allocation for allocation in allocations}
            lines = [BudgetLine(allocation=by_center[row["cost_center"]], name=row["name"], code=row["code"],
                                gl_code=row["gl_code"], amount=Decimal(row["amount"])) for row in rows]
            BudgetLine.objects.bulk_create(lines)
            lookups = budget_lookups(rows)
            items = [build_item(row, line, lookups) for row, line in zip(rows, lines) if row.get("item_code")]
            BudgetItem.objects.bulk_create(items)
            item.status = "Approved"
        item.decisions = [*item.decisions, {"user_id": request.user.pk,
            "name": request.user.get_full_name() or request.user.get_username(), "stage": old_status,
            "decision": decision, "note": note, "at": timezone.now().isoformat()}]
        item.save(update_fields=["status", "decisions", "updated_at"])
        if item.status == "Approved" and item.school_id:
            from requisitions.school_budget_bridge import sync_approved_school_budget
            sync_approved_school_budget(item.school_id, item.financial_year_id)
        notify(item, [item.submitted_by], f"Your budget is now {item.status}. {note}")
        if item.status == "Pending CFO":
            notify(item, [actor for _, actor, _ in budget_cover(item)], "Finance approved this budget. Review it in your Approval queue.")
        record_audit(action="update", module="configuration", request=request, instance=item, details=f"Budget {decision}: {old_status} → {item.status}.")
        return Response(data(item, request.user))


class BudgetSubmissionDownloadView(APIView):
    permission_classes = [IsActiveUser, IsInternalUser, IsNotStoreManager]

    def get(self, request, pk):
        item = get_object_or_404(visible(request.user), pk=pk)
        if not item.source_file:
            raise ValidationError({"detail": "This budget was entered manually."})
        try:
            document = item.source_file.open("rb")
        except FileNotFoundError:
            raise ValidationError({"detail": "The original document is no longer available on the server. Contact your administrator to restore it."})
        return FileResponse(document, as_attachment=True, filename=item.original_name)
