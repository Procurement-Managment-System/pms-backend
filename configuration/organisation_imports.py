"""Read-only document preview and atomic proposals using existing approval rules."""
import re
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import audited_create
from core.document_tables import read_document_table
from core.permissions import IsStrictSystemAdmin
from departments.models import School, Department, CostCenter, DepartmentMembership
from requisitions.services import is_budget_holder
from .models import ConfigurationChange
from .serializers import ConfigurationChangeSerializer
from .services import organisation_today, review_configuration_change

User = get_user_model()
ALIASES = {
    'department': {'department', 'department name'},
    'cost_centre': {'cost centre', 'cost center', 'cost centre name', 'cost center name'},
    'owner': {'budget holder', 'accountable user', 'owner', 'owner username'},
    'head': {'department head', 'head', 'head username'},
    'description': {'description', 'details'},
    'school': {'school', 'campus', 'school name'},
}


def text(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def context(data, lock=False):
    kind = serializers.ChoiceField(choices=['departments', 'cost-centres']).run_validation(data.get('kind'))
    school_id = serializers.IntegerField(min_value=1).run_validation(data.get('school'))
    schools = School.objects.select_for_update() if lock else School.objects.all()
    school = schools.filter(pk=school_id, is_active=True, activation_pending=False).first()
    if not school:
        raise ValidationError({'school': 'Select an active school.'})
    if kind == 'departments' and (not school.owner or not school.owner.is_active):
        raise ValidationError({'school': 'Assign a head to this school before sending departments for approval.'})
    return kind, school


def extract(upload, kind):
    table = read_document_table(upload)
    required = 'department' if kind == 'departments' else 'cost_centre'
    for offset, row in enumerate(table[:25]):
        headers = [text(cell).lower().replace('_', ' ') for cell in row]
        columns = {key: next((i for i, header in enumerate(headers) if header in names), None)
                   for key, names in ALIASES.items()}
        if columns[required] is not None:
            result = []
            for index, values in enumerate(table[offset + 1:], offset + 2):
                result.append({**{key: text(values[column]) if column is not None and column < len(values) else ''
                                  for key, column in columns.items()}, 'source_row': index})
            return result
    heading = 'Department' if kind == 'departments' else 'Cost centre'
    raise ValidationError({'file': f'Include a table with a {heading} column. Download the example to see the headings.'})


def normalize(rows, kind, school, default_department='', default_owner=''):
    if not isinstance(rows, list) or not rows or len(rows) > 500:
        raise ValidationError({'rows': 'Include between 1 and 500 rows.'})
    results, seen = [], set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValidationError({'rows': f'Row {index}: check the row details.'})
        name = text(row.get('department') if kind == 'departments' else row.get('cost_centre'))
        prefix = f'Row {index}: '
        if not name or len(name) > 120:
            raise ValidationError({'rows': prefix + 'Enter a name of at most 120 characters.'})
        if text(row.get('school')) and text(row['school']).casefold() != school.name.casefold():
            raise ValidationError({'rows': prefix + 'The school must match the school selected above.'})
        department, owner, head = None, None, None
        if kind == 'cost-centres':
            department_name = text(default_department or row.get('department'))
            department = Department.objects.filter(name__iexact=department_name, is_active=True, activation_pending=False).first()
            if not department or not (department.campuses.filter(pk=school.pk).exists()
                    or (not department.campuses.exists() and department.campus == school.name)):
                results.append({'department': department_name, 'cost_centre': name, 'owner': '', 'head': '',
                    'description': text(row.get('description')), 'school': school.name,
                    'skip_reason': 'Department not found as active and approved for this school. Check its name and approval.',
                    'department_id': None, 'owner_id': None, 'head_id': None})
                continue
            username = text(default_owner or row.get('owner'))
            owner = User.objects.filter(username__iexact=username, is_active=True).first() if username else None
            if not owner or not is_budget_holder(owner):
                raise ValidationError({'rows': prefix + 'Enter an active Budget Holder’s username or select a default Budget Holder.'})
        elif text(row.get('head')):
            head = User.objects.filter(username__iexact=text(row['head']), is_active=True).first()
            if not head:
                raise ValidationError({'rows': prefix + 'The department head’s username was not found.'})
        key = (name.casefold(), department.pk if department else None)
        reason = ''
        if key in seen:
            reason = 'Repeated in this document'
        seen.add(key)
        if kind == 'departments':
            existing = Department.objects.filter(name__iexact=name).first()
            if existing and not (existing.campuses.filter(pk=school.pk).exists()
                    or (not existing.campuses.exists() and existing.campus == school.name)):
                raise ValidationError({'rows': prefix + 'This department already exists in another school. Edit that department to link another school.'})
            pending = ConfigurationChange.objects.filter(tab='Schools & departments', record__kind='Department', record__name__iexact=name)
        else:
            existing = CostCenter.objects.filter(name__iexact=name, department=department).filter(campus__in=['', school.name]).first()
            pending = ConfigurationChange.objects.filter(tab='Cost centres', record__name__iexact=name,
                record__details__department_id=department.pk, record__scope=school.name)
        if existing:
            reason = 'Already exists'
        elif pending.filter(status__in=['Draft', 'Pending review']).exists():
            reason = 'Already awaiting approval'
        result = {'department': name if kind == 'departments' else department.name,
            'cost_centre': name if kind == 'cost-centres' else '',
            'owner': owner.get_username() if owner else '', 'head': head.get_username() if head else '',
            'description': text(row.get('description')), 'school': school.name,
            'skip_reason': reason, 'department_id': department.pk if department else None,
            'owner_id': owner.pk if owner else None, 'head_id': head.pk if head else None}
        results.append(result)
    return results


class OrganisationImportPreviewView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    def get(self, request):
        departments = Department.objects.filter(is_active=True, activation_pending=False).prefetch_related('campuses')
        users = User.objects.filter(is_active=True).prefetch_related('groups')
        return Response({
            'schools': list(School.objects.filter(is_active=True, activation_pending=False).values('id', 'name')),
            'departments': [{'id': d.pk, 'name': d.name, 'campus': d.campus,
                'school_ids': [school.pk for school in d.campuses.all()]} for d in departments],
            'owners': [{'id': u.pk, 'username': u.get_username(), 'name': u.get_full_name() or u.get_username(),
                'school_ids': sorted(set(DepartmentMembership.objects.filter(user=u, is_active=True, school__isnull=False).values_list('school_id', flat=True)) |
                    set(School.objects.filter(is_active=True, name__in=CostCenter.objects.filter(owner=u, is_active=True, activation_pending=False).exclude(campus='').values_list('campus', flat=True)).values_list('id', flat=True)))}
                for u in users if is_budget_holder(u)],
        })

    def post(self, request):
        kind, school = context(request.data)
        extracted = extract(request.FILES.get('file'), kind)
        if kind == 'cost-centres':
            for row in extracted:
                row['owner'] = ''  # The reviewer is selected in the form, never from the document.
        rows = normalize(extracted, kind, school,
            request.data.get('department', ''), request.data.get('owner', ''))
        return Response({'rows': rows, 'school': school.pk, 'kind': kind})


class OrganisationImportSubmitView(APIView):
    permission_classes = [IsStrictSystemAdmin]

    @transaction.atomic
    def post(self, request):
        kind, school = context(request.data, lock=True)
        effective = serializers.DateField().run_validation(request.data.get('effective', str(organisation_today())))
        rows = normalize(request.data.get('rows'), kind, school)
        sent, skipped_rows = [], []
        for row in rows:
            if row['skip_reason']:
                skipped_rows.append(row)
                continue
            record = {'id': str(uuid4()), 'name': row['department'] if kind == 'departments' else row['cost_centre'],
                'scope': school.name, 'owner': row['owner'] or row['head'] or 'Unassigned',
                'value': row['description'], 'code': '', 'status': 'Active',
                'details': {'head_id': row['head_id'], 'campus_ids': [school.pk]} if kind == 'departments'
                           else {'department_id': row['department_id'], 'owner_id': row['owner_id']}}
            if kind == 'departments':
                record['kind'] = 'Department'
            serializer = ConfigurationChangeSerializer(data={
                'tab': 'Schools & departments' if kind == 'departments' else 'Cost centres',
                'record': record, 'effective': effective, 'reason': 'Added from an organisation document.'},
                context={'request': request})
            serializer.is_valid(raise_exception=True)
            change = audited_create(serializer, request, 'configuration', proposed_by=request.user)
            review_configuration_change(change.pk, 'submit', request)
            sent.append(change.pk)
        return Response({'sent': len(sent), 'skipped': len(skipped_rows), 'skipped_rows': skipped_rows, 'changes': sent}, status=201)
