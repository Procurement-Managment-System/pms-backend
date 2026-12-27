"""Destination choices for the catalogue workflow, independent of reviewer departments."""
from shared_auth.grants import REQUEST_ALL_SCHOOLS_PERMISSION, REQUEST_ALL_SHOPS_PERMISSION, has_pms_permission

from .models import DepartmentMembership, School, Shop


def requester_destinations(user):
    choices = {}

    def add(school=None, shop=None, section=None, department=None):
        if school and (not school.is_active or school.activation_pending):
            return
        if section and (not school or section.school_id != school.pk):
            return
        campus = shop.physical_campus if shop else school.physical_campus
        key = (school.pk if school else None, shop.pk if shop else None, section.pk if section else None)
        choices.setdefault(key, {
            'school': school.pk if school else None, 'shop': shop.pk if shop else None,
            'section': section.pk if section else None,
            'campus': school.name if school else '', 'school_name': school.name if school else '',
            'shop_name': shop.name if shop else '', 'section_name': section.name if section else '',
            'physical_campus': campus.pk if campus else None,
            'physical_campus_name': campus.name if campus else '',
            'department': str(department.pk) if department else '',
            'department_name': department.name if department else '',
        })

    for membership in DepartmentMembership.objects.filter(user=user, is_active=True).select_related(
        'school__physical_campus', 'shop__physical_campus', 'section', 'department', 'physical_campus'
    ).order_by('-is_primary', 'pk'):
        if membership.shop_id:
            add(shop=membership.shop, department=membership.department)
        elif membership.school_id:
            add(school=membership.school, section=membership.section, department=membership.department)
        elif membership.physical_campus_id:
            for school in membership.physical_campus.schools.filter(is_active=True, activation_pending=False):
                add(school=school)
    for school in School.objects.filter(owner=user).select_related('physical_campus'):
        add(school=school)
    # Linked places come first; these permissions then add every other school or shop.
    if has_pms_permission(user, REQUEST_ALL_SCHOOLS_PERMISSION):
        for school in School.objects.filter(is_active=True, activation_pending=False).select_related(
                'physical_campus').order_by('name'):
            add(school=school)
    if has_pms_permission(user, REQUEST_ALL_SHOPS_PERMISSION):
        for shop in Shop.objects.select_related('physical_campus').order_by('name'):
            add(shop=shop)
    records = list(choices.values())
    return {**(records[0] if records else {'school': None, 'shop': None, 'campus': '', 'department': '', 'department_name': ''}),
        'assignments': records, 'routing_mode': 'catalogue',
        'message': '' if records else 'Ask your administrator to assign the school or shop you may request for.'}
