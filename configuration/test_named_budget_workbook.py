from datetime import date
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from openpyxl import Workbook, load_workbook
from rest_framework.exceptions import ValidationError

from .named_budget_workbook import read_named_budget
from .budget_documents import extract, resolve_named_budget
from departments.models import CostCenter, Department, School
from catalogue.models import CatalogueCategory, CatalogueItem


class NamedBudgetWorkbookTests(SimpleTestCase):
    def workbook(self, amount=30):
        workbook = Workbook()
        workbook.active.title = 'Summary'
        sheet = workbook.create_sheet('Budget lines')
        sheet.append(['School', 'Department', 'Cost centre', 'Item name', 'Unit of measure',
                      'Unit cost', 'Maximum annual qty', 'Estimated annual amount', 'Period start', 'Period end'])
        sheet.append(['Nursery', 'Health', 'Medical', 'Bandages', 'Box', 10, 3, amount,
                      date(2026, 1, 1), date(2026, 12, 31)])
        stream = BytesIO()
        workbook.save(stream)
        return SimpleUploadedFile('budget.xlsx', stream.getvalue())

    def test_reads_named_items_from_budget_lines(self):
        rows = read_named_budget(self.workbook())
        self.assertEqual(rows[0]['department'], 'Health')
        self.assertEqual(rows[0]['cost_center_name'], 'Medical')
        self.assertEqual(rows[0]['item_name'], 'Bandages')
        self.assertEqual(rows[0]['amount'], '30')

    def test_downloadable_template_is_accepted_by_the_named_budget_reader(self):
        from .budget_template import budget_template
        workbook = load_workbook(budget_template())
        workbook['Budget lines'].append(['Nursery', '', 'Health', 'Medical', 'Bandages', 'Box', 10, 3, 30, date(2026, 1, 1), date(2026, 12, 31)])
        stream = BytesIO(); workbook.save(stream); workbook.close()
        rows = read_named_budget(SimpleUploadedFile('budget.xlsx', stream.getvalue()))
        self.assertEqual(rows[0]['item_name'], 'Bandages')
        self.assertEqual(rows[0]['amount'], '30')

    def test_rejects_mismatched_amount(self):
        with self.assertRaises(ValidationError):
            read_named_budget(self.workbook(amount=25))


class NamedBudgetResolutionTests(TestCase):
    def test_corrupt_workbook_is_rejected_with_a_readable_error(self):
        user = get_user_model().objects.create_user(username="corrupt-workbook-holder")
        user.groups.add(Group.objects.create(name="Budget Holder"))
        upload = SimpleUploadedFile("damaged.xlsx", b"not an Excel workbook")
        with self.assertRaises(ValidationError) as caught:
            extract(user, upload)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(str(caught.exception.detail["file"]), "This file could not be read as an Excel workbook.")

    def test_budget_holder_can_download_excel_template(self):
        user = get_user_model().objects.create_user(username='template-holder')
        user.groups.add(Group.objects.create(name='Budget Holder'))
        self.client.force_login(user)
        response = self.client.get('/api/budget-submissions/template/')
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(b''.join(response.streaming_content)))
        self.assertIn('Budget lines', workbook.sheetnames)
        self.assertIn('Instructions', workbook.sheetnames)
        workbook.close()

    def test_resolves_document_cost_centres_without_owner_assignment(self):
        user = get_user_model().objects.create_user(username='budget-holder', password='password')
        user.groups.add(Group.objects.create(name='Budget Holder'))
        school = School.objects.create(name='Nursery', code='SCH-001')
        department = Department.objects.create(name='Health', code='DEP-001', campus=school.name)
        department.campuses.add(school)
        center = CostCenter.objects.create(name='Medical', code='CC-001', department=department, campus=school.name)
        category = CatalogueCategory.objects.create(name='Medical', code='CAT-001', type='goods')
        item = CatalogueItem.objects.create(name='Bandages', code='ITM-001', unit='Box', category_record=category, category=category.name)
        item.categories.add(category)
        rows = extract(user, NamedBudgetWorkbookTests().workbook())
        self.assertEqual(rows[0]['cost_center'], center.pk)
        self.assertEqual(rows[0]['item_code'], item.code)
        self.assertEqual(rows[0]['category_code'], category.code)

    def test_multiple_cost_centres_resolve_to_their_departments(self):
        user = get_user_model().objects.create_user(username='budget-holder-3', password='password')
        user.groups.add(Group.objects.create(name='Budget Holder'))
        school = School.objects.create(name='Nursery', code='SCH-003')
        category = CatalogueCategory.objects.create(name='Supplies', code='CAT-003', type='goods')
        book = Workbook()
        sheet = book.active
        sheet.title = 'Budget lines'
        sheet.append(['School', 'Department', 'Cost centre', 'Item name', 'Unit of measure', 'Unit cost', 'Maximum annual qty', 'Estimated annual amount', 'Period start', 'Period end'])
        for index, (department_name, centre_name, item_name) in enumerate([('Health', 'Medical', 'Bandages'), ('Teaching', 'Classroom', 'Paper')], 1):
            department = Department.objects.create(name=department_name, code=f'DEP-{index}', campus=school.name)
            department.campuses.add(school)
            CostCenter.objects.create(name=centre_name, code=f'CC-{index}', department=department, campus=school.name)
            item = CatalogueItem.objects.create(name=item_name, code=f'ITM-{index}', unit='Box', category_record=category, category=category.name)
            item.categories.add(category)
            sheet.append(['Nursery', department_name, centre_name, item_name, 'Box', 10, 3, 30, date(2026, 1, 1), date(2026, 12, 31)])
        stream = BytesIO()
        book.save(stream)
        rows = extract(user, SimpleUploadedFile('budget.xlsx', stream.getvalue()))
        self.assertEqual([row['cost_center_code'] for row in rows], ['CC-1', 'CC-2'])

    def test_school_and_campus_columns_match_registered_school(self):
        user = get_user_model().objects.create_user(username='campus-holder')
        user.groups.add(Group.objects.create(name='Budget Holder'))
        school = School.objects.create(name='GreenHill Academy Nursery - Kibuli', code='SCH-KIB')
        department = Department.objects.create(name='Health', code='DEP-KIB', campus=school.name)
        department.campuses.add(school)
        center = CostCenter.objects.create(name='Medical', code='CC-KIB', department=department, campus=school.name)
        category = CatalogueCategory.objects.create(name='Medical', code='CAT-KIB', type='goods')
        item = CatalogueItem.objects.create(name='Bandages', code='ITM-KIB', unit='Box', category_record=category, category=category.name)
        item.categories.add(category)
        workbook = Workbook(); sheet = workbook.active; sheet.title = 'Budget lines'
        sheet.append(['School', 'Campus', 'Department', 'Cost centre', 'Item name', 'Unit of measure', 'Unit cost', 'Maximum annual qty', 'Estimated annual amount', 'Period start', 'Period end'])
        sheet.append(['Green Hill Academy Nursery', 'Kibuli', 'Health', 'Medical', 'Bandages', 'Box', 10, 3, 30, date(2026, 1, 1), date(2026, 12, 31)])
        stream = BytesIO(); workbook.save(stream)
        rows = extract(user, SimpleUploadedFile('budget.xlsx', stream.getvalue()), school=school)
        self.assertEqual(rows[0]['cost_center'], center.pk)
        self.assertEqual(rows[0]['school_code'], school.code)

    def test_wrong_campus_and_ambiguous_names_are_never_guessed(self):
        School.objects.create(name='GreenHill Academy Nursery - Kibuli', code='SCH-A')
        School.objects.create(name='GreenHill Academy Nursery - Kampala', code='SCH-B')
        with self.assertRaisesMessage(ValidationError, 'must match one active school'):
            resolve_named_budget([{'school': 'Green Hill Academy Nursery', 'campus': 'Unknown'}])
        with self.assertRaisesMessage(ValidationError, 'must match one active school'):
            resolve_named_budget([{'school': 'Green Hill Academy Nursery', 'campus': ''}])

    def test_selected_school_cannot_override_a_different_workbook_school(self):
        School.objects.create(name='GreenHill Academy Nursery - Kibuli', code='SCH-A')
        other = School.objects.create(name='GreenHill Academy Nursery - Kampala', code='SCH-B')
        with self.assertRaisesMessage(ValidationError, 'does not match the selected school'):
            resolve_named_budget([{'school': 'Green Hill Academy Nursery', 'campus': 'Kibuli'}], other)

    def test_unmatched_centre_is_reported_and_other_budget_lines_are_kept(self):
        school = School.objects.create(name='Nursery', code='SCH-EX')
        department = Department.objects.create(name='Health', code='DEP-EX', campus=school.name)
        department.campuses.add(school)
        CostCenter.objects.create(name='Medical', code='CC-EX', department=department, campus=school.name)
        category = CatalogueCategory.objects.create(name='Medical', code='CAT-EX', type='goods')
        item = CatalogueItem.objects.create(name='Bandages', code='ITM-EX', unit='Box', category_record=category, category=category.name)
        item.categories.add(category)
        base = {'school': 'Nursery', 'campus': '', 'department': 'Health', 'cost_center_name': 'Medical',
            'item_name': 'Bandages', 'unit': 'Box', 'unit_cost': '10', 'maximum_quantity': '3',
            'amount': '30', 'start_date': '2026-01-01', 'end_date': '2026-12-31'}
        skipped = []
        resolved = resolve_named_budget([base, {**base, 'department': 'Sports', 'cost_center_name': 'Awards', 'amount': '40'}], skipped=skipped)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]['amount'], '30')
        self.assertEqual(skipped[0]['cost_center'], 'Awards')
        self.assertEqual(skipped[0]['amount'], '40')

    def test_unknown_centre_is_rejected(self):
        user = get_user_model().objects.create_user(username='budget-holder-2', password='password')
        user.groups.add(Group.objects.create(name='Budget Holder'))
        School.objects.create(name='Nursery', code='SCH-002')
        with self.assertRaisesMessage(ValidationError, 'must match one active cost centre'):
            extract(user, NamedBudgetWorkbookTests().workbook())
