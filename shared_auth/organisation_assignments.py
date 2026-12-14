"""Synchronize GreenHill Auth's PMS placements into local PMS memberships.

Auth is authoritative for these assignments for linked SSO accounts. Names are
used only as a strict cross-system match; unresolved or out-of-scope records
are skipped and logged rather than guessed.
"""

import logging

from django.db import transaction

from departments.models import (
    AuthDepartmentLink,
    Department,
    DepartmentMembership,
    ReviewerAssignment,
    School,
)
from .grants import REVIEW_PERMISSION, assignment_permissions

logger = logging.getLogger(__name__)


def _key(value):
    return value.strip().casefold() if isinstance(value, str) else ""


def _unique_named(queryset, name):
    wanted = _key(name)
    matches = [item for item in queryset if _key(item.name) == wanted]
    return matches[0] if len(matches) == 1 else None


@transaction.atomic
def clear_auth_organisation_assignments(user):
    """Deactivate Auth-managed scope after Auth access has been removed."""
    # DepartmentMembership's default ordering joins its nullable department
    # FK. Clear that ordering before locking; PostgreSQL cannot FOR UPDATE the
    # nullable side of the resulting outer join.
    assignments = DepartmentMembership.objects.filter(
        user=user,
        assignment_source=DepartmentMembership.AssignmentSource.AUTH,
        is_active=True,
    ).order_by().select_for_update()
    for membership in assignments:
        membership.is_active = False
        membership.is_primary = False
        membership.save(update_fields=["is_active", "is_primary"])
    ReviewerAssignment.objects.filter(
        user=user,
        assignment_source=ReviewerAssignment.AssignmentSource.AUTH,
        is_active=True,
    ).update(is_active=False)


@transaction.atomic
def sync_auth_organisation_assignments(user, claims):
    """Apply the PMS-specific Auth placement snapshot to one linked PMS user.

    A missing claim is treated as an older Auth response and leaves assignments
    alone. An explicit empty list means Auth removed all PMS placements and
    deactivates the assignments previously synchronized from Auth.
    """
    all_assignments = claims.get("organization_assignments")
    if not isinstance(all_assignments, dict) or "PMS" not in all_assignments:
        return False
    assignments = all_assignments["PMS"]
    if not isinstance(assignments, list):
        logger.warning("Ignoring malformed PMS organization assignments for user %s", user.pk)
        return False

    schools = list(School.objects.filter(is_active=True, activation_pending=False))
    departments = list(Department.objects.filter(
        is_active=True, activation_pending=False,
    ).prefetch_related("campuses"))
    auth_department_links = {
        (link.auth_id, link.school_id): link
        for link in AuthDepartmentLink.objects.select_related("department")
    }
    desired = {}
    desired_reviewer_scopes = set()
    can_review = REVIEW_PERMISSION in assignment_permissions(claims)
    for row in assignments:
        if not isinstance(row, dict):
            logger.warning("Ignoring malformed Auth organization assignment for user %s", user.pk)
            continue

        school_name = row.get("school")
        department_name = row.get("department")
        school_source_id = row.get("school_id")
        department_source_id = row.get("department_id")
        if not school_name and not department_name:
            # Campus-only placement has no direct requester/reviewer scope in PMS.
            continue

        school = next(
            (item for item in schools if item.auth_id == school_source_id), None,
        ) if isinstance(school_source_id, int) and not isinstance(school_source_id, bool) else None
        if school is None and school_name:
            named_school = _unique_named(schools, school_name)
            if named_school and named_school.auth_id in (None, school_source_id):
                school = named_school

        department_link = auth_department_links.get((department_source_id, school.pk)) if (
            isinstance(department_source_id, int)
            and not isinstance(department_source_id, bool)
            and school is not None
        ) else None
        department = (
            department_link.department
            if department_link and department_link.is_active
            else None
        )
        if department is None and department_link is None and department_name:
            department = _unique_named(departments, department_name)
        if (school_name and school is None) or (department_name and department is None):
            logger.warning(
                "Could not uniquely map Auth placement for user %s (school=%r, department=%r)",
                user.pk, school_name, department_name,
            )
            continue

        if school and department:
            configured_schools = list(department.campuses.all())
            if configured_schools:
                valid_pair = any(item.pk == school.pk for item in configured_schools)
            else:
                valid_pair = department.campus == school.name
            if not valid_pair:
                logger.warning(
                    "Auth placement does not match PMS department scope for user %s "
                    "(school=%r, department=%r)",
                    user.pk, school.name, department.name,
                )
                continue

        if can_review and school:
            desired_reviewer_scopes.add((school.pk, department.pk if department else None))

        values = {
            "physical_campus": None,
            "school": school,
            "department": department,
            "section": None,
            "shop": None,
        }
        key = tuple(values[field].pk if values[field] else None for field in (
            "physical_campus", "school", "department", "section", "shop",
        ))
        desired[key] = values

    existing = {
        (item.physical_campus_id, item.school_id, item.department_id,
         item.section_id, item.shop_id): item
        for item in DepartmentMembership.objects.select_for_update().filter(
            user=user, assignment_source=DepartmentMembership.AssignmentSource.AUTH,
        ).order_by("pk")
    }
    active_primary = DepartmentMembership.objects.filter(
        user=user, is_active=True, is_primary=True,
    ).exclude(assignment_source=DepartmentMembership.AssignmentSource.AUTH).exists()
    has_primary = active_primary or any(
        item.is_active and item.is_primary and key in desired
        for key, item in existing.items()
    )

    for key, membership in existing.items():
        if key not in desired and membership.is_active:
            membership.is_active = False
            membership.is_primary = False
            membership.save(update_fields=["is_active", "is_primary"])

    for key, values in desired.items():
        # A manually configured identical membership remains manually managed;
        # Auth removal must not silently revoke that independent assignment.
        manual = DepartmentMembership.objects.filter(
            user=user, assignment_source=DepartmentMembership.AssignmentSource.PMS,
            physical_campus=values["physical_campus"], school=values["school"],
            department=values["department"], section=values["section"], shop=values["shop"],
        ).first()
        if manual and manual.is_active:
            continue
        if manual:
            # Reuse the unique row and let future Auth removals deactivate it.
            manual.assignment_source = DepartmentMembership.AssignmentSource.AUTH
            manual.is_active = True
            manual.is_primary = bool(
                not has_primary and values["school"] and values["department"]
            )
            manual.save(update_fields=["assignment_source", "is_active", "is_primary"])
            has_primary |= manual.is_primary
            existing[key] = manual
            continue

        membership = existing.get(key)
        if membership is None:
            make_primary = bool(
                not has_primary and values["school"] and values["department"]
            )
            DepartmentMembership.objects.create(
                user=user,
                **values,
                is_active=True,
                is_primary=make_primary,
                assignment_source=DepartmentMembership.AssignmentSource.AUTH,
            )
            has_primary |= make_primary
        elif not membership.is_active:
            make_primary = bool(
                not has_primary and values["school"] and values["department"]
            )
            membership.is_active = True
            membership.is_primary = make_primary
            membership.save(update_fields=["is_active", "is_primary"])
            has_primary |= make_primary

    reviewer_existing = {
        (item.school_id, item.department_id): item
        for item in ReviewerAssignment.objects.select_for_update().filter(
            user=user, assignment_source=ReviewerAssignment.AssignmentSource.AUTH,
        ).order_by("pk")
    }
    for key, assignment in reviewer_existing.items():
        if key not in desired_reviewer_scopes and assignment.is_active:
            assignment.is_active = False
            assignment.save(update_fields=["is_active"])

    for school_id, department_id in desired_reviewer_scopes:
        manual = ReviewerAssignment.objects.filter(
            user=user,
            assignment_source=ReviewerAssignment.AssignmentSource.PMS,
            school_id=school_id,
            section__isnull=True,
            department_id=department_id,
            is_active=True,
        ).first()
        if manual:
            continue
        assignment = reviewer_existing.get((school_id, department_id))
        if assignment is None:
            inactive_manual = ReviewerAssignment.objects.filter(
                user=user,
                assignment_source=ReviewerAssignment.AssignmentSource.PMS,
                school_id=school_id,
                section__isnull=True,
                department_id=department_id,
                is_active=False,
            ).first()
            if inactive_manual:
                inactive_manual.assignment_source = ReviewerAssignment.AssignmentSource.AUTH
                inactive_manual.title = "GreenHill Auth Reviewer"
                inactive_manual.is_active = True
                inactive_manual.save(update_fields=["assignment_source", "title", "is_active"])
            else:
                ReviewerAssignment.objects.create(
                    user=user,
                    title="GreenHill Auth Reviewer",
                    school_id=school_id,
                    department_id=department_id,
                    assignment_source=ReviewerAssignment.AssignmentSource.AUTH,
                    is_active=True,
                )
        elif not assignment.is_active:
            assignment.title = "GreenHill Auth Reviewer"
            assignment.is_active = True
            assignment.save(update_fields=["title", "is_active"])

    return True
