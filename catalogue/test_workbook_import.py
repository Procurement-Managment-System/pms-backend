from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook
from openpyxl.styles import Font
from rest_framework.exceptions import ValidationError

from .services import extract_rows


class WorkbookImportTests(TestCase):
    def upload(self, workbook):
        stream = BytesIO()
        workbook.save(stream)
        return SimpleUploadedFile('catalogue.xlsx', stream.getvalue())

    def test_school_outline_all_sheets_sources_and_formatted_blank_rows(self):
        book = Workbook()
        sheet = book.active
        sheet.title = 'PRIMARY'
        sheet.append(['NO.', 'Particular', 'Unit Measure'])
        sheet.append(['a).', 'Stationery'])
        sheet['B2'].font = Font(bold=True)
        sheet.append([None, 'Pens', 'Box'])
        sheet.append([None, 'Total'])
        sheet.cell(2500, 2).font = Font(bold=True)
        other = book.create_sheet('NURSERY')
        other.append([None, 'Office supplies'])
        other['B1'].font = Font(bold=True)
        other.append([None, 'Pens', 'Each'])
        other.append([None, 'Paper', 'Ream'])
        reference = book.create_sheet('Account codes')
        reference.append(['Particular', None, 'Account code'])
        reference.append(['Buildings', None, '1120'])
        book.create_sheet('services')
        upload = self.upload(book)
        rows = extract_rows(upload)
        self.assertEqual([row['name'] for row in rows], ['Pens', 'Paper'])
        self.assertEqual(rows[0]['category'], 'Stationery')
        self.assertEqual(rows[0]['categories'], ['Stationery', 'Office supplies'])
        self.assertIn('PRIMARY, row 3', rows[0]['description'])
        self.assertIn('NURSERY, row 2', rows[0]['description'])
        self.assertEqual(upload.tell(), 0)
        self.assertTrue(any('reference sheet skipped' in text for text in upload.catalogue_import_report))

    def test_flat_tables_combine_repeated_items(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Type', 'Unit'])
        book.active.append(['Office', 'Pens', 'goods', 'Box'])
        self.assertEqual(extract_rows(self.upload(book))[0]['name'], 'Pens')
        book.active.append(['Office', 'Pens', 'goods', 'Box'])
        self.assertEqual(len(extract_rows(self.upload(book))), 1)

    def test_unstructured_sheet_is_not_treated_as_catalogue(self):
        book = Workbook()
        book.active.append(['A document', 'Some prose'])
        with self.assertRaises(ValidationError):
            extract_rows(self.upload(book))

    def test_flat_item_in_different_categories_keeps_one_identity(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Type', 'Unit'])
        book.active.append(['Office', 'Pens', 'goods', 'Box'])
        book.active.append(['Classroom', 'Pens', 'goods', 'Box'])
        rows = extract_rows(self.upload(book))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['categories'], ['Office', 'Classroom'])

    def test_frequency_heading_is_source_context_not_a_category(self):
        book = Workbook()
        book.active.append(['a).', 'Vegetables'])
        book.active['B1'].font = Font(bold=True)
        book.active.append([None, 'Weekly'])
        book.active['B2'].font = Font(bold=True)
        book.active.append([None, 'Cabbage', 'Each'])
        rows = extract_rows(self.upload(book))
        self.assertEqual(rows[0]['categories'], ['Vegetables'])
        self.assertIn('Weekly', rows[0]['description'])
