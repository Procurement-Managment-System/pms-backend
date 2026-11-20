from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory, force_authenticate
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError

from .organisation_import import read_rows, OrganisationImportView
from .models import CostCenter, Department, School


class OrganisationImportParsingTests(SimpleTestCase):
    def upload(self, rows):
        book = Workbook()
        book.active.title = 'Summary'
        sheet = book.create_sheet('Budget lines')
        for row in rows:
            sheet.append(row)
        stream = BytesIO()
        book.save(stream)
        return SimpleUploadedFile('budget.xlsx', stream.getvalue())

    def test_finds_budget_lines_and_deduplicates_assignments(self):
        rows = read_rows(self.upload([
            ['School', 'Department', 'Cost centre', 'Item name'],
            ['Nursery', 'Health', 'Medical', 'Bandages'],
            ['Nursery', 'Health', 'Medical', 'Gloves'],
        ]))
        self.assertEqual(rows, [{'school': 'Nursery', 'department': 'Health', 'cost_center': 'Medical'}])

    def test_rejects_incomplete_assignment(self):
        with self.assertRaises(ValidationError):
            read_rows(self.upload([['School', 'Department', 'Cost centre'], ['Nursery', 'Health', '']]))


class OrganisationImportTests(TestCase):
    def test_preview_then_import_is_idempotent(self):
        user = get_user_model().objects.create_superuser(username='importadmin', email='import@example.com', password='password')
        School.objects.create(name='Nursery', code='SCH-001')
        factory = APIRequestFactory()
        def submit(action):
            upload = OrganisationImportParsingTests().upload([
                ['School', 'Department', 'Cost centre'], ['Nursery', 'Health', 'Medical'],
                ['Nursery', 'Health', 'Medical'], ['Nursery', 'Health', 'Clinic'],
            ])
            request = factory.post('/api/organisation-import/', {'file': upload, 'action': action}, format='multipart')
            force_authenticate(request, user=user)
            return OrganisationImportView.as_view()(request)
        self.assertEqual(len(submit('preview').data['rows']), 2)
        self.assertFalse(Department.objects.exists())
        result = submit('import')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(Department.objects.count(), 1)
        self.assertEqual(CostCenter.objects.count(), 2)
        self.assertEqual(submit('import').data['cost_centers_created'], 0)
