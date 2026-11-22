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
    "invoice": ("invoices.SupplierInvoice", "INV"),
}


def _used_numbers(kind):
    from configuration.models import ConfigurationChange

    model_label, prefix = CODE_MODELS[kind]
    model = apps.get_model(model_label)
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$", re.I)
    field = "number" if kind == "invoice" else "code"
    codes = list(
        model.objects.filter(**{f"{field}__istartswith": f"{prefix}-"}).values_list(
            field, flat=True,
        )
    )
    codes += list(
        ConfigurationChange.objects.filter(
            record__code__istartswith=f"{prefix}-"
        ).values_list("record__code", flat=True)
    )
    if kind == "item":
        Submission = apps.get_model("catalogue", "CatalogueSubmission")
        codes += [
            row.get("code", "")
            for rows in Submission.objects.filter(status="Pending").values_list(
                "rows", flat=True
            )
            for row in rows
        ]
    return {int(match[1]) for code in codes if (match := pattern.match(code or ""))}


def preview_record_code(kind):
    """Read the first available identifier without reserving or changing it."""
    return preview_record_codes(kind, 1)[0]


def preview_record_codes(kind, count, *, excluded=()):
    """Preview a batch without advancing a sequence or reserving identifiers."""
    used = _used_numbers(kind)
    prefix = CODE_MODELS[kind][1]
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$", re.I)
    used.update(int(match[1]) for code in excluded if (match := pattern.match(code or '')))
    codes = []
    if kind == 'department':
        from configuration.models import RecordCodeSequence
        last = RecordCodeSequence.objects.filter(prefix=prefix).values_list('value', flat=True).first() or 0
        number = max({last} | used) + 1
    else:
        number = 1
    while len(codes) < count:
        if number not in used:
            codes.append(f'{prefix}-{number:04d}')
        number += 1
    return codes


@transaction.atomic
def reserve_record_codes(kind, count, *, for_proposal=False):
    """Allocate a batch under one lock without repeatedly reading proposals."""
    from configuration.models import RecordCodeSequence

    if count < 1:
        return []
    prefix = CODE_MODELS[kind][1]
    RecordCodeSequence.objects.get_or_create(prefix=prefix)
    counter = RecordCodeSequence.objects.select_for_update().get(prefix=prefix)
    used = _used_numbers(kind)
    numbers = []
    if for_proposal and kind != 'department':
        number = 1
        while len(numbers) < count:
            if number not in used:
                numbers.append(number)
            number += 1
    else:
        first = max({counter.value} | used) + 1
        numbers = list(range(first, first + count))
    counter.value = max(counter.value, numbers[-1])
    counter.save(update_fields=["value"])
    return [f"{prefix}-{number:04d}" for number in numbers]


def reserve_record_code(kind, *, for_proposal=False):
    return reserve_record_codes(kind, 1, for_proposal=for_proposal)[0]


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
