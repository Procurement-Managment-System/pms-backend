"""Prepare a deduplicated upload without publishing or changing saved records."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from rest_framework.exceptions import ValidationError

from catalogue.identity import name_key
from catalogue.workbook_import import read_workbook


class Command(BaseCommand):
    help = 'Prepare one row per catalogue item, keeping category and school-type links.'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('source', type=Path)
        parser.add_argument('--output', required=True, type=Path)
        parser.add_argument('--report', required=True, type=Path)

    def handle(self, *args, **options):
        source, output, report = (options[key] for key in ('source', 'output', 'report'))
        if len({path.resolve() for path in (source, output, report)}) != 3:
            raise CommandError('Use different paths for source, output and report.')
        if output.exists() or report.exists():
            raise CommandError('Choose new output paths; existing files are kept.')
        try:
            contents = source.read_bytes()
            rows, notes = read_workbook(SimpleUploadedFile(source.name, contents))
        except (OSError, ValidationError) as exc:
            raise CommandError(str(exc)) from exc
        # A canonical spelling per category, without fuzzy merging of different
        # specifications, departments, sizes or packaging.
        categories = {}
        for row in rows:
            row['categories'] = list(dict.fromkeys(
                categories.setdefault(name_key(name), name) for name in row['categories']))
            row['category'] = row['categories'][0]
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Catalogue'
        sheet.append(['Category', 'Item', 'Unit', 'Type', 'Categories', 'School types', 'Description', 'Code'])
        for row in sorted(rows, key=lambda item: (name_key(item['category']), name_key(item['name']))):
            sheet.append([row['category'], row['name'], row['unit'], row['type'],
                          ' | '.join(row['categories']), ','.join(row['school_types']),
                          row.get('description', ''), row.get('code', '')])
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='26334D')
        for column, width in zip('ABCDEFGH', (38, 55, 20, 15, 55, 28, 65, 20)):
            sheet.column_dimensions[column].width = width
        for cells in sheet.iter_rows(min_row=2):
            for cell in cells:
                cell.alignment = Alignment(vertical='top', wrap_text=True)
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        summary = {
            'source': source.name, 'source_sha256': sha256(contents).hexdigest(),
            'items': len(rows), 'categories': len(categories),
            'missing_or_conflicting_units': sum(not row['unit'] for row in rows),
            'unit_conflicts': [row['name'] for row in rows if row.get('unit_conflict')],
            'school_types': dict(Counter(','.join(row['school_types']) or 'shared' for row in rows)),
            'notes': notes,
            'publication': 'Not published. Review types and units, then upload for Finance approval.',
            'database_changes': False,
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        report.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(output)
        report.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf-8')
        self.stdout.write(self.style.SUCCESS(f"Prepared {len(rows)} items and {len(categories)} categories. No database records changed."))
