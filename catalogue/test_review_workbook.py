from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from openpyxl import Workbook

from .workbook_import import read_workbook


class ReviewWorkbookTests(SimpleTestCase):
    def test_review_workbook_school_access_and_mixed_categories(self):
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
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['name'], 'Paper')
        self.assertEqual(rows[0]['category'], 'Office (Goods)')
        self.assertEqual(rows[1]['category'], 'Office (Services)')
        self.assertEqual(rows[0]['school_types'], ['nursery', 'primary'])
        self.assertTrue(any('1 items marked Confirm school access' in entry for entry in report))
