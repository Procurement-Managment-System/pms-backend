"""Validation and publication of item-level limits from reviewed budget rows."""
from decimal import Decimal
from datetime import date, datetime

from django.core.exceptions import ValidationError as ModelValidationError
from rest_framework import serializers

from catalogue.models import CatalogueCategory, CatalogueItem
from departments.models import School, Section
from .models import BudgetAllocation, BudgetItem, BudgetLine


class CachedSlugRelatedField(serializers.SlugRelatedField):
    def to_internal_value(self, data):
        cache = self.context.get("budget_lookups")
        if cache is None:
            return super().to_internal_value(data)
        try:
            return cache[self.field_name][str(data)]
        except KeyError:
            self.fail("does_not_exist", slug_name=self.slug_field, value=data)


def budget_lookups(rows):
    """Load each referenced active record once for a batch of budget lines."""
    def codes(field):
        return {str(row[field]) for row in rows if isinstance(row, dict) and row.get(field)}
    return {
        "item_code": {obj.code: obj for obj in CatalogueItem.objects.filter(code__in=codes("item_code"), is_active=True, review_status="Approved")},
        "category_code": {obj.code: obj for obj in CatalogueCategory.objects.filter(code__in=codes("category_code"), is_active=True)},
        "school_code": {obj.code: obj for obj in School.objects.filter(code__in=codes("school_code"), is_active=True)},
    }


class ItemBudgetInput(serializers.Serializer):
    item_code = CachedSlugRelatedField(slug_field="code", queryset=CatalogueItem.objects.filter(is_active=True, review_status="Approved"), source="catalogue_item")
    category_code = CachedSlugRelatedField(slug_field="code", queryset=CatalogueCategory.objects.filter(is_active=True), source="category")
    school_code = CachedSlugRelatedField(slug_field="code", queryset=School.objects.filter(is_active=True), source="school")
    section_id = serializers.PrimaryKeyRelatedField(source="section", queryset=Section.objects.all(), required=False, allow_null=True)
    shared_department = serializers.BooleanField(required=False, default=False)
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    unit_cost = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    maximum_quantity = serializers.DecimalField(max_digits=16, decimal_places=3, min_value=Decimal("0.001"))
    unit = serializers.CharField(max_length=50, required=False)


def item_fields(row, lookups=None):
    """Aggregate budgets need no item; partial item records must be corrected."""
    keys = set(ItemBudgetInput().fields)
    if not any(row.get(key) not in (None, "", False) for key in keys):
        return {}
    values = dict(row)
    for key in ("start_date", "end_date"):
        value = values.get(key)
        if isinstance(value, datetime):
            value = value.date()
        if isinstance(value, date):
            values[key] = value.isoformat()
    for key in ("unit_cost", "maximum_quantity"):
        if values.get(key) is not None:
            values[key] = str(values[key]).replace(",", "").strip()
    form = ItemBudgetInput(data=values, context={"budget_lookups": lookups} if lookups is not None else {})
    form.is_valid(raise_exception=True)
    values = form.validated_data
    unit = values.get("unit") or values["catalogue_item"].unit
    if not unit:
        raise serializers.ValidationError("Enter the item's unit.")
    if values["catalogue_item"].unit and unit != values["catalogue_item"].unit:
        raise serializers.ValidationError("Use the catalogue item's unit.")
    return {"item_code": values["catalogue_item"].code, "category_code": values["category"].code,
            "school_code": values["school"].code, "unit": unit,
            **({"section_id": values["section"].pk, "section_name": values["section"].name} if values.get("section") else {}),
            **({"shared_department": True} if values["shared_department"] else {}),
            "start_date": values["start_date"].isoformat(), "end_date": values["end_date"].isoformat(),
            "unit_cost": str(values["unit_cost"]), "maximum_quantity": str(values["maximum_quantity"])}


def build_item(row, line, lookups=None):
    form = ItemBudgetInput(data=row, context={"budget_lookups": lookups} if lookups is not None else {})
    form.is_valid(raise_exception=True)
    item = BudgetItem(line=line, amount=row["amount"], **form.validated_data)
    item.amount = Decimal(item.amount)
    return item


def validate_item_rows(rows, year, school=None):
    seen = []
    lookups = budget_lookups(rows)
    from departments.models import CostCenter
    centers = {c.pk: c for c in CostCenter.objects.filter(pk__in={r["cost_center"] for r in rows if r.get("item_code")}).select_related("department")}
    from collections import defaultdict
    from catalogue.availability import items_for, categories_for
    from departments.models import Department
    departments = {c.department_id for c in centers.values()}
    campuses = {d.pk: {school.pk for school in d.campuses.all()} for d in Department.objects.filter(pk__in=departments).prefetch_related("campuses")}
    item_ids = {item.pk for item in lookups["item_code"].values()}
    pairs = {(lookups["school_code"][r["school_code"]].pk, centers[r["cost_center"]].department_id)
             for r in rows if r.get("item_code") and r.get("school_code") in lookups["school_code"]}
    availability = {pair: (set(items_for(CatalogueItem.objects.filter(pk__in=item_ids, is_active=True, review_status="Approved"), [pair]).values_list("pk", flat=True)),
                           set(categories_for([pair]).values_list("pk", flat=True))) for pair in pairs}
    item_categories = set(CatalogueItem.categories.through.objects.filter(catalogueitem_id__in=item_ids).values_list("catalogueitem_id", "cataloguecategory_id"))
    overlaps = defaultdict(list)
    for department_id, school_id, section_id, item_id, start, end, shared in BudgetItem.objects.filter(line__allocation__financial_year=year, line__allocation__cost_center__department_id__in=departments, catalogue_item_id__in=item_ids).values_list("line__allocation__cost_center__department_id", "school_id", "section_id", "catalogue_item_id", "start_date", "end_date", "shared_department"):
        overlaps[(department_id, None if shared else school_id, section_id, item_id)].append((start, end))
    cache = {"campuses": campuses, "availability": availability, "item_categories": item_categories, "overlaps": overlaps}
    for row in rows:
        if not row.get("item_code"):
            continue
        center = centers[row["cost_center"]]
        # Unsaved parents let model validation run before submitting for review.
        allocation = BudgetAllocation(cost_center=center, financial_year=year, amount=Decimal(row["amount"]))
        line = BudgetLine(allocation=allocation, name=row["name"], amount=Decimal(row["amount"]))
        item = build_item(row, line, lookups)
        if school and item.school_id != school.pk:
            raise serializers.ValidationError("Use the selected school for each item.")
        item._budget_validation_cache = cache
        try:
            item.clean()
        except ModelValidationError as exc:
            raise serializers.ValidationError(exc.messages)
        key = (center.department_id, None if item.shared_department else item.school_id, item.section_id, item.catalogue_item_id)
        for previous, start, end in seen:
            if previous == key and start <= item.end_date and end >= item.start_date:
                raise serializers.ValidationError("An item has overlapping budget dates.")
        seen.append((key, item.start_date, item.end_date))


def publish_item(row, line):
    if row.get("item_code"):
        item = build_item(row, line)
        item.full_clean()
        item.save()
