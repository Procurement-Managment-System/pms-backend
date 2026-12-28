"""Catalogue visibility and the organisations a request is for."""
from django.db.models import Q
from rest_framework import serializers

from departments.models import Department, School
from .models import CatalogueCategory
from shared_auth.grants import FINANCE_PERMISSION, PROCUREMENT_MANAGER_PERMISSION, SYSTEM_ADMIN_PERMISSION, has_any_pms_permission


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
    """Catalogue items are not restricted to schools, campuses or departments:
    every approved item in an active category is open to every organisation."""
    return Q()


def categories_for(pairs):
    """Categories open to ``pairs``: every active category. Neither categories
    nor items are restricted to schools, campuses, departments or shops."""
    return CatalogueCategory.objects.filter(is_active=True)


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
    # An item is visible when one of the assignments reaches it and its
    # category (if any) is active.
    eligible = items.filter(_scope_filter(pairs or [])).filter(category_scope(categories_for(pairs)))
    return items.filter(pk__in=eligible.values('pk'))


def manages_catalogue(request):
    user = request.user
    if request.query_params.get('for_request', '').lower() in {'1', 'true'}:
        return False
    if not hasattr(request, '_catalogue_management_access'):
        # System administrators see the whole catalogue even when placed at a
        # school; Finance and Procurement Managers only when unattached.
        request._catalogue_management_access = has_any_pms_permission(user, SYSTEM_ADMIN_PERMISSION) or (
            has_any_pms_permission(user, FINANCE_PERMISSION, PROCUREMENT_MANAGER_PERMISSION)
            and not organisation_pairs(user)
        )
    return request._catalogue_management_access


NO_ACCESS = object()


def selected_destination_pairs(request):
    """Pairs for the school or shop a request form selected, if it passed one.

    Returns None when no destination was passed (use all of the user's
    assignments), NO_ACCESS when the user may not request for it, and
    otherwise the pairs the submission check uses: a school's pair, or none
    for a shop. Items themselves are open to every school and shop.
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
