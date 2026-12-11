from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.core.management import call_command
from openpyxl import Workbook
from openpyxl.styles import Font
from rest_framework.exceptions import ValidationError

from departments.models import School
from .availability import items_for
from .models import CatalogueCategory, CatalogueItem, ItemAvailability
from .services import normalize_rows, extract_rows
from .workbook_import import read_workbook
from .testing_helpers import create_test_reviewer_category, route_test_rows


class CataloguePreparationTests(TestCase):
    def test_item_requires_unit_but_category_only_row_does_not(self):
        with self.assertRaisesMessage(ValidationError, 'provide a unit of measure'):
            normalize_rows([{'category': 'Office', 'name': 'Paper', 'unit': ''}])
        rows = normalize_rows([{'category': 'Office', 'name': '', 'unit': ''}])
        self.assertEqual(rows[0]['category'], 'Office')

    def read(self, workbook):
        stream = BytesIO()
        workbook.save(stream)
        return read_workbook(SimpleUploadedFile('source.xlsx', stream.getvalue()))

    def test_duplicate_names_merge_types_and_keep_distinct_specifications(self):
        book = Workbook()
        for title in ('PRIMARY', 'NURSERY'):
            sheet = book.active if title == 'PRIMARY' else book.create_sheet()
            sheet.title = title
            sheet.append(['a).', 'Stationery'])
            sheet.append([None, '- Paper A4' if title == 'PRIMARY' else 'paper  A4', 'Reams'])
            sheet.append([None, 'Paper A3', 'Reams'])
        rows, _ = self.read(book)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['school_types'], ['nursery', 'primary'])
        self.assertEqual(rows[0]['categories'], ['Stationery'])
        self.assertEqual(rows[0]['unit'], 'Ream')
        general = book.create_sheet('Kitchen items')
        general.append(['a).', 'Stationery'])
        general.append([None, 'Paper A4', 'Reams'])
        rows, _ = self.read(book)
        self.assertEqual(rows[0]['school_types'], [])

    def test_payroll_sections_are_excluded_but_staff_purchases_remain(self):
        book = Workbook()
        sheet = book.active
        sheet.title = 'PRIMARY'
        for row in [
            ['NO.', 'Particular', 'Unit Measure'],
            [2, 'Staff Costs'], ['a).', 'Staff Allowances'],
            [None, 'Class Teacher', 'Staff'], ['b).', 'Extra Duties Allowances'],
            [None, 'Office Staff', 'Staff'], ['h).', 'Staff Children Subsidy'],
            [None, 'Tuition support', 'Staff'], ['i).', 'Recruitment'],
            [None, 'Printed interview papers', 'Ream'],
            ['j).', 'Staff Uniforms'], [None, 'Shirts', 'Piece'],
        ]:
            sheet.append(row)
        rows, report = self.read(book)
        self.assertEqual([row['name'] for row in rows], ['Printed interview papers', 'Shirts'])
        self.assertTrue(any('payroll entries' in note for note in report))

    def test_period_headings_do_not_become_categories(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['a).', 'Sports'])
        sheet.append([None, 'TERM 1'])
        sheet['B2'].font = Font(bold=True)
        sheet.append([None, 'Balls', 'Pieces'])
        self.assertEqual(self.read(book)[0][0]['category'], 'Sports')

    def test_peeling_is_not_merged_with_the_purchase_of_the_same_food(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['NO.', 'Particular', 'Unit Measure'])
        sheet.append(['a).', 'Vegetables'])
        sheet.append([None, 'Sweet potatoes', 'Sack'])
        sheet.append([None, 'Peeling', 'Personnel'])
        sheet['B4'].font = Font(bold=True)
        sheet.append([None, 'Weekly'])
        sheet['B5'].font = Font(bold=True)
        sheet.append([None, 'Sweet potatoes', 1])
        rows, _ = self.read(book)
        self.assertEqual([row['name'] for row in rows], ['Sweet potatoes', 'Peeling: Sweet potatoes'])
        self.assertEqual(rows[0]['type'], 'goods')
        self.assertEqual(rows[1]['type'], 'services')
        self.assertEqual(rows[1]['unit'], 'Person')

    def test_manual_payroll_rows_rejected_and_upload_rows_skipped(self):
        payroll = {'category': 'Office', 'name': 'Basic Salaries', 'type': 'goods'}
        with self.assertRaises(ValidationError):
            normalize_rows([payroll])
        report = []
        self.assertEqual(normalize_rows([payroll], skip_existing=True, report=report), [])
        self.assertTrue(report)

    def test_opt_in_correction_preserves_identity_code_and_vetted_unit(self):
        item = CatalogueItem.objects.create(name='Paper', code='KEEP-1', unit='Ream')
        book = Workbook()
        book.active.append(['Category', 'Item', 'School types'])
        book.active.append(['Office', 'paper', 'primary,nursery'])
        stream = BytesIO()
        book.save(stream)
        normal = SimpleUploadedFile('source.xlsx', stream.getvalue())
        self.assertEqual(extract_rows(normal), [])
        correction = SimpleUploadedFile('source.xlsx', stream.getvalue())
        correction.catalogue_update_existing = True
        row = extract_rows(correction)[0]
        self.assertEqual((row['item_id'], row['code'], row['unit']), (item.pk, 'KEEP-1', 'Ream'))
        self.assertEqual(row['school_types'], ['nursery', 'primary'])
        item.refresh_from_db()
        self.assertEqual(item.school_types, [])

    def test_correction_proposes_payroll_retirement_without_publishing_it(self):
        category = CatalogueCategory.objects.create(name='Staff Allowances', code='CAT-1', type='goods')
        salary = CatalogueItem.objects.create(name='Teacher allowance', code='KEEP-1', unit='Each', category=category.name, category_record=category)
        salary.categories.add(category)
        book = Workbook()
        book.active.append(['Category', 'Item', 'Unit'])
        book.active.append(['Office', 'Paper', 'Ream'])
        stream = BytesIO()
        book.save(stream)
        upload = SimpleUploadedFile('source.xlsx', stream.getvalue())
        upload.catalogue_update_existing = True
        rows = extract_rows(upload)
        removal = next(row for row in rows if row.get('item_id') == salary.pk)
        self.assertFalse(removal['is_active'])
        self.assertEqual(removal['code'], 'KEEP-1')
        salary.refresh_from_db()
        self.assertTrue(salary.is_active)

    def test_finance_publishes_type_links_and_payroll_retirement_atomically(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group
        from rest_framework.test import APIRequestFactory
        from .services import submit_catalogue, review_catalogue

        admin = get_user_model().objects.create_user(username='source-admin', is_staff=True)
        finance = get_user_model().objects.create_user(username='source-finance')
        finance.groups.add(Group.objects.create(name='Finance'))
        category = CatalogueCategory.objects.create(name='Payroll', code='CAT-OLD', type='goods')
        reviewer_category = create_test_reviewer_category()
        salary = CatalogueItem.objects.create(
            name='Basic Salaries', code='OLD-1', unit='Each', category=category.name,
            category_record=category, procurement_class='non_academic',
            reviewer_category=reviewer_category,
        )
        salary.categories.add(category)
        book = Workbook()
        book.active.append(['Category', 'Item', 'School types', 'Unit'])
        book.active.append(['Office', 'Paper', 'primary', 'Ream'])
        stream = BytesIO()
        book.save(stream)
        upload = SimpleUploadedFile('source.xlsx', stream.getvalue())
        upload.catalogue_update_existing = True
        rows = extract_rows(upload)
        factory = APIRequestFactory()
        request = factory.post('/api/catalogue/submissions/')
        request.user = admin
        submission = submit_catalogue(request, route_test_rows(rows, reviewer_category), upload)
        salary.refresh_from_db()
        self.assertTrue(salary.is_active)
        request = factory.post('/api/catalogue/submissions/review/')
        request.user = finance
        review_catalogue(request, submission.pk, 'approve', '')
        salary.refresh_from_db()
        self.assertFalse(salary.is_active)
        self.assertEqual(salary.code, 'OLD-1')
        paper = CatalogueItem.objects.get(name='Paper')
        self.assertEqual(paper.school_types, ['primary'])
        self.assertEqual(paper.category_record.school_types, ['primary'])

    def test_csv_template_retains_extra_categories_and_types(self):
        upload = SimpleUploadedFile('source.csv', b'Category,Item,Categories,School types,Unit\nOffice,Paper,Office | Classroom,"primary,nursery",Ream\n')
        row = extract_rows(upload)[0]
        self.assertEqual(row['categories'], ['Office', 'Classroom'])
        self.assertEqual(row['school_types'], ['nursery', 'primary'])

    def test_new_schools_automatically_receive_type_items_once(self):
        category = CatalogueCategory.objects.create(name='Stationery', code='CAT-1', type='goods', school_types=['primary'])
        item = CatalogueItem.objects.create(name='Paper', category_record=category, school_types=['primary'])
        item.categories.add(category)
        school = School.objects.create(name='New school', code='SCH-1', school_type='primary')
        self.assertEqual(list(items_for(CatalogueItem.objects.all(), [(school.pk, None)])), [item])
        school.school_type = 'secondary'
        school.save()
        self.assertFalse(items_for(CatalogueItem.objects.all(), [(school.pk, None)]).exists())

    def test_explicit_campus_and_type_cannot_match_different_schools(self):
        primary = School.objects.create(name='Primary campus', code='SCH-P', school_type='primary')
        secondary = School.objects.create(name='Secondary campus', code='SCH-S', school_type='secondary')
        category = CatalogueCategory.objects.create(name='Shared', code='CAT-1', type='goods')
        item = CatalogueItem.objects.create(name='Restricted', category_record=category, school_types=['primary'])
        ItemAvailability.objects.create(item=item, school=secondary)
        self.assertFalse(items_for(CatalogueItem.objects.all(), [(primary.pk, None), (secondary.pk, None)]).exists())

    def test_prepared_upload_round_trips_links_without_database_writes(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Unit', 'School types'])
        book.active.append(['Office', 'Paper', 'Reams', 'primary'])
        book.active.append(['Classroom', 'paper', 'Ream', 'nursery'])
        with TemporaryDirectory() as directory:
            source, output, report = [Path(directory) / name for name in ('source.xlsx', 'clean.xlsx', 'report.json')]
            book.save(source)
            with self.assertNumQueries(0):
                call_command('prepare_catalogue', str(source), output=output, report=report, stdout=StringIO())
            with output.open('rb') as handle:
                rows, _ = read_workbook(SimpleUploadedFile('clean.xlsx', handle.read()))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['categories'], ['Office', 'Classroom'])
            self.assertEqual(rows[0]['school_types'], ['nursery', 'primary'])
            self.assertFalse(json.loads(report.read_text(encoding='utf-8'))['database_changes'])
