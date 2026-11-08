"""One database-backed code allocator shared by configuration APIs."""

import re
from collections.abc import Mapping

from django.apps import apps
from django.db import transaction


CODE_MODELS = {
    "school": ("departments.School", "SCH"),
    "department": ("departments.Department", "DEP"),
    "costcenter": ("departments.CostCenter", "CC"),
    "budgetline": ("configuration.BudgetLine", "BL"),
    "procurement": ("configuration.ProcurementRule", "POL"),
    "category": ("catalogue.CatalogueCategory", "CAT"),
    "item": ("catalogue.CatalogueItem", "ITM"),
    "route": ("configuration.WorkflowRoute", "WF"),
    "period": ("configuration.FinancialPeriod", "PER"),
}


def _used_numbers(kind):
    from configuration.models import ConfigurationChange

    model_label, prefix = CODE_MODELS[kind]
    model = apps.get_model(model_label)
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$", re.I)
    codes = list(model.objects.filter(code__istartswith=f"{prefix}-").values_list("code", flat=True))
    codes += list(ConfigurationChange.objects.filter(record__code__istartswith=f"{prefix}-").values_list("record__code", flat=True))
    return {int(match[1]) for code in codes if (match := pattern.match(code or ""))}


def preview_record_code(kind):
    """Read the first available identifier without reserving or changing it."""
    used = _used_numbers(kind)
    number = 1
    while number in used:
        number += 1
    return f"{CODE_MODELS[kind][1]}-{number:04d}"


@transaction.atomic
def reserve_record_code(kind, *, for_proposal=False):
    from configuration.models import RecordCodeSequence

    prefix = CODE_MODELS[kind][1]
    RecordCodeSequence.objects.get_or_create(prefix=prefix)
    counter = RecordCodeSequence.objects.select_for_update().get(prefix=prefix)
    if for_proposal:
        # The caller holds this lock until its proposal has been saved.
        code = preview_record_code(kind)
        counter.value = max(counter.value, int(code.rsplit("-", 1)[1]))
    else:
        counter.value = max({counter.value} | _used_numbers(kind)) + 1
        code = f"{prefix}-{counter.value:04d}"
    counter.save(update_fields=["value"])
    return code


class AutomaticCodeMixin:
    """Generate omitted codes without changing existing or explicit legacy codes."""

    code_kind = None

    def to_internal_value(self, data):
        if isinstance(data, Mapping) and not data.get("code") and self.code_kind:
            data = {
                **data,
                "code": getattr(self.instance, "code", "")
                or reserve_record_code(self.code_kind),
            }
        return super().to_internal_value(data)
