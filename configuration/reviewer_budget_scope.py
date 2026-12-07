from django.db.models import Q

from departments.models import Section
from departments.reviewers import section_ancestors


def reviewer_budget_scope(assignments):
    scope = Q(pk__in=[])
    sections_by_school = {}
    for assignment in assignments:
        query = Q(line__allocation__cost_center__department__is_active=True)
        if assignment.department_id:
            query &= Q(line__allocation__cost_center__department_id=assignment.department_id)
        if assignment.school_id:
            query &= Q(school_id=assignment.school_id)
        if assignment.section_id:
            if assignment.school_id not in sections_by_school:
                sections_by_school[assignment.school_id] = {
                    section.pk: section_ancestors(section, assignment.school_id)
                    for section in Section.objects.filter(school_id=assignment.school_id)
                }
            section_ids = [
                pk for pk, ancestors in sections_by_school[assignment.school_id].items()
                if assignment.section_id in ancestors
            ]
            query &= Q(section_id__in=section_ids)
        scope |= query
    return scope
