from django.db.models import Q
from django.conf import settings

from shared_auth.grants import REVIEW_PERMISSION, assignable_staff, shop_reviewers
from .models import ReviewerAssignment


def section_ancestors(section, school_id):
    ancestors = []
    while section and section.school_id == school_id and section.pk not in ancestors:
        ancestors.append(section.pk)
        section = section.parent
    return ancestors


def auth_reviewer_assignments():
    """Active reviewer scopes synced from GreenHill Auth.

    A school reviewer is someone with the Reviewer role placed at that school
    (optionally in a department) in Auth. Scopes added by hand in PMS before
    this rule are ignored.
    """
    return ReviewerAssignment.objects.filter(
        is_active=True, assignment_source=ReviewerAssignment.AssignmentSource.AUTH,
    )


def department_reviewer_q(**department_filter):
    """Users who belong to the matching active shared departments.

    A person belongs if they have an active membership of the department
    (a GreenHill Auth placement or one added in PMS), or a System Admin added
    them to the department's reviewer staff. Callers combine this with the
    current Reviewer grant check (``assignable_staff``): reviewers are members
    who are able to review.
    """
    from .models import Department, DepartmentMembership

    departments = Department.objects.filter(
        is_active=True, activation_pending=False, **department_filter,
    )
    members = DepartmentMembership.objects.filter(
        is_active=True, department__in=departments,
    ).values("user_id")
    staff = Department.reviewer_staff.through.objects.filter(
        department__in=departments,
    ).values("user_id")
    return Q(pk__in=members) | Q(pk__in=staff)


def has_department_q():
    """Users attached to any active department (membership or reviewer staff)."""
    from .models import Department, DepartmentMembership

    members = DepartmentMembership.objects.filter(
        is_active=True, department__isnull=False, department__is_active=True,
    ).values("user_id")
    staff = Department.reviewer_staff.through.objects.values("user_id")
    return Q(pk__in=members) | Q(pk__in=staff)


def destination_scope_q(school=None, shop=None):
    """Users whose schools/shops cover this destination, or who have none.

    A user is attached to a school by a membership of it, of its physical
    campus, or by heading it; to a shop by a membership of it.
    """
    from .models import DepartmentMembership, School

    memberships = DepartmentMembership.objects.filter(is_active=True)
    attached = memberships.filter(
        Q(school__isnull=False) | Q(shop__isnull=False) | Q(physical_campus__isnull=False),
    ).values("user_id")
    heads = School.objects.filter(owner__isnull=False).values("owner_id")
    unattached = ~Q(pk__in=attached) & ~Q(pk__in=heads)
    if shop is not None:
        return unattached | Q(pk__in=memberships.filter(shop=shop).values("user_id"))
    if school is not None:
        scope = Q(school=school)
        if school.physical_campus_id:
            scope |= Q(school__isnull=True, physical_campus_id=school.physical_campus_id)
        covered = Q(pk__in=memberships.filter(shop__isnull=True).filter(scope).values("user_id"))
        if school.owner_id:
            covered |= Q(pk=school.owner_id)
        return unattached | covered
    return unattached


def whole_destination_q(school=None, shop=None):
    """Users placed at this school or shop without a department.

    Such a placement (a Deputy Head Teacher's, say) covers every department
    there, whatever departments the person belongs to elsewhere.
    """
    from .models import DepartmentMembership

    memberships = DepartmentMembership.objects.filter(is_active=True, department__isnull=True)
    if shop is not None:
        return Q(pk__in=memberships.filter(shop=shop).values("user_id"))
    if school is not None:
        scope = Q(school=school)
        if school.physical_campus_id:
            scope |= Q(school__isnull=True, physical_campus_id=school.physical_campus_id)
        return Q(pk__in=memberships.filter(shop__isnull=True).filter(scope).values("user_id"))
    return Q(pk__in=[])


def request_department_q(department_id, school=None):
    """Who may review a request that names a department.

    Its head, its members (placed at the request's school or at no one
    school, or on its reviewer staff), people placed at the school without a
    department (they cover all of its departments), and people attached to no
    school, shop or department (they act for all of them). No department:
    everyone.
    """
    from .models import Department, DepartmentMembership

    if department_id is None:
        return Q()
    placements = DepartmentMembership.objects.filter(is_active=True, department_id=department_id, shop__isnull=True)
    if school is not None:
        placements = placements.filter(Q(school=school) | Q(school__isnull=True))
    staff = Department.reviewer_staff.through.objects.filter(department_id=department_id)
    head = Department.objects.filter(pk=department_id, head__isnull=False).values("head_id")
    return (Q(pk__in=placements.values("user_id")) | Q(pk__in=staff.values("user_id")) | Q(pk__in=head)
            | whole_destination_q(school) | (destination_scope_q() & ~has_department_q()))


def task_reviewer_q(department_id, classification, school=None, shop=None):
    """Who may review a catalogue task for this department, request class and destination.

    A general task (no department): reviewers who review this class of request
    (academic, non-academic or shop; ``request_class_staff``) and whose
    schools/shops cover the request. A category task: members of its
    department, whatever the class (they review their own category's items),
    plus those general reviewers when they belong to no department, or are
    placed at the request's school or shop without a department.
    Callers add the current Reviewer grant check.
    """
    from shared_auth.grants import request_class_staff

    scope = destination_scope_q(school, shop) & Q(
        pk__in=request_class_staff(REVIEW_PERMISSION, classification).values("pk"),
    )
    if department_id is None:
        return scope
    whole = ~has_department_q() | whole_destination_q(school, shop)
    return department_reviewer_q(pk=department_id) | (scope & whole)


def department_reviewers(**department_filter):
    """Active staff with a current Reviewer grant for the matching departments."""
    return assignable_staff(REVIEW_PERMISSION).filter(department_reviewer_q(**department_filter))


def reviewer_scopes(user):
    """``user``'s Auth-synced reviewer scopes; none without a current Reviewer grant."""
    if not user or not user.pk or not user.is_active:
        return ReviewerAssignment.objects.none()
    if not assignable_staff(REVIEW_PERMISSION).filter(pk=user.pk).exists():
        return ReviewerAssignment.objects.none()
    return auth_reviewer_assignments().filter(user=user)


def reviewer_assignments_for_request(requisition):
    ancestors = section_ancestors(requisition.section, requisition.school_id)
    assignments = auth_reviewer_assignments().filter(user__is_active=True)
    if settings.PMS_SSO_ENABLED:
        assignments = assignments.filter(
            user_id__in=assignable_staff(REVIEW_PERMISSION).values("pk"),
        )
    return assignments.filter(
        Q(department__isnull=True) | Q(department_id=requisition.department_id),
        Q(school__isnull=True) | Q(school_id=requisition.school_id),
        Q(section__isnull=True) | Q(section_id__in=ancestors),
    ).exclude(user_id=requisition.requester_id)


def organisational_reviewers(requisition):
    from core.read_cache import remember

    return list(remember(
        ("organisational-reviewers", requisition.pk, requisition.department_id, requisition.shop_id),
        lambda: _organisational_reviewers(requisition),
    ))


def _organisational_reviewers(requisition):
    if requisition.shop_id:
        from requisitions.services import shop_budget_holders

        reviewers = shop_reviewers(requisition.shop).exclude(pk=requisition.requester_id)
        holders = list(shop_budget_holders().exclude(pk=requisition.requester_id).values_list("pk", flat=True)[:2])
        if len(holders) == 1:
            reviewers = reviewers.exclude(pk=holders[0])
        return list(reviewers)
    department = requisition.department
    if department is None or not department.is_active or department.activation_pending:
        return []
    reviewers = {
        assignment.user_id: assignment.user
        for assignment in reviewer_assignments_for_request(requisition).select_related("user")
    }
    head = department.head
    if head and head.is_active and head.pk != requisition.requester_id:
        reviewers[head.pk] = head
    return list(reviewers.values())
