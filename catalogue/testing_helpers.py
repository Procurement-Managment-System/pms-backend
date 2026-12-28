from departments.models import Department

from .models import ReviewerCategory


def create_test_reviewer_category():
    department = Department.objects.create(
        name="Catalogue test reviewers",
        code="CAT-REVIEW",
    )
    return ReviewerCategory.objects.create(
        name="Catalogue test category",
        department=department,
    )


def route_test_rows(rows, reviewer_category=None):
    """Submission fixtures as they are: items no longer carry routing data."""
    return [dict(row) for row in rows]
