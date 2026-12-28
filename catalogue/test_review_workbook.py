from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from openpyxl import Workbook

from .workbook_import import read_workbook


class ReviewWorkbookTests(SimpleTestCase):
    def test_review_workbook_ignores_school_access_and_splits_mixed_categories(self):
        book = Workbook()
        sheet = book.active
        sheet.title = 'Items'
        sheet.append(['Category', 'Item name', 'Type', 'Unit of measure', 'School applicability'])
        sheet.append(['Office', 'Paper', 'Goods', 'Ream', 'Nursery, Primary'])
        sheet.append(['Office', 'Printing', 'Service', 'Job', 'All schools'])
        sheet.append(['Office', 'Pens', 'Goods', 'Each', 'Confirm school access'])
        book.create_sheet('Item schools').append(['Item name', 'School', 'Category'])
        book['Item schools'].append(['Paper', 'Nursery', 'Office'])
        book.create_sheet('Source review')
        stream = BytesIO()
        book.save(stream)
        rows, report = read_workbook(SimpleUploadedFile('source.xlsx', stream.getvalue()))
        # Items are open to every school, so none is held back for school access.
        self.assertEqual([row['name'] for row in rows], ['Paper', 'Printing', 'Pens'])
        self.assertEqual(rows[0]['category'], 'Office (Goods)')
        self.assertEqual(rows[1]['category'], 'Office (Services)')
        self.assertFalse(any('school_types' in row or 'school applicability' in row for row in rows))
        self.assertFalse(any('Confirm school access' in entry for entry in report))
