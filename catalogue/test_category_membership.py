from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import reverse
from rest_framework.test import APITestCase

from .models import CatalogueItem, CatalogueCategory
from .testing_helpers import create_test_reviewer_category, route_test_rows


class CategoryMembershipTests(APITestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user('membership-admin', is_staff=True)
        self.finance = get_user_model().objects.create_user('membership-finance')
        self.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.reviewer_category = create_test_reviewer_category()
        self.rows = route_test_rows([{'name': 'Shared pens', 'category': 'Office',
                      'categories': ['Office', 'Classroom'], 'type': 'goods', 'unit': 'Each'}],
                                    self.reviewer_category)

    def submit(self, rows=None):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            reverse('catalogue-submissions'),
            {'rows': route_test_rows(rows or self.rows, self.reviewer_category)},
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def approve(self, submission):
        self.client.force_authenticate(self.finance)
        return self.client.post(reverse('catalogue-review', args=[submission['id']]), {'decision': 'approve'})

    def test_one_item_published_in_both_categories_only_after_approval(self):
        submission = self.submit()
        self.assertFalse(CatalogueItem.objects.exists())
        self.assertFalse(CatalogueCategory.objects.exists())
        response = self.approve(submission)
        self.assertEqual(response.status_code, 200, response.data)
        item = CatalogueItem.objects.get()
        self.assertEqual(set(item.categories.values_list('name', flat=True)), {'Office', 'Classroom'})
        for category in ['Office', 'Classroom']:
            response = self.client.get(reverse('catalogue-item-list'), {'category': category})
            self.assertEqual(response.data['count'], 1)
            self.assertEqual(response.data['results'][0]['id'], item.pk)
            self.assertEqual(set(response.data['results'][0]['categories']), {'Office', 'Classroom'})
        self.assertEqual(self.client.get(reverse('catalogue-item-list')).data['count'], 1)
        response = self.client.get(reverse('catalogue-item-list'), {'search': 'Classroom'})
        self.assertEqual(response.data['count'], 1)
        response = self.client.get(reverse('frontend-category-list'))
        records = response.data.get('results', []) if isinstance(response.data, dict) else response.data
        self.assertEqual({record['name']: record['itemCount'] for record in records}, {'Office': 1, 'Classroom': 1})

    def test_rejection_does_not_publish_category_links(self):
        submission = self.submit()
        self.client.force_authenticate(self.finance)
        response = self.client.post(reverse('catalogue-review', args=[submission['id']]), {'decision': 'reject', 'note': 'Check grouping'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CatalogueItem.objects.exists())
        self.assertFalse(CatalogueCategory.objects.exists())

    def test_inactive_or_wrong_type_additional_category_is_rejected(self):
        category = CatalogueCategory.objects.create(name='Classroom', code='CAT-TEST', type='services')
        self.client.force_authenticate(self.admin)
        for active, kind in [(True, 'services'), (False, 'goods')]:
            category.is_active = active
            category.type = kind
            category.save()
            response = self.client.post(reverse('catalogue-submissions'), {'rows': self.rows}, format='json')
            self.assertEqual(response.status_code, 400)

    def test_item_remains_available_in_other_active_category(self):
        self.assertEqual(self.approve(self.submit()).status_code, 200)
        CatalogueCategory.objects.filter(name='Office').update(is_active=False)
        response = self.client.get(reverse('catalogue-item-list'), {'category': 'Classroom'})
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['categories'], ['Classroom'])
        self.assertEqual(self.client.get(reverse('catalogue-item-list'), {'category': 'Office'}).data['count'], 0)

    def test_edit_replaces_memberships_after_finance_approval(self):
        self.assertEqual(self.approve(self.submit()).status_code, 200)
        item = CatalogueItem.objects.get()
        rows = [{'item_id': item.pk, 'name': item.name, 'category': 'Office',
                 'categories': ['Office', 'Library'], 'type': 'goods', 'code': item.code}]
        submission = self.submit(rows)
        self.assertEqual(set(item.categories.values_list('name', flat=True)), {'Office', 'Classroom'})
        response = self.approve(submission)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(CatalogueItem.objects.count(), 1)
        self.assertEqual(set(item.categories.values_list('name', flat=True)), {'Office', 'Library'})
