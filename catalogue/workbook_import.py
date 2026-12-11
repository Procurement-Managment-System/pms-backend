"""Read flat catalogue tables and explicitly styled school catalogue outlines."""
import re
from zipfile import ZipFile, BadZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.exceptions import ValidationError
from .units import normalize_unit, recognized_unit
from .identity import clean_name, name_key, is_context_heading
from core.procurement_policy import is_payroll
from .school_types import SOURCE_TYPES, merge_school_types, validate_school_types


def read_workbook(upload):
    report = []
    rows = []
    aliases = {'category name': 'category', 'item': 'name', 'item name': 'name',
               'item type': 'type', 'item code': 'code',
               'unit measure': 'unit', 'unit of measure': 'unit', 'uom': 'unit',
               'procurement classification': 'procurement_class',
               'classification depends on use': 'classification_depends_on_use',
               'depends on use': 'classification_depends_on_use',
               'reviewer category': 'reviewer_category'}
    clean = lambda value: re.sub(r'\s+', ' ', str(value or '')).strip()
    try:
        if not upload.size or upload.size > 10 * 1024 * 1024:
            raise ValidationError({'file': 'Choose an Excel file smaller than 10 MB.'})
        with ZipFile(upload) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 40 * 1024 * 1024:
                raise ValidationError({'file': 'The document is too large when unpacked.'})
        upload.seek(0)
        workbook = load_workbook(upload, read_only=True, data_only=True)
        try:
            if len(workbook.worksheets) > 50:
                raise ValidationError({'file': 'Use at most 50 worksheets.'})
            total_rows = 0
            review_catalogue = {'items', 'item schools', 'source review'}.issubset(
                {sheet.title.strip().casefold() for sheet in workbook.worksheets}
            )
            unresolved_school_access = 0
            for sheet in workbook.worksheets:
                if review_catalogue and sheet.title.strip().casefold() != 'items':
                    report.append(f'{sheet.title}: supporting review sheet skipped.')
                    continue
                total_rows += sheet.max_row or 0
                if total_rows > 50000:
                    raise ValidationError({'file': 'Use at most 50,000 worksheet rows, including formatted blank rows.'})
                if (sheet.max_row or 0) > 20000 or (sheet.max_column or 0) > 32:
                    raise ValidationError({'file': f'{sheet.title}: worksheet exceeds the import limits.'})
                cells = list(sheet.iter_rows())
                populated = [(index + 1, row) for index, row in enumerate(cells)
                             if any(clean(cell.value) for cell in row)]
                if not populated:
                    report.append(f'{sheet.title}: empty sheet skipped.')
                    continue
                if 'account code' in sheet.title.casefold():
                    report.append(f'{sheet.title}: account-code reference sheet skipped.')
                    continue
                header = None
                for number, row in populated[:30]:
                    names = [aliases.get(clean(c.value).lower(), clean(c.value).lower()) for c in row]
                    if 'category' in names and 'name' in names:
                        header = (number, names)
                        break
                before = len(rows)
                if header:
                    for number, row in populated:
                        if number <= header[0]:
                            continue
                        values = [clean(c.value) for c in row]
                        if [aliases.get(v.lower(), v.lower()) for v in values] == header[1]:
                            continue
                        entry = dict(zip(header[1], values))
                        applicability = entry.pop('school applicability', '').strip()
                        if applicability:
                            if applicability.casefold() == 'confirm school access':
                                unresolved_school_access += 1
                                continue
                            if applicability.casefold() == 'all schools':
                                entry['school_types'] = []
                            else:
                                entry['school_types'] = validate_school_types(
                                    [value.strip().casefold() for value in applicability.split(',') if value.strip()]
                                )
                        rows.append(entry)
                else:
                    category = None
                    headings = []
                    skipped = 0
                    excluded_level = None
                    last_letter = None
                    payroll_skipped = 0
                    operation = None
                    operation_unit = ''
                    measure_column = None
                    for _, header_row in populated[:30]:
                        for column, cell in enumerate(header_row):
                            if clean(cell.value).casefold() in {'unit measure', 'unit of measure', 'uom'}:
                                measure_column = column
                    for number, row in populated:
                        values = [clean(c.value) for c in row]
                        name = values[1] if len(values) > 1 else ''
                        if name.casefold() in {'particular', 'particulars', 'item', 'item name'}:
                            skipped += 1
                            continue
                        if not name or re.match(r'^(grand\s+)?(sub\s*)?total\b', name, re.I):
                            skipped += 1
                            continue
                        marker = bool(re.fullmatch(r'(?:\d+|[a-z]+)[).]*', values[0], re.I))
                        bold = bool(row[1].font and row[1].font.bold)
                        if name.casefold() == 'peeling' and bold:
                            # These children request a preparation service, not
                            # another purchase of the vegetable with the same name.
                            category, operation = 'Peeling', 'Peeling'
                            operation_unit = normalize_unit(values[2]) if len(values) > 2 and values[2].casefold() in {'personnel', 'person', 'people'} else ''
                            headings = headings[:2] + ['Peeling']
                            skipped += 1
                            continue
                        level = (0 if re.match(r'^\d', values[0]) else
                                 2 if re.fullmatch(r'[ivx]+[).]*', values[0], re.I) else 1) if marker else 3
                        if marker:
                            letter = values[0].rstrip(').').casefold()
                            if level == 0:
                                last_letter = None
                            elif len(letter) == 1 and (level == 1 or last_letter and ord(letter) == ord(last_letter) + 1):
                                level = 1
                                last_letter = letter
                        unit = (normalize_unit(values[measure_column])
                                if measure_column is not None and measure_column < len(values)
                                else next((recognized_unit(value) for value in values[2:4]
                                           if recognized_unit(value)), ''))
                        # A source quantity/frequency is not an item unit.
                        if unit.replace('.', '', 1).isdigit():
                            unit = ''
                        # A bold item with a quantity/unit is still an item.
                        has_quantity = any(isinstance(c.value, (int, float)) for c in row[2:])
                        heading = (bold and not has_quantity and not unit) or marker
                        if excluded_level is not None:
                            if (heading or bold) and level <= excluded_level:
                                excluded_level = None
                            else:
                                skipped += 1
                                payroll_skipped += 1
                                continue
                        if is_payroll(name):
                            if heading or bold:
                                excluded_level = level
                            skipped += 1
                            payroll_skipped += 1
                            continue
                        if heading:
                            skipped += 1
                            if marker and re.match(r'^\d', values[0]):
                                headings = [name]
                            elif marker:
                                headings = headings[:1] + [name]
                            else:
                                headings = headings[:2] + [name]
                            # Frequency labels describe a section, not an item category.
                            if not is_context_heading(name):
                                operation = None
                                category = clean_name(name)[:100]
                            continue
                        if not category:
                            skipped += 1
                            continue
                        details = [f'Source: {sheet.title}, row {number}.',
                                   'Section: ' + ' > '.join(headings) + '.']
                        rows.append({'category': category, 'name': f'{operation}: {clean_name(name)}' if operation else clean_name(name),
                                     'type': 'services' if operation else 'goods', 'unit': unit or (operation_unit if operation else ''),
                                     'school_types': [SOURCE_TYPES[sheet.title.strip().casefold()]] if sheet.title.strip().casefold() in SOURCE_TYPES else [],
                                     'description': ' '.join(details), 'code': ''})
                    report.append(f'{sheet.title}: {len(rows) - before} item rows; {skipped} heading, summary or unnamed rows skipped.')
                    if payroll_skipped:
                        report.append(f'{sheet.title}: {payroll_skipped} payroll entries and headings excluded.')
                if len(rows) > 10000:
                    raise ValidationError({'file': 'Use at most 10,000 source item rows.'})
        finally:
            workbook.close()
        if unresolved_school_access:
            report.append(f'{unresolved_school_access} items marked Confirm school access were skipped. Confirm their school applicability in the workbook and upload them separately.')
        if review_catalogue:
            category_types = {}
            for row in rows:
                kind = str(row.get('type') or 'goods').strip().casefold()
                kind = {'good': 'goods', 'service': 'services'}.get(kind, kind)
                category_types.setdefault(clean(row.get('category')).casefold(), set()).add(kind)
            mixed = {key for key, kinds in category_types.items() if len(kinds) > 1}
            for row in rows:
                category = clean(row.get('category'))
                if category.casefold() in mixed:
                    kind = str(row.get('type') or 'goods').strip().casefold()
                    suffix = 'Services' if kind in ('service', 'services') else 'Goods'
                    row['category'] = f'{category} ({suffix})'
            if mixed:
                report.append(f'{len(mixed)} mixed goods/services categories were separated by type; review the resulting category names.')
        # Catalogue names are globally unique. Retain every source context when a
        # workbook lists the same item in multiple school budgets.
        unique = {}
        duplicates = 0
        scope_cache = {}
        for row in rows:
            if is_payroll(row.get('name'), row.get('category')):
                report.append(f"Excluded payroll entry: {row.get('name') or row.get('category')}.")
                continue
            row['name'] = clean_name(row.get('name'))
            row['type'] = str(row.get('type') or 'goods').strip().lower()
            row['category'] = clean_name(row.get('category'))
            if isinstance(row.get('categories'), str):
                row['categories'] = [clean_name(name) for name in row['categories'].split('|') if clean_name(name)]
            if isinstance(row.get('school types'), str):
                row['school_types'] = [value.strip().casefold() for value in row['school types'].split(',') if value.strip()]
            row['school_types'] = validate_school_types(row.get('school_types', []))
            if row.get('school') or row.get('department'):
                from .availability import availability_from_columns, validate_availability
                scope_key = (row.get('school', ''), row.get('department', ''))
                if scope_key not in scope_cache:
                    scope_cache[scope_key] = validate_availability(availability_from_columns(row))
                row['availability'] = scope_cache[scope_key]
            key = name_key(row.get('name'))
            row['unit'] = normalize_unit(row.get('unit', ''))
            key = key or 'category:' + clean(row.get('category')).casefold()
            if key not in unique:
                unique[key] = row
                row['categories'] = list(dict.fromkeys([row.get('category', '')] + row.get('categories', [])))
            else:
                duplicates += 1
                current = unique[key]
                current['school_types'] = merge_school_types(current['school_types'], row['school_types'])
                if current.get('unit') and row['unit'] and current['unit'] != row['unit']:
                    report.append(f"{row['name']}: conflicting units ({current['unit']}, {row['unit']}); check packaging.")
                    current['unit_conflict'] = True
                    current['unit'] = ''
                elif not current.get('unit_conflict'):
                    current['unit'] = current.get('unit') or row['unit']
                if (row.get('type', 'goods') or 'goods') != (current.get('type', 'goods') or 'goods'):
                    raise ValidationError({'file': f"{row.get('name')}: repeated items must have the same goods/services type."})
                if row.get('code') and current.get('code') and row['code'].casefold() != current['code'].casefold():
                    raise ValidationError({'file': f"{row.get('name')}: repeated items have conflicting codes."})
                current['code'] = current.get('code') or row.get('code', '')
                if current.get('availability') and row.get('availability'):
                    current['availability'] = list({(entry['school'], entry.get('department')): entry
                        for entry in current['availability'] + row['availability']}.values())
                elif 'availability' in current or 'availability' in row:
                    current['availability'] = []
                for category in [row.get('category', '')] + row.get('categories', []):
                    if category.casefold() not in {name.casefold() for name in current['categories']}:
                        current['categories'].append(category)
                context = f"Also listed under {row.get('category', '')}. {row.get('description', '')}"
                current['description'] = (current.get('description', '') + '\n' + context).strip()
        if duplicates:
            report.append(f'{duplicates} repeated item names combined into shared items linked to every listed category. Source sections are retained in descriptions. Review these assignments.')
        report.append('Salaries, allowances and payroll benefits are excluded.')
        report.append('Review item types: unlabelled outline entries default to goods. Change service entries before sending to Finance. No quantities or prices are imported.')
        if not unique:
            raise ValidationError({'file': 'No catalogue items found. Include Category and Item columns, or section headings followed by items in column B.'})
        return list(unique.values()), report
    except (BadZipFile, ValueError, KeyError, OSError, ParseError, InvalidFileException) as exc:
        raise ValidationError({'file': 'The Excel document could not be read. Save it as .xlsx and try again.'}) from exc
    finally:
        upload.seek(0)
