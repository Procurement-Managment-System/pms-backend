from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APITestCase

from .models import CatalogueCategory, CatalogueItem, CatalogueSubmission


class ImportAndCategoryDeletionTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_user('category-admin', is_staff=True)
        self.finance = users.create_user('category-finance')
        self.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.office = CatalogueCategory.objects.create(name='Office', code='CAT-O', type='goods')
        self.classroom = CatalogueCategory.objects.create(name='Classroom', code='CAT-C', type='goods')
        self.item = CatalogueItem.objects.create(name='Paper', code='ITM-0099', description='Saved description',
            category='Office', category_record=self.office)
        self.item.categories.add(self.office)
        self.url = reverse('frontend-category-detail', args=[self.office.pk])
        self.client.force_authenticate(self.admin)

    def upload(self, contents):
        upload = SimpleUploadedFile('catalogue.csv', contents.encode(), content_type='text/csv')
        result = self.client.post(reverse('catalogue-submissions'), {'file': upload}, format='multipart')
        self.assertEqual(result.status_code, 201, result.data)
        return result

    def approve(self, result):
        self.client.force_authenticate(self.finance)
        result = self.client.post(reverse('catalogue-review', args=[result.data['id']]), {'decision': 'approve'})
        self.assertEqual(result.status_code, 200, result.data)

    def test_upload_reuses_item_and_code_and_adds_categories_only_after_approval(self):
        result = self.upload('Category,Item,Description\nClassroom,paper,Uploaded description\nClassroom,Pencil,New item\n')
        self.assertEqual(result.data['rows'][0]['item_id'], self.item.pk)
        self.assertEqual(result.data['rows'][0]['code'], self.item.code)
        self.assertEqual(set(self.item.categories.values_list('name', flat=True)), {'Office'})
        self.approve(result)
        self.item.refresh_from_db()
        self.assertEqual(CatalogueItem.objects.filter(name__iexact='paper').count(), 1)
        self.assertEqual(self.item.code, 'ITM-0099')
        self.assertEqual(self.item.description, 'Saved description')
        self.assertEqual(set(self.item.categories.values_list('name', flat=True)), {'Office', 'Classroom'})
        self.assertTrue(CatalogueItem.objects.filter(name='Pencil').exists())

    def test_removed_item_can_be_reintroduced_with_same_code_after_finance_approval(self):
        self.item.is_active = False
        self.item.save()
        result = self.upload('Category,Item\nOffice,Paper\n')
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)
        self.approve(result)
        self.item.refresh_from_db()
        self.assertTrue(self.item.is_active)
        self.assertEqual(self.item.code, 'ITM-0099')

    def test_repeated_rows_become_one_item_in_all_uploaded_categories(self):
        result = self.upload('Category,Item\nOffice,Pencil\nClassroom,Pencil\n')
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

    def test_deleted_category_can_be_uploaded_again_without_duplicate_item_or_new_item_code(self):
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        result = self.upload('Category,Item\nOffice,Paper\n')
        self.assertFalse(CatalogueCategory.objects.filter(name='Office').exists())
        self.approve(result)
        self.item.refresh_from_db()
        self.assertTrue(self.item.is_active)
        self.assertEqual(self.item.code, 'ITM-0099')
        self.assertEqual(CatalogueItem.objects.count(), 1)
        self.assertEqual(list(self.item.categories.values_list('name', flat=True)), ['Office'])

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
        result = self.upload('Category,Item\nClassroom,Paper\n')
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.client.force_authenticate(self.finance)
        result = self.client.post(reverse('catalogue-review', args=[result.data['id']]), {'decision': 'approve'})
        self.assertEqual(result.status_code, 400)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)
