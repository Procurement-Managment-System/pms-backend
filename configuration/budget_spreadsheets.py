"""Read cached monthly budget totals without executing workbook formulas."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from openpyxl.utils.cell import range_boundaries
from rest_framework.exceptions import ValidationError


def number(value):
    if value in (None, ""):
        return Decimal(0)
    try:
        result = Decimal(str(value).replace(",", ""))
        if not result.is_finite() or result < 0:
            raise InvalidOperation
        return result
    except (InvalidOperation, ValueError):
        raise ValidationError({"file": "Check the monthly amounts. Use numbers without negative values or spreadsheet errors."})


def reference_rows(formula, sheet_name, maximum):
    rows = set()
    try:
        tokens = Tokenizer(formula).items
    except TokenizerError:
        raise ValidationError({"file": "A budget calculation could not be read. Check the spreadsheet and save it again."})
    for token in tokens:
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        reference = token.value
        if "!" in reference:
            name, reference = reference.rsplit("!", 1)
            if name.strip("'") != sheet_name:
                raise ValidationError({"file": "This budget links to another sheet. Export its monthly totals as values before uploading."})
        if not re.fullmatch(r"\$?[A-Z]+\$?\d+(?::\$?[A-Z]+\$?\d+)?", reference):
            raise ValidationError({"file": "Use saved monthly totals without external links or named ranges."})
        _, first, _, last = range_boundaries(reference)
        if last > maximum:
            raise ValidationError({"file": "A budget total refers to rows outside the table. Check the document."})
        rows.update(range(first, last + 1))
    return rows


def read_monthly_budget(upload, center_code, allow_unassigned=False):
    """Return disjoint budget sections, preserving their month-by-month source."""
    if not center_code and not allow_unassigned:
        raise ValidationError({"cost_center_code": "Choose the cost centre for this document, then upload it again."})
    upload.seek(0)
    values = load_workbook(upload, data_only=True, read_only=True)
    upload.seek(0)
    formulas = load_workbook(upload, data_only=False, read_only=True)
    result = []
    try:
        for sheet in values:
            if (sheet.max_row or 0) > 2001 or (sheet.max_column or 0) > 100:
                raise ValidationError({"file": "Use sheets with at most 2,000 budget rows and 100 columns."})
            cached = list(sheet.iter_rows(values_only=True))
            raw = list(formulas[sheet.title].iter_rows(values_only=True))
            header = None
            for index, row in enumerate(cached[:25]):
                names = [str(cell or "").strip().casefold() for cell in row]
                months = [(column, cell.date() if isinstance(cell, datetime) else cell)
                          for column, cell in enumerate(row) if isinstance(cell, (date, datetime))]
                label = next((i for i, name in enumerate(names) if name in {"particular", "particulars", "budget line", "item", "description"}), None)
                if label is not None and months:
                    header = index, label, months
                    break
            if header is None:
                # A populated, unrecognised sheet must not disappear from an import.
                if any(any(cell not in (None, "") for cell in row) for row in cached):
                    raise ValidationError({"file": f"Sheet '{sheet.title}' needs a Particular or Budget line heading and dated monthly columns."})
                continue
            header_row, label_column, months = header
            if len(months) > 12 or len({day for _, day in months}) != len(months):
                raise ValidationError({"file": "Include each budget month once per sheet, with at most 12 months."})
            names, references = {}, {}
            for index in range(header_row + 1, len(cached)):
                name = str(cached[index][label_column] or "").strip()
                if not name or name.casefold() in {"weekly", "monthly", "daily", "quantity"}:
                    continue
                from core.procurement_policy import is_payroll
                if is_payroll(name):
                    # A section total can contain payroll even when its own
                    # label does not. Reject before selecting aggregated totals.
                    raise ValidationError({'file': 'Remove salaries and allowances before uploading this budget.'})
                row_number = index + 1
                names[row_number] = name
                refs = set()
                for column, _ in months:
                    formula = raw[index][column]
                    if isinstance(formula, str) and formula.startswith("="):
                        refs.update(reference_rows(formula, sheet.title, len(cached)))
                refs.discard(row_number)
                if refs:
                    references[row_number] = refs
            parents = {}
            for parent, refs in references.items():
                for child in refs & references.keys():
                    if child in parents and parents[child] != parent:
                        raise ValidationError({"file": "Some budget totals overlap. Use separate sections so each amount is counted once."})
                    parents[child] = parent
            leaves = [row for row, refs in references.items() if not refs & references.keys()]
            roots = [row for row in references if row not in parents]
            if references and (not leaves or not roots):
                raise ValidationError({"file": "The budget totals refer back to each other. Check the document."})
            selected = leaves if references else [row for row, name in names.items() if not re.search(r"\b(total|subtotal)\b", name, re.I)]

            def amounts(row):
                amounts = []
                for column, day in months:
                    value = cached[row - 1][column]
                    formula = raw[row - 1][column]
                    if isinstance(formula, str) and formula.startswith("=") and value is None:
                        raise ValidationError({"file": "Open this workbook in Excel, recalculate and save it before uploading. Its saved totals are missing."})
                    amounts.append((day, number(value)))
                return amounts

            # Reconcile the selected sections against the outer totals before importing.
            if references:
                for column_index in range(len(months)):
                    outer = sum((amounts(row)[column_index][1] for row in roots), Decimal(0))
                    inner = sum((amounts(row)[column_index][1] for row in leaves), Decimal(0))
                    if abs(outer - inner) > Decimal("0.02"):
                        raise ValidationError({"file": "The section totals do not match the overall budget. Check the spreadsheet totals before uploading."})
            for row in selected:
                monthly = {day.isoformat(): str(amount) for day, amount in amounts(row)}
                total = sum((Decimal(amount) for amount in monthly.values()), Decimal(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if total == 0:
                    continue
                path, visited, current = [names[row]], {row}, row
                while current in parents:
                    current = parents[current]
                    if current in visited:
                        raise ValidationError({"file": "Check the links between the budget totals."})
                    visited.add(current)
                    path.insert(0, names[current])
                result.append({"cost_center_code": center_code, "name": " / ".join(path), "amount": str(total),
                               "source": {"sheet": sheet.title, "row": row, "monthly_amounts": monthly}})
        if not result:
            raise ValidationError({"file": "No positive budget amounts were found in the dated monthly columns."})
        return result
    finally:
        values.close()
        formulas.close()
        upload.seek(0)
