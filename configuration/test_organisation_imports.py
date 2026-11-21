from io import BytesIO
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase
from openpyxl import Workbook

from audit.models import AuditLog
from departments.models import School, Department, CostCenter
from .models import ConfigurationChange, RecordCodeSequence, BudgetAllocation

User = get_user_model()
BASE = '/api/configuration/organisation-import/'


class OrganisationImportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='import-admin', is_staff=True)
        self.head = User.objects.create_user(username='school-head')
        self.holder = User.objects.create_user(username='budget-holder')
        self.holder.groups.add(Group.objects.get_or_create(name='Budget Holder')[0])
        self.school = School.objects.create(name='Kibuli', code='KIB', owner=self.head)
        self.department = Department.objects.create(name='Science', code='SCI', campus=self.school.name)
        self.department.campuses.add(self.school)
        self.client.force_authenticate(self.admin)

    def preview(self, content, kind='departments', name='departments.csv', **extra):
        return self.client.post(BASE + 'preview/', {'kind': kind, 'school': self.school.pk,
            'file': SimpleUploadedFile(name, content), **extra}, format='multipart')

    def submit(self, rows, kind='departments'):
        return self.client.post(BASE + 'submit/', {'kind': kind, 'school': self.school.pk, 'rows': rows}, format='json')

    def test_preview_is_read_only_and_marks_existing_and_repeated_rows(self):
        result = self.preview(b'Department,Description\nCatering,Kitchen\nScience,Existing\ncatering,Repeat\n')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual([r['skip_reason'] for r in result.data['rows']], ['', 'Already exists', 'Repeated in this document'])
        self.assertFalse(ConfigurationChange.objects.exists())
        self.assertFalse(RecordCodeSequence.objects.exists())
        self.assertFalse(AuditLog.objects.exists())
        self.assertEqual(Department.objects.count(), 1)

    def test_departments_go_to_school_head_then_become_available_for_cost_centres(self):
        preview = self.preview(b'Department,Department Head,Description\nCatering,,Kitchen\nLibrary,,Books\n')
        result = self.submit(preview.data['rows'])
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['sent'], 2)
        self.assertFalse(Department.objects.filter(name='Catering').exists())
        changes = list(ConfigurationChange.objects.order_by('id'))
        self.assertEqual(len({c.record['code'] for c in changes}), 2)
        self.assertTrue(all(list(c.required_reviewers.all()) == [self.head] for c in changes))
        self.client.force_authenticate(self.head)
        for change in changes:
            approved = self.client.post(f'/api/configuration/changes/{change.pk}/review/', {'action': 'approve'}, format='json')
            self.assertEqual(approved.status_code, 200, approved.data)
        self.assertTrue(Department.objects.get(name='Catering').campuses.filter(pk=self.school.pk).exists())
        self.assertTrue(AuditLog.objects.filter(actor=self.admin, object_type='configuration.ConfigurationChange').exists())

    def test_cost_centres_use_defaults_and_budget_holder_approval_without_budget_amounts(self):
        preview = self.preview(b'Cost centre\nLaboratory\nScience supplies\n', kind='cost-centres',
            department='Science', owner=self.holder.username)
        self.assertEqual(preview.status_code, 200, preview.data)
        result = self.submit(preview.data['rows'], kind='cost-centres')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['sent'], 2)
        self.assertFalse(CostCenter.objects.exists())
        changes = list(ConfigurationChange.objects.all())
        self.assertTrue(all(list(c.required_reviewers.all()) == [self.holder] for c in changes))
        self.assertEqual(self.client.post(f'/api/configuration/changes/{changes[0].pk}/review/', {'action': 'approve'}).status_code, 403)
        self.client.force_authenticate(self.holder)
        for change in changes:
            result = self.client.post(f'/api/configuration/changes/{change.pk}/review/', {'action': 'approve'})
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(CostCenter.objects.filter(owner=self.holder, department=self.department, campus='Kibuli').count(), 2)
        self.assertFalse(BudgetAllocation.objects.exists())

    def test_cost_centres_read_departments_and_use_selected_reviewer(self):
        other = Department.objects.create(name='Catering', code='CAT', campus=self.school.name)
        other.campuses.add(self.school)
        preview = self.preview(b'Cost centre,Department\nLab,Science\nKitchen,Catering\n', kind='cost-centres', owner='budget-holder')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual([r['department'] for r in preview.data['rows']], ['Science', 'Catering'])
        self.assertTrue(all(r['owner'] == self.holder.username for r in preview.data['rows']))
        result = self.submit(preview.data['rows'], kind='cost-centres')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['sent'], 2)

    def test_selected_department_overrides_document_department(self):
        preview = self.preview(b'Cost centre,Department\nLab,Catering\n', kind='cost-centres', department='Science', owner='budget-holder')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['rows'][0]['department'], 'Science')

    def test_unknown_department_is_skipped_and_valid_rows_can_be_submitted(self):
        preview = self.preview(b'Cost centre,Department\nKitchen,Catering\nLab,Science\n', kind='cost-centres', owner='budget-holder')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertIn('not found', preview.data['rows'][0]['skip_reason'])
        result = self.submit(preview.data['rows'], kind='cost-centres')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['sent'], 1)
        self.assertEqual(result.data['skipped'], 1)

    def test_existing_and_unmatched_cost_centres_are_skipped_while_new_ones_are_sent(self):
        CostCenter.objects.create(name='Existing', code='EXIST', department=self.department, campus=self.school.name)
        preview = self.preview(b'Cost centre,Department\nExisting,Science\nNew,Science\nMissing,Catering\n', kind='cost-centres', owner='budget-holder')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['rows'][0]['skip_reason'], 'Already exists')
        self.assertIn('not found', preview.data['rows'][2]['skip_reason'])
        result = self.submit(preview.data['rows'], kind='cost-centres')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['sent'], 1)
        self.assertEqual(result.data['skipped'], 2)
        self.assertEqual([r['cost_centre'] for r in result.data['skipped_rows']], ['Existing', 'Missing'])
        self.assertEqual(ConfigurationChange.objects.count(), 1)
        self.assertEqual(CostCenter.objects.count(), 1)

    def test_submit_reports_cost_centre_created_after_preview(self):
        preview = self.preview(b'Cost centre,Department\nLab,Science\nNew,Science\n', kind='cost-centres', owner='budget-holder')
        CostCenter.objects.create(name='Lab', code='LAB', department=self.department, campus=self.school.name)
        result = self.submit(preview.data['rows'], kind='cost-centres')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['sent'], 1)
        self.assertEqual(result.data['skipped_rows'][0]['cost_centre'], 'Lab')
        self.assertEqual(result.data['skipped_rows'][0]['skip_reason'], 'Already exists')

    def test_preview_exposes_school_assignments_for_budget_holder(self):
        from departments.models import DepartmentMembership
        DepartmentMembership.objects.create(user=self.holder, department=self.department, school=self.school)
        response = self.client.get(BASE + 'preview/')
        holder = next(o for o in response.data['owners'] if o['id'] == self.holder.pk)
        self.assertIn(self.school.pk, holder['school_ids'])

    def test_document_cannot_choose_approval_recipient(self):
        response = self.preview(b'Cost centre,Department,Budget Holder\nLab,Science,someone-else\n', kind='cost-centres', owner='budget-holder')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['rows'][0]['owner'], 'budget-holder')

    def test_resubmitting_skips_pending_rows_and_never_edits_existing_records(self):
        rows = self.preview(b'Department\nCatering\nScience\nCatering\n').data['rows']
        first = self.submit(rows)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data['sent'], 1)
        second = self.submit(rows)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data['sent'], 0)
        self.assertEqual(ConfigurationChange.objects.count(), 1)
        self.assertEqual(Department.objects.get(pk=self.department.pk).name, 'Science')

    def test_wrong_school_unknown_holder_and_pending_department_are_blocked(self):
        wrong = self.preview(b'Department,School\nCatering,Another school\n')
        self.assertEqual(wrong.status_code, 400)
        wrong = self.preview(b'Cost centre,Department\nLab,Science\n', kind='cost-centres', owner='nobody')
        self.assertEqual(wrong.status_code, 400)
        wrong = self.preview(b'Cost centre,Department\nKitchen,Catering\n', kind='cost-centres', owner='budget-holder')
        self.assertEqual(wrong.status_code, 200)
        self.assertTrue(wrong.data['rows'][0]['skip_reason'])
        self.assertFalse(ConfigurationChange.objects.exists())

    def test_failed_later_submission_rolls_back_whole_batch_and_audits(self):
        self.admin.groups.add(Group.objects.get_or_create(name='Budget Holder')[0])
        rows = self.preview(b'Cost centre,Department\nLab,Science\nSupplies,Science\n', kind='cost-centres', owner='budget-holder').data['rows']
        rows[1]['owner'] = 'import-admin'
        result = self.submit(rows, kind='cost-centres')
        self.assertEqual(result.status_code, 400, result.data)
        self.assertFalse(ConfigurationChange.objects.exists())
        self.assertFalse(CostCenter.objects.exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_only_admin_can_preview_read_options_or_submit(self):
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.client.get(BASE + 'preview/').status_code, 403)
        self.assertEqual(self.preview(b'Department\nCatering\n').status_code, 403)
        self.assertEqual(self.submit([{'department': 'Catering'}]).status_code, 403)

    def test_excel_and_word_tables_are_supported(self):
        workbook = Workbook()
        workbook.active.append(['School organisation'])
        workbook.active.append(['Department', 'Description'])
        workbook.active.append(['Catering', 'Kitchen'])
        stream = BytesIO(); workbook.save(stream); workbook.close()
        excel = self.preview(stream.getvalue(), name='departments.xlsx')
        self.assertEqual(excel.status_code, 200, excel.data)
        self.assertEqual(excel.data['rows'][0]['department'], 'Catering')
        stream = BytesIO()
        with ZipFile(stream, 'w') as archive:
            archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl><w:tr><w:tc><w:p><w:t>Department</w:t></w:p></w:tc></w:tr><w:tr><w:tc><w:p><w:t>Catering</w:t></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
        word = self.preview(stream.getvalue(), name='departments.docx')
        self.assertEqual(word.status_code, 200, word.data)

    def test_text_pdf_is_supported_and_scanned_pdf_has_clear_error(self):
        from pypdf import PdfWriter
        from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
        writer = PdfWriter(); page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        content = DecodedStreamObject(); content.set_data(b'BT /F1 12 Tf 50 750 Td (Department | Description) Tj 0 -20 Td (Catering | Kitchen) Tj ET')
        page[NameObject('/Contents')] = content
        stream = BytesIO(); writer.write(stream)
        pdf = self.preview(stream.getvalue(), name='departments.pdf')
        self.assertEqual(pdf.status_code, 200, pdf.data)
        self.assertEqual(pdf.data['rows'][0]['department'], 'Catering')
        writer = PdfWriter(); blank_page = writer.add_blank_page(width=600, height=800)
        blank_content = DecodedStreamObject(); blank_content.set_data(b'')
        blank_page[NameObject('/Contents')] = blank_content
        stream = BytesIO(); writer.write(stream)
        blank = self.preview(stream.getvalue(), name='scan.pdf')
        self.assertEqual(blank.status_code, 400)
        self.assertIn('selectable text', str(blank.data))

    def test_preview_does_not_save_records_or_reserve_codes(self):
        response = self.preview(b'Department,Description\nCatering,School meals\n')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Department.objects.filter(name='Catering').exists())
        self.assertFalse(ConfigurationChange.objects.exists())
        self.assertFalse(RecordCodeSequence.objects.exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_cost_centres_publish_only_after_their_budget_holder_approves(self):
        response = self.preview(b'Cost centre\nLaboratory\nClass supplies\n', kind='cost-centres',
            department='Science', owner='budget-holder')
        self.assertEqual(response.status_code, 200, response.data)
        result = self.submit(response.data['rows'], kind='cost-centres')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertFalse(CostCenter.objects.exists())
        changes = list(ConfigurationChange.objects.all())
        self.assertTrue(all(list(change.required_reviewers.all()) == [self.holder] for change in changes))
        for change in changes:
            self.client.force_authenticate(self.head)
            self.assertEqual(self.client.post(f'/api/configuration/changes/{change.pk}/review/', {'action': 'approve'}).status_code, 403)
            self.client.force_authenticate(self.holder)
            approved = self.client.post(f'/api/configuration/changes/{change.pk}/review/', {'action': 'approve'})
            self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(CostCenter.objects.filter(owner=self.holder, department=self.department, campus='Kibuli').count(), 2)
        self.assertFalse(BudgetAllocation.objects.exists())
