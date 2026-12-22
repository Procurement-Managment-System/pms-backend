"""Catalogue visibility and validated, paired organisation assignments."""
from django.db.models import Q
from rest_framework import serializers

from departments.models import Department, School
from .models import CatalogueCategory, CategoryAvailability, ItemAvailability
from core.permissions import FINANCE_ROLE_PATTERN, PROCUREMENT_ROLE_PATTERN, acts_as_admin


def validate_availability(value):
    if not isinstance(value, list) or len(value) > 100:
        raise serializers.ValidationError('Use at most 100 school assignments.')
    result, seen = [], set()
    for entry in value:
        if not isinstance(entry, dict):
            raise serializers.ValidationError('Select a school and optional department.')
        school = serializers.PrimaryKeyRelatedField(
            queryset=School.objects.filter(is_active=True, activation_pending=False),
            error_messages={'does_not_exist': 'Select an active school.', 'incorrect_type': 'Select a school.'},
        ).run_validation(entry.get('school'))
        department = None
        if entry.get('department') is not None:
            department = serializers.PrimaryKeyRelatedField(
                queryset=Department.objects.filter(is_active=True, activation_pending=False),
                error_messages={'does_not_exist': 'Select an active department.', 'incorrect_type': 'Select a department.'},
            ).run_validation(entry['department'])
            matches = (department.campuses.filter(pk=school.pk).exists()
                       if department.campuses.exists() else department.campus == school.name)
            if not matches:
                raise serializers.ValidationError('Choose a department in this school.')
        pair = (school.pk, department.pk if department else None)
        if pair not in seen:
            result.append({'school': pair[0], 'department': pair[1],
                           'school_name': school.name, 'department_name': department.name if department else ''})
            seen.add(pair)
    return result


def replace_availability(instance, rows):
    model, field = ((ItemAvailability, 'item') if instance._meta.model_name == 'catalogueitem'
                    else (CategoryAvailability, 'category'))
    instance.availability.all().delete()
    model.objects.bulk_create([model(**{field: instance, 'school_id': row['school'],
                                       'department_id': row.get('department')}) for row in rows])


def availability_data(instance):
    return [{'school': row.school_id, 'department': row.department_id}
            for row in instance.availability.all()]


def organisation_pairs(user):
    if not user or not user.is_authenticated or not user.is_active:
        return []
    from departments.user_assignments import requester_memberships, valid_requester_membership
    from departments.models import DepartmentMembership

    memberships = list(requester_memberships(user))
    school_memberships = list(DepartmentMembership.objects.filter(user=user, is_active=True,
        department__isnull=True, shop__isnull=True).select_related('school', 'section', 'physical_campus'))
    if memberships or school_memberships:
        pairs = {(item.school_id, item.department_id) for item in memberships if valid_requester_membership(item)}
        for item in school_memberships:
            if item.school_id and not item.department_id and item.school.is_active and not item.school.activation_pending:
                if not item.section_id or item.section.school_id == item.school_id:
                    pairs.add((item.school_id, None))
            elif item.physical_campus_id and not item.school_id:
                pairs.update((school.pk, None) for school in item.physical_campus.schools.filter(is_active=True, activation_pending=False))
        return sorted(pairs, key=lambda pair: (pair[0], pair[1] or 0))
    pairs = set()
    departments = Department.objects.filter(is_active=True, activation_pending=False).filter(
        Q(head=user) | Q(memberships__user=user, memberships__is_active=True, memberships__physical_campus__isnull=True)
        | Q(cost_centers__owner=user, cost_centers__is_active=True, cost_centers__activation_pending=False)
    ).distinct().prefetch_related('campuses')
    for department in departments:
        schools = department.campuses.filter(is_active=True, activation_pending=False)
        if not department.campuses.exists():
            schools = School.objects.filter(name=department.campus, is_active=True, activation_pending=False)
        pairs.update((school.pk, department.pk) for school in schools)
    pairs.update((school.pk, None) for school in School.objects.filter(
        owner=user, is_active=True, activation_pending=False))
    return sorted(pairs, key=lambda pair: (pair[0], pair[1] or 0))


def _scope_filter(pairs):
    condition = Q(availability__isnull=True, school_types=[])
    types = dict(School.objects.filter(pk__in={school for school, _ in pairs}).values_list('pk', 'school_type'))
    for school, department in pairs:
        scope = Q(availability__isnull=True) | Q(availability__school_id=school, availability__department__isnull=True)
        if department is not None:
            scope |= Q(availability__school_id=school, availability__department_id=department)
        school_type = Q(school_types=[])
        if types.get(school):
            school_type |= Q(school_types__contains=[types[school]])
        condition |= scope & school_type
    return condition


def categories_for(pairs):
    return CatalogueCategory.objects.filter(is_active=True).filter(_scope_filter(pairs)).distinct()


def items_for(items, pairs):
    def category_scope(categories):
        return (
        Q(categories__in=categories)
        | Q(categories__isnull=True, category_record__in=categories)
        | Q(categories__isnull=True, category_record__isnull=True, category='')
        | Q(categories__isnull=True, category_record__isnull=True, category__in=categories.values('name'))
        | (Q(categories__isnull=True, category_record__isnull=True)
           & ~Q(category__in=CatalogueCategory.objects.values('name')))
        )
    # An item's school and its category's school must match the same
    # assignment; two unrelated assignments must not grant cross-school access.
    scopes = Q(pk__in=[])
    for pair in pairs or [None]:
        scope = [pair] if pair else []
        scopes |= _scope_filter(scope) & category_scope(categories_for(scope))
    eligible = items.filter(scopes)
    return items.filter(pk__in=eligible.values('pk'))


def manages_catalogue(request):
    user = request.user
    if request.query_params.get('for_request', '').lower() in {'1', 'true'}:
        return False
    if not hasattr(request, '_catalogue_management_access'):
        has_management_role = bool(acts_as_admin(user) or user.groups.filter(
            Q(name__iregex=FINANCE_ROLE_PATTERN) | Q(name__iregex=PROCUREMENT_ROLE_PATTERN),
        ).exists())
        request._catalogue_management_access = has_management_role and not organisation_pairs(user)
    return request._catalogue_management_access


def availability_from_columns(row):
    school_value = str(row.get('school', '') or '').strip()
    department_value = str(row.get('department', '') or '').strip()
    if not school_value and not department_value:
        return None
    schools = School.objects.filter(is_active=True, activation_pending=False).filter(
        Q(code__iexact=school_value) | Q(name__iexact=school_value))
    if schools.count() != 1:
        raise serializers.ValidationError('Choose a valid school code or name.')
    department = None
    if department_value:
        departments = Department.objects.filter(is_active=True, activation_pending=False).filter(
            Q(code__iexact=department_value) | Q(name__iexact=department_value))
        if departments.count() != 1:
            raise serializers.ValidationError('Choose a valid department code or name.')
        department = departments.get().pk
    return [{'school': schools.get().pk, 'department': department}]


NO_ACCESS = object()


def selected_destination_pairs(request):
    """Pairs for the school or shop a request form selected, if it passed one.

    Returns None when no destination was passed (use all of the user's
    assignments), NO_ACCESS when the user may not request for it, and
    otherwise the pairs the submission check uses: a school's pair, or none
    for a shop (shops see only items shared without school restrictions).
    """
    params = request.query_params
    if params.get('for_request', '').lower() not in {'1', 'true'}:
        return None
    school_id, shop_id = params.get('school', '').strip(), params.get('shop', '').strip()
    if not school_id and not shop_id:
        return None
    if (school_id and not school_id.isdecimal()) or (shop_id and not shop_id.isdecimal()) or (school_id and shop_id):
        return NO_ACCESS
    from departments.models import Shop
    from requisitions.catalogue_workflow import destination_allowed
    school = School.objects.filter(pk=school_id).first() if school_id else None
    shop = Shop.objects.filter(pk=shop_id).first() if shop_id else None
    if not (school or shop) or not destination_allowed(request.user, school=school, shop=shop):
        return NO_ACCESS
    return [] if shop else request_pairs(None, school)


def visible_items(items, request):
    if manages_catalogue(request):
        return items
    selected = selected_destination_pairs(request)
    if selected is NO_ACCESS:
        return items.none()
    return items_for(items, organisation_pairs(request.user) if selected is None else selected)


def visible_categories(categories, request):
    if manages_catalogue(request):
        return categories
    selected = selected_destination_pairs(request)
    if selected is NO_ACCESS:
        return categories.none()
    pairs = organisation_pairs(request.user) if selected is None else selected
    return categories.filter(pk__in=categories_for(pairs).values('pk'))


def request_pairs(department, school):
    if school and school.is_active and not school.activation_pending:
        return [(school.pk, department.pk if department else None)]
    if department and department.is_active and not department.activation_pending:
        schools = department.campuses.filter(is_active=True, activation_pending=False)
        if not department.campuses.exists():
            schools = School.objects.filter(name=department.campus, is_active=True, activation_pending=False)
        if schools.count() == 1:
            return [(schools.get().pk, department.pk)]
    return []
