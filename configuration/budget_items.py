"""Validation and publication of item-level limits from reviewed budget rows."""
from decimal import Decimal
from datetime import date, datetime

from django.core.exceptions import ValidationError as ModelValidationError
from rest_framework import serializers

from catalogue.models import CatalogueCategory, CatalogueItem
from departments.models import School
from .models import BudgetAllocation, BudgetItem, BudgetLine


class ItemBudgetInput(serializers.Serializer):
    item_code = serializers.SlugRelatedField(slug_field="code", queryset=CatalogueItem.objects.filter(is_active=True, review_status="Approved"), source="catalogue_item")
    category_code = serializers.SlugRelatedField(slug_field="code", queryset=CatalogueCategory.objects.filter(is_active=True), source="category")
    school_code = serializers.SlugRelatedField(slug_field="code", queryset=School.objects.filter(is_active=True), source="school")
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    unit_cost = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    maximum_quantity = serializers.DecimalField(max_digits=16, decimal_places=3, min_value=Decimal("0.001"))
    unit = serializers.CharField(max_length=50, required=False)


def item_fields(row):
    """Aggregate budgets need no item; partial item records must be corrected."""
    keys = set(ItemBudgetInput().fields)
    if not any(row.get(key) not in (None, "") for key in keys):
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
    form = ItemBudgetInput(data=values)
    form.is_valid(raise_exception=True)
    values = form.validated_data
    unit = values.get("unit") or values["catalogue_item"].unit
    if not unit:
        raise serializers.ValidationError("Enter the item's unit.")
    if values["catalogue_item"].unit and unit != values["catalogue_item"].unit:
        raise serializers.ValidationError("Use the catalogue item's unit.")
    return {"item_code": values["catalogue_item"].code, "category_code": values["category"].code,
            "school_code": values["school"].code, "unit": unit,
            "start_date": values["start_date"].isoformat(), "end_date": values["end_date"].isoformat(),
            "unit_cost": str(values["unit_cost"]), "maximum_quantity": str(values["maximum_quantity"])}


def build_item(row, line):
    form = ItemBudgetInput(data=row)
    form.is_valid(raise_exception=True)
    item = BudgetItem(line=line, amount=row["amount"], **form.validated_data)
    item.amount = Decimal(item.amount)
    return item


def validate_item_rows(rows, year, school=None):
    seen = []
    for row in rows:
        if not row.get("item_code"):
            continue
        from departments.models import CostCenter
        center = CostCenter.objects.select_related("department").get(pk=row["cost_center"])
        # Unsaved parents let model validation run before submitting for review.
        allocation = BudgetAllocation(cost_center=center, financial_year=year, amount=Decimal(row["amount"]))
        line = BudgetLine(allocation=allocation, name=row["name"], amount=Decimal(row["amount"]))
        item = build_item(row, line)
        if school and item.school_id != school.pk:
            raise serializers.ValidationError("Use the selected school for each item.")
        try:
            item.clean()
        except ModelValidationError as exc:
            raise serializers.ValidationError(exc.messages)
        key = (center.department_id, item.school_id, item.catalogue_item_id)
        for previous, start, end in seen:
            if previous == key and start <= item.end_date and end >= item.start_date:
                raise serializers.ValidationError("An item has overlapping budget dates.")
        seen.append((key, item.start_date, item.end_date))


def publish_item(row, line):
    if row.get("item_code"):
        item = build_item(row, line)
        item.full_clean()
        item.save()
