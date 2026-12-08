"""Read item budgets from the named Budget lines worksheet."""
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

from openpyxl import load_workbook
from rest_framework.exceptions import ValidationError

from .budget_spreadsheets import number


def read_named_budget(upload):
    upload.seek(0)
    workbook = load_workbook(upload, read_only=True, data_only=True)
    try:
        sheet = next((s for s in workbook if s.title.strip().casefold() == 'budget lines'), None)
        if sheet is None:
            return None
        rows = sheet.iter_rows(values_only=True)
        required = {'school', 'department', 'cost centre', 'item name', 'unit of measure',
                    'unit cost', 'maximum annual qty', 'estimated annual amount', 'period start', 'period end'}
        header = None
        for index, row in enumerate(rows, 1):
            names = [str(value or '').strip().casefold() for value in row]
            if required.issubset(names):
                header = {name: i for i, name in enumerate(names)}
                break
            if index >= 25:
                break
        if header is None:
            return None
        result = []
        for row_number, row in enumerate(rows, index + 1):
            if not any(value is not None and value != '' for value in row):
                continue
            def value(key):
                return row[header[key]] if header[key] < len(row) else None
            start, end = value('period start'), value('period end')
            start = start.date() if isinstance(start, datetime) else start
            end = end.date() if isinstance(end, datetime) else end
            if not isinstance(start, date) or not isinstance(end, date) or start > end:
                raise ValidationError({'file': f'Budget lines row {row_number}: check the period dates.'})
            cost, quantity, amount = (number(value(key)) for key in ('unit cost', 'maximum annual qty', 'estimated annual amount'))
            if not cost or not quantity or (cost * quantity).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) != amount:
                raise ValidationError({'file': f'Budget lines row {row_number}: amount must equal unit cost multiplied by quantity.'})
            record = {key: str(value(label) or '').strip() for key, label in (
                ('school', 'school'), ('department', 'department'), ('cost_center_name', 'cost centre'),
                ('item_name', 'item name'), ('unit', 'unit of measure'))}
            if not all(record.values()):
                raise ValidationError({'file': f'Budget lines row {row_number}: school, department, cost centre, item and unit are required.'})
            record['campus'] = str(value('campus') or '').strip() if 'campus' in header else ''
            if 'section' in header:
                record['section'] = str(value('section') or '').strip()
            if 'shared department' in header:
                shared = str(value('shared department') or '').strip().casefold()
                if shared not in ("", "yes", "no", "true", "false", "1", "0"):
                    raise ValidationError({'file': f'Budget lines row {row_number}: use Yes or No for Shared department.'})
                record['shared_department'] = shared in ("yes", "true", "1")
            record.update(unit_cost=str(cost), maximum_quantity=str(quantity), amount=str(amount),
                          start_date=start.isoformat(), end_date=end.isoformat())
            result.append(record)
        if not result or len(result) > 2000:
            raise ValidationError({'file': 'Include between 1 and 2,000 budget lines.'})
        return result
    finally:
        workbook.close()
        upload.seek(0)
