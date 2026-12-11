import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APITestCase

from .models import CatalogueCategory, CatalogueItem, CatalogueSubmission
from .services import extract_rows
from .testing_helpers import create_test_reviewer_category, route_test_rows


class ImportAndCategoryDeletionTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_user('category-admin', is_staff=True)
        self.finance = users.create_user('category-finance')
        self.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.reviewer_category = create_test_reviewer_category()
        self.office = CatalogueCategory.objects.create(name='Office', code='CAT-O', type='goods')
        self.classroom = CatalogueCategory.objects.create(name='Classroom', code='CAT-C', type='goods')
        self.item = CatalogueItem.objects.create(name='Paper', code='ITM-0099', description='Saved description',
            category='Office', category_record=self.office, unit='Each',
            procurement_class='academic', reviewer_category=self.reviewer_category)
        self.item.categories.add(self.office)
        self.url = reverse('frontend-category-detail', args=[self.office.pk])
        self.client.force_authenticate(self.admin)

    def upload(self, contents):
        upload = SimpleUploadedFile('catalogue.csv', contents.encode(), content_type='text/csv')
        return self.upload_file(upload)

    def upload_file(self, upload):
        rows = route_test_rows(extract_rows(upload), self.reviewer_category)
        upload.seek(0)
        result = self.client.post(
            reverse('catalogue-submissions'),
            {'file': upload, 'rows': json.dumps(rows)},
            format='multipart',
        )
        if result.status_code == 200:
            self.assertEqual(result.data.get('status'), 'No new items', result.data)
        else:
            self.assertEqual(result.status_code, 201, result.data)
        return result

    def approve(self, result):
        self.client.force_authenticate(self.finance)
        result = self.client.post(reverse('catalogue-review', args=[result.data['id']]), {'decision': 'approve'})
        self.assertEqual(result.status_code, 200, result.data)

    def test_upload_skips_existing_item_and_imports_only_new_rows(self):
        result = self.upload('Category,Item,Description,Unit\nClassroom,paper,Uploaded description,Each\nClassroom,Pencil,New item,Each\n')
        self.assertEqual([row['name'] for row in result.data['rows']], ['Pencil'])
        self.assertNotIn('item_id', result.data['rows'][0])
        self.assertTrue(any('Skipped 1' in message for message in result.data['import_report']))
        self.assertEqual(set(self.item.categories.values_list('name', flat=True)), {'Office'})
        self.approve(result)
        self.item.refresh_from_db()
        self.assertEqual(CatalogueItem.objects.filter(name__iexact='paper').count(), 1)
        self.assertEqual(self.item.code, 'ITM-0099')
        self.assertEqual(self.item.description, 'Saved description')
        self.assertEqual(set(self.item.categories.values_list('name', flat=True)), {'Office'})
        self.assertTrue(CatalogueItem.objects.filter(name='Pencil').exists())

    def test_all_existing_upload_is_successful_and_does_not_reactivate_removed_items(self):
        self.item.is_active = False
        self.item.save()
        upload = SimpleUploadedFile('catalogue.csv', b'Category,Item\nOffice,Paper\n', content_type='text/csv')
        result = self.upload_file(upload)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['status'], 'No new items')
        self.assertEqual(result.data['rows'], [])
        self.assertFalse(CatalogueSubmission.objects.exists())
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertEqual(self.item.code, 'ITM-0099')

    def test_repeated_rows_become_one_item_in_all_uploaded_categories(self):
        result = self.upload('Category,Item,Unit\nOffice,Pencil,Each\nClassroom,Pencil,Each\n')
        self.assertEqual(len(result.data['rows']), 1)
        self.approve(result)
        pencil = CatalogueItem.objects.get(name='Pencil')
        self.assertEqual(set(pencil.categories.values_list('name', flat=True)), {'Office', 'Classroom'})

    def test_conflicting_code_does_not_merge_different_items(self):
        result = self.client.post(reverse('catalogue-submissions'), {'rows': [
            {'category': 'Office', 'name': 'Different item', 'code': self.item.code, 'type': 'goods'}]}, format='json')
        self.assertEqual(result.status_code, 400)
        self.assertFalse(CatalogueSubmission.objects.exists())

    def test_deleting_category_retires_exclusive_items_but_preserves_history(self):
        from requisitions.models import Requisition, RequisitionItem
        from audit.models import AuditLog
        req = Requisition.objects.create(requester=self.finance, title='Historical request')
        line = RequisitionItem.objects.create(requisition=req, catalogue_item=self.item, quantity=1)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.item.refresh_from_db()
        line.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertEqual(line.catalogue_item_id, self.item.pk)
        self.assertFalse(CatalogueCategory.objects.filter(pk=self.office.pk).exists())
        self.assertTrue(AuditLog.objects.filter(actor=self.admin, action='delete', object_type='catalogue.CatalogueCategory').exists())
        self.assertEqual(self.client.get(reverse('catalogue-item-list')).data['count'], 0)

    def test_shared_item_keeps_its_code_and_moves_primary_to_remaining_category(self):
        self.item.categories.add(self.classroom)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.item.refresh_from_db()
        self.assertTrue(self.item.is_active)
        self.assertEqual(self.item.code, 'ITM-0099')
        self.assertEqual(self.item.category_record, self.classroom)
        self.assertEqual(self.item.category, 'Classroom')
        self.assertEqual(list(self.item.categories.values_list('name', flat=True)), ['Classroom'])
        self.assertEqual(self.client.get(reverse('catalogue-item-list'), {'category': 'Office'}).data['count'], 0)
        self.assertEqual(self.client.get(reverse('catalogue-item-list'), {'category': 'Classroom'}).data['count'], 1)
        self.assertEqual(self.client.delete(reverse('frontend-category-detail', args=[self.classroom.pk])).status_code, 204)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)

    def test_legacy_text_category_membership_is_removed(self):
        self.item.categories.clear()
        self.item.category_record = None
        self.item.save()
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)

    def test_upload_does_not_restore_deleted_category_by_reusing_an_old_item(self):
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        result = self.upload('Category,Item,Unit\nOffice,Paper,Each\nOffice,New item,Each\n')
        self.assertFalse(CatalogueCategory.objects.filter(name='Office').exists())
        self.approve(result)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.assertEqual(self.item.code, 'ITM-0099')
        self.assertEqual(CatalogueItem.objects.count(), 2)
        self.assertEqual(list(self.item.categories.values_list('name', flat=True)), [])
        self.assertEqual(list(CatalogueItem.objects.get(name='New item').categories.values_list('name', flat=True)), ['Office'])

    def test_only_active_system_admin_may_delete_category(self):
        for role in ['Finance', 'General User', 'Department Head', 'CFO', 'Budget Holder', 'Supplier']:
            self.finance.groups.set([Group.objects.get_or_create(name=role)[0]])
            self.client.force_authenticate(self.finance)
            self.assertEqual(self.client.delete(self.url).status_code, 403, role)
        self.admin.is_active = False
        self.admin.save()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(self.url).status_code, 403)
        self.office.refresh_from_db()
        self.assertTrue(self.office.is_active)

    def test_pending_item_edit_cannot_restore_a_deleted_membership(self):
        result = self.client.post(reverse('catalogue-submissions'), {'rows': [{
            'item_id': self.item.pk, 'name': self.item.name, 'code': self.item.code,
            'category': 'Classroom', 'type': 'goods', 'unit': 'Each'}]}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.client.force_authenticate(self.finance)
        result = self.client.post(reverse('catalogue-review', args=[result.data['id']]), {'decision': 'approve'})
        self.assertEqual(result.status_code, 400)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)

    def test_upload_skips_matching_codes_even_if_name_differs(self):
        result = self.upload('Category,Item,Code,Unit\nClassroom,Different name,ITM-0099,Each\nClassroom,New item,,Each\n')
        self.assertEqual([row['name'] for row in result.data['rows']], ['New item'])
        self.approve(result)
        self.item.refresh_from_db()
        self.assertEqual(self.item.name, 'Paper')
        self.assertEqual(set(self.item.categories.values_list('name', flat=True)), {'Office'})

    def test_upload_skips_pending_items_and_sends_other_new_items(self):
        self.upload('Category,Item,Unit\nOffice,Pencil,Each\n')
        result = self.upload('Category,Item,Unit\nClassroom,pencil,Each\nClassroom,Chalk,Each\n')
        self.assertEqual([row['name'] for row in result.data['rows']], ['Chalk'])
        self.approve(result)
        self.assertEqual(CatalogueItem.objects.filter(name='Chalk').count(), 1)
        self.assertFalse(CatalogueItem.objects.filter(name='Pencil').exists())

    def test_preview_shows_only_new_items_and_does_not_create_a_submission(self):
        upload = SimpleUploadedFile('catalogue.csv', b'Category,Item,Unit\nClassroom,PAPER,Each\nClassroom,Chalk,Each\n')
        result = self.client.post(reverse('catalogue-submissions'), {'file': upload, 'action': 'preview'}, format='multipart')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual([row['name'] for row in result.data['rows']], ['Chalk'])
        self.assertTrue(any('Skipped 1' in message for message in result.data['import_report']))
        self.assertFalse(CatalogueSubmission.objects.exists())

    def test_xlsx_skips_existing_items_and_keeps_new_items(self):
        from io import BytesIO
        from openpyxl import Workbook
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['Category', 'Item', 'Unit'])
        sheet.append(['Classroom', 'Paper', 'Each'])
        sheet.append(['Classroom', 'Chalk', 'Each'])
        stream = BytesIO()
        workbook.save(stream)
        upload = SimpleUploadedFile('catalogue.xlsx', stream.getvalue())
        result = self.upload_file(upload)
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual([row['name'] for row in result.data['rows']], ['Chalk'])
