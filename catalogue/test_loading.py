"""Catalogue page size and category count query regressions."""
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APITestCase

from .models import CatalogueCategory, CatalogueItem


class CatalogueLoadingTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(get_user_model().objects.create_user(username='catalogue-loading', is_staff=True))

    def test_category_counts_use_constant_queries_and_keep_shared_and_legacy_items(self):
        categories = [CatalogueCategory.objects.create(name=f'Category {i:02}', code=f'PERF-{i}', type='goods') for i in range(30)]
        shared = CatalogueItem.objects.create(name='Shared', category=categories[0].name)
        shared.categories.add(categories[0], categories[1])
        CatalogueItem.objects.create(name='Legacy', category=categories[0].name)
        CatalogueItem.objects.create(name='Inactive', category=categories[0].name, is_active=False)
        CatalogueItem.objects.create(name='Pending', category=categories[0].name, review_status='Submitted to Finance')
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse('frontend-category-list'), {'page_size': 500})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['results']), 30)
        catalogue_queries = [query['sql'] for query in queries if 'FROM "catalogue_' in query['sql']]
        # One page count and one annotated category query, independent of page size.
        self.assertEqual(len(catalogue_queries), 2, catalogue_queries)
        counts = {row['name']: row['itemCount'] for row in response.data['results']}
        self.assertEqual(counts[categories[0].name], 2)
        self.assertEqual(counts[categories[1].name], 1)
        self.assertEqual(counts[categories[2].name], 0)

    def test_large_catalogue_batches_preserve_every_item_across_pages(self):
        CatalogueItem.objects.bulk_create([CatalogueItem(name=f'Item {i:04}') for i in range(1005)])
        url = reverse('catalogue-item-list')
        first = self.client.get(url, {'page_size': 500})
        second = self.client.get(url, {'page_size': 500, 'page': 2})
        third = self.client.get(url, {'page_size': 500, 'page': 3})
        self.assertEqual([len(page.data['results']) for page in (first, second, third)], [500, 500, 5])
        ids = [row['id'] for page in (first, second, third) for row in page.data['results']]
        self.assertEqual(len(set(ids)), 1005)
        self.assertIsNone(third.data['next'])
        self.assertEqual(len(self.client.get(url, {'page_size': 10000}).data['results']), 1000)
