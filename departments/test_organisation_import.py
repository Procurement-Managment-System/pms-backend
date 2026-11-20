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
    def test_existing_department_at_another_school_is_reported_without_blocking_other_rows(self):
        user = get_user_model().objects.create_superuser(username='importadmin3', email='import3@example.com', password='password')
        School.objects.create(name='Nursery', code='SCH-003')
        Department.objects.create(name='Health', code='DEP-011', campus='Another school')
        request = APIRequestFactory().post('/api/organisation-import/', {
            'file': OrganisationImportParsingTests().upload([
                ['School', 'Department', 'Cost centre'],
                ['Nursery', 'Health', 'Medical'], ['Nursery', 'Teaching', 'Classroom'],
            ]), 'action': 'import'}, format='multipart')
        force_authenticate(request, user=user)
        response = OrganisationImportView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['skipped']), 1)
        self.assertTrue(CostCenter.objects.filter(department__name='Teaching', name='Classroom').exists())

    def test_existing_department_is_reused_and_other_departments_import(self):
        user = get_user_model().objects.create_superuser(username='importadmin2', email='import2@example.com', password='password')
        school = School.objects.create(name='Nursery', code='SCH-002')
        existing = Department.objects.create(name='Health', code='DEP-010', campus=school.name)
        existing.campuses.add(school)
        request = APIRequestFactory().post('/api/organisation-import/', {
            'file': OrganisationImportParsingTests().upload([
                ['School', 'Department', 'Cost centre'],
                ['Nursery', 'health', 'Medical'], ['Nursery', 'Teaching', 'Classroom'],
            ]), 'action': 'import'}, format='multipart')
        force_authenticate(request, user=user)
        response = OrganisationImportView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['departments_created'], 1)
        self.assertEqual(response.data['cost_centers_created'], 2)
        self.assertEqual(Department.objects.filter(name__iexact='Health').count(), 1)
        self.assertTrue(CostCenter.objects.filter(department=existing, name='Medical').exists())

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
