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


@transaction.atomic
def reserve_record_code(kind, *, for_proposal=False):
    # Proposal callers hold this lock until the proposal is saved in the same
    # transaction. Use saved records as their sequence; cancelled form previews
    # and rejected, unsaved identifiers must not consume proposal numbers.
    from configuration.models import ConfigurationChange, RecordCodeSequence

    model_label, prefix = CODE_MODELS[kind]
    model = apps.get_model(model_label)
    RecordCodeSequence.objects.get_or_create(prefix=prefix)
    counter = RecordCodeSequence.objects.select_for_update().get(prefix=prefix)
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$", re.I)
    codes = list(
        model.objects.filter(code__istartswith=f"{prefix}-")
        .values_list("code", flat=True)
    )
    codes += list(
        ConfigurationChange.objects.filter(record__code__istartswith=f"{prefix}-")
        .values_list("record__code", flat=True)
    )
    highest = max(
        [0 if for_proposal else counter.value]
        + [int(match[1]) for code in codes if (match := pattern.match(code or ""))]
    )
    counter.value = highest + 1
    counter.save(update_fields=["value"])
    return f"{prefix}-{counter.value:04d}"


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
