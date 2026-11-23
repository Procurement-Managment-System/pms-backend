"""Preview and import departments and cost centres from one table."""
from pathlib import Path
from itertools import islice

from django.db import transaction
from openpyxl import load_workbook
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import record_audit
from core.document_tables import read_document_table
from core.permissions import IsStrictSystemAdmin
from core.record_codes import reserve_record_code
from .models import CostCenter, Department, School


def read_rows(upload):
    if not upload or not upload.size or upload.size > 10 * 1024 * 1024:
        raise ValidationError({'file': 'Choose a file smaller than 10 MB.'})
    tables = []
    if Path(upload.name).suffix.lower() == '.xlsx':
        from zipfile import ZipFile, BadZipFile
        try:
            with ZipFile(upload) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > 40 * 1024 * 1024:
                    raise ValidationError({'file': 'The workbook is too large when unpacked.'})
        except BadZipFile as exc:
            raise ValidationError({'file': 'Choose a valid Excel workbook.'}) from exc
        upload.seek(0)
        workbook = load_workbook(upload, read_only=True, data_only=True)
        try:
            if len(workbook.worksheets) > 50:
                raise ValidationError({'file': 'Use at most 50 worksheets.'})
            for sheet in workbook:
                if sheet.max_row and sheet.max_row > 2001:
                    raise ValidationError({'file': 'Use at most 2,000 rows per sheet.'})
                table = list(islice(sheet.iter_rows(max_col=50, values_only=True), 2002))
                if len(table) > 2001:
                    raise ValidationError({'file': 'Use at most 2,000 rows per sheet.'})
                tables.append(table)
        finally:
            workbook.close()
            upload.seek(0)
    else:
        tables = [read_document_table(upload)]
    for table in tables:
        for offset, row in enumerate(table[:25]):
            headers = [str(v or '').strip().casefold() for v in row]
            aliases = {'department name': 'department', 'cost center': 'cost centre',
                       'cost centre name': 'cost centre', 'cost center name': 'cost centre',
                       'school name': 'school'}
            headers = [aliases.get(h, h) for h in headers]
            if {'school', 'department', 'cost centre'}.issubset(headers):
                indexes = [headers.index(h) for h in ('school', 'department', 'cost centre')]
                records, seen = [], set()
                for row in table[offset + 1:]:
                    values = [str(row[i] or '').strip() if i < len(row) else '' for i in indexes]
                    if not any(values):
                        continue
                    if not all(values) or any(len(v) > 120 for v in values):
                        raise ValidationError({'file': 'Each row needs a school, department and cost centre (maximum 120 characters).'})
                    key = tuple(v.casefold() for v in values)
                    if key not in seen:
                        records.append(dict(zip(('school', 'department', 'cost_center'), values)))
                        seen.add(key)
                if not records:
                    raise ValidationError({'file': 'The table has no department and cost centre rows.'})
                return records
    raise ValidationError({'file': 'Include School, Department and Cost centre columns.'})


def validate_rows(rows):
    schools = {s.name.casefold(): s for s in School.objects.filter(is_active=True, activation_pending=False)}
    departments = {d.name.casefold(): d for d in Department.objects.prefetch_related('campuses')}
    existing = list(CostCenter.objects.select_related('department'))
    for row in rows:
        school = schools.get(row['school'].casefold())
        if not school:
            raise ValidationError({'file': f"School '{row['school']}' does not match an active school."})
        department = departments.get(row['department'].casefold())
        if department and (not department.is_active or department.activation_pending):
            row.update(department=department.name, department_exists=True, cost_center_exists=False,
                       skip_reason='Existing department is inactive or pending.')
            continue
        if department and ((department.campuses.exists() and not department.campuses.filter(pk=school.pk).exists())
                           or (not department.campuses.exists() and department.campus != school.name)):
            row.update(department=department.name, department_exists=True, cost_center_exists=False,
                       skip_reason=f'Existing department is not assigned to {school.name}.')
            continue
        row['school'] = school.name
        row['department'] = department.name if department else row['department']
        row['department_exists'] = bool(department)
        matches = [c for c in existing if department and c.department_id == department.pk
                   and c.name.casefold() == row['cost_center'].casefold()
                   and (not c.campus or c.campus.casefold() == school.name.casefold())]
        if len(matches) > 1 or any(not c.is_active or c.activation_pending for c in matches):
            raise ValidationError({'file': f"Cost centre '{row['cost_center']}' is ambiguous, inactive or pending."})
        row['cost_center_exists'] = bool(matches)
    return rows


class OrganisationImportView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    @transaction.atomic
    def post(self, request):
        rows = read_rows(request.FILES.get('file'))
        if request.data.get('action') == 'import':
            from configuration.models import RecordCodeSequence
            for prefix in ('DEP', 'CC'):
                RecordCodeSequence.objects.get_or_create(prefix=prefix)
                RecordCodeSequence.objects.select_for_update().get(prefix=prefix)
        rows = validate_rows(rows)
        if request.data.get('action') != 'import':
            return Response({'rows': rows})
        created_departments = created_centres = 0
        skipped = [row for row in rows if row.get('skip_reason')]
        created_ids = set()
        for row in rows:
            if row.get('skip_reason'):
                continue
            school = School.objects.get(name=row['school'])
            department = Department.objects.filter(name__iexact=row['department']).first()
            if department is None:
                department = Department.objects.create(name=row['department'], code=reserve_record_code('department'), campus=school.name, created_by=request.user)
                department.campuses.add(school)
                created_departments += 1
                created_ids.add(department.pk)
            elif department.pk in created_ids:
                department.campuses.add(school)
            from django.db.models import Q
            center = CostCenter.objects.filter(Q(campus__iexact=school.name) | Q(campus=''), department=department, name__iexact=row['cost_center']).first()
            if center is None:
                center = CostCenter.objects.create(name=row['cost_center'], code=reserve_record_code('costcenter'), department=department, campus=school.name, created_by=request.user)
                created_centres += 1
        record_audit(action='create', module='departments', request=request, details=f'Imported {created_departments} departments and {created_centres} cost centres.')
        return Response({'departments_created': created_departments, 'cost_centers_created': created_centres,
                         'skipped': skipped})
