from departments.models import Department

from .models import CatalogueItem, ReviewerCategory


def create_test_reviewer_category():
    department = Department.objects.create(
        name="Catalogue test reviewers",
        code="CAT-REVIEW",
    )
    return ReviewerCategory.objects.create(
        name="Catalogue test category",
        department=department,
    )


def route_test_rows(rows, reviewer_category):
    """Give valid submission fixtures the routing data required by PMS."""
    routed_rows = []
    for row in rows:
        routed = dict(row)
        if not routed.get("name"):
            routed_rows.append(routed)
            continue

        target = (
            CatalogueItem.objects.filter(pk=routed.get("item_id"))
            .only("procurement_class", "reviewer_category")
            .first()
            if routed.get("item_id")
            else None
        )
        if not routed.get("classification_depends_on_use") and not routed.get("procurement_class"):
            routed["procurement_class"] = (
                (target.procurement_class if target else "") or "academic"
            )
        if not routed.get("reviewer_category"):
            routed["reviewer_category"] = (
                (target.reviewer_category_id if target else None) or reviewer_category.pk
            )
        routed_rows.append(routed)
    return routed_rows
