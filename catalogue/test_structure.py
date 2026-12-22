from datetime import timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from openpyxl import Workbook
from rest_framework.test import APITestCase

from departments.models import Department, DepartmentMembership, School
from requisitions.models import Requisition, RequisitionItem
from requisitions.services import submittable_errors
from .availability import items_for, request_pairs, validate_availability
from .models import CatalogueCategory, CatalogueItem, CategoryAvailability, ItemAvailability, ReviewerCategory
from .services import extract_rows, published_items
from .usage import with_usage
from .testing_helpers import route_test_rows


class CatalogueStructureTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='requester')
        self.admin = get_user_model().objects.create_user(username='admin', is_staff=True)
        self.school = School.objects.create(name='Kibuli', code='KIB')
        self.other = School.objects.create(name='Buwaate', code='BUW')
        self.department = Department.objects.create(name='Science', code='SCI', campus='Kibuli')
        self.reviewer_category = ReviewerCategory.objects.create(
            name='Catalogue test category', department=self.department,
        )
        self.department.campuses.add(self.school, self.other)
        DepartmentMembership.objects.create(user=self.user, department=self.department,
                                            school=self.school, is_primary=True)
        self.category = CatalogueCategory.objects.create(name='Lab supplies', code='CAT-0001', type='goods')
        self.item = CatalogueItem.objects.create(name='Beaker', code='ITM-0001', unit='Piece',
                                                category=self.category.name, category_record=self.category,
                                                procurement_class='academic', reviewer_category=self.reviewer_category)
        self.item.categories.add(self.category)
        self.client.force_authenticate(self.user)

    def test_school_department_pairs_do_not_create_cross_school_access(self):
        ItemAvailability.objects.create(item=self.item, school=self.other, department=self.department)
        response = self.client.get('/api/catalogue/items/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 0)
        self.assertEqual(self.client.get(f'/api/catalogue/items/{self.item.pk}/').status_code, 404)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get('/api/catalogue/items/').data['count'], 1)
        self.assertEqual(self.client.get('/api/catalogue/items/?for_request=true').data['count'], 0)

    def test_category_restrictions_inherit_and_shared_categories_are_not_hidden(self):
        CategoryAvailability.objects.create(category=self.category, school=self.other)
        self.assertEqual(self.client.get('/api/catalogue/items/').data['count'], 0)
        self.assertEqual(self.client.get('/api/frontend/categories/').data['count'], 0)
        shared = CatalogueCategory.objects.create(name='Shared', code='CAT-0002', type='goods')
        self.item.categories.add(shared)
        response = self.client.get('/api/catalogue/items/')
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['categories'], ['Shared'])

    def test_school_scoped_finance_user_sees_only_their_school_and_shared_items(self):
        from django.contrib.auth.models import Group
        self.user.groups.add(Group.objects.create(name='Finance'))
        restricted = CatalogueItem.objects.create(name='Other school only', code='ITM-OTHER', unit='Piece', category_record=self.category)
        restricted.categories.add(self.category)
        ItemAvailability.objects.create(item=restricted, school=self.other)
        names = {item['name'] for item in self.client.get('/api/catalogue/items/').data['results']}
        self.assertIn('Beaker', names)
        self.assertNotIn('Other school only', names)
        self.assertEqual(self.client.get(f'/api/catalogue/items/{restricted.pk}/').status_code, 404)

    def test_item_and_category_must_match_the_same_school(self):
        ItemAvailability.objects.create(item=self.item, school=self.school)
        CategoryAvailability.objects.create(category=self.category, school=self.other)
        self.assertFalse(items_for(published_items(), [(self.school.pk, self.department.pk), (self.other.pk, self.department.pk)]).exists())

    def test_nursery_user_sees_nursery_and_shared_but_not_primary(self):
        self.school.school_type = 'nursery'
        self.school.save(update_fields=['school_type'])
        nursery = CatalogueItem.objects.create(name='Nursery', code='ITM-N', unit='Piece', category_record=self.category, school_types=['nursery'])
        primary = CatalogueItem.objects.create(name='Primary', code='ITM-P', unit='Piece', category_record=self.category, school_types=['primary'])
        nursery.categories.add(self.category)
        primary.categories.add(self.category)
        for url in ['/api/catalogue/items/', '/api/catalogue/items/?for_request=true', '/api/frontend/catalogue/']:
            data = self.client.get(url).data
            rows = data.get('results', data) if isinstance(data, dict) else data
            self.assertEqual({row['name'] for row in rows}, {'Beaker', 'Nursery'})

    def test_request_form_lists_only_the_selected_schools_items(self):
        from departments.models import Shop
        # The requester belongs to a nursery and an international school.
        self.school.school_type = 'nursery'
        self.school.save(update_fields=['school_type'])
        international = School.objects.create(name='International', code='INT', school_type='international')
        DepartmentMembership.objects.create(user=self.user, school=international)
        nursery = CatalogueItem.objects.create(name='Nursery', code='ITM-N', unit='Piece', category_record=self.category, school_types=['nursery'])
        nursery.categories.add(self.category)
        nursery_only = CatalogueCategory.objects.create(name='Nursery only', code='CAT-N', type='goods', school_types=['nursery'])

        def names(url):
            data = self.client.get(url).data
            return {row['name'] for row in (data.get('results', data) if isinstance(data, dict) else data)}

        items = '/api/catalogue/items/?for_request=true'
        categories = '/api/frontend/categories/?for_request=true'
        # Without a school: everything any of the user's schools may order.
        self.assertEqual(names(items), {'Beaker', 'Nursery'})
        self.assertEqual(names(f'{items}&school={self.school.pk}'), {'Beaker', 'Nursery'})
        self.assertEqual(names(f'{items}&school={international.pk}'), {'Beaker'})
        self.assertIn(nursery_only.name, names(f'{categories}&school={self.school.pk}'))
        self.assertNotIn(nursery_only.name, names(f'{categories}&school={international.pk}'))
        # A school the user is not assigned to, or a malformed value, shows nothing.
        self.assertEqual(names(f'{items}&school={self.other.pk}'), set())
        self.assertEqual(names(f'{items}&school=abc'), set())
        # A shop sees only items shared without school restrictions.
        shop = Shop.objects.create(name='Uniform shop')
        DepartmentMembership.objects.create(user=self.user, shop=shop)
        self.assertEqual(names(f'{items}&shop={shop.pk}'), {'Beaker'})

    def test_nursery_user_cannot_list_or_open_primary_categories(self):
        self.school.school_type = 'nursery'
        self.school.save(update_fields=['school_type'])
        primary = CatalogueCategory.objects.create(name='Primary only', code='CAT-PRIMARY', type='goods', school_types=['primary'])
        names = {row['name'] for row in self.client.get('/api/frontend/categories/?for_request=true').data['results']}
        self.assertIn(self.category.name, names)
        self.assertNotIn(primary.name, names)
        self.assertEqual(self.client.get(f'/api/frontend/categories/{primary.pk}/?for_request=true').status_code, 404)

    def test_direct_request_and_stale_draft_cannot_bypass_availability(self):
        request = Requisition.objects.create(requester=self.user, department=self.department,
                                             school=self.school, title='Lab', request_type='goods')
        RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=2)
        ItemAvailability.objects.create(item=self.item, school=self.other)
        payload = {'title': 'Lab', 'department': self.department.pk, 'campus': self.school.name,
                   'request_type': 'goods', 'items': [{'catalogue_item': self.item.pk, 'quantity': 2}]}
        response = self.client.post('/api/requisitions/my/', payload, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('items', response.data)
        self.assertIn('items', submittable_errors(request))

    def test_units_and_usage_come_from_catalogue_and_submitted_requests(self):
        now = timezone.now()
        for index in range(5):
            request = Requisition.objects.create(requester=self.user, title=f'Request {index}',
                status='SUBMITTED', submitted_at=now - timedelta(days=index))
            RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=3)
            RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=2)
        for status, age in [('DRAFT', 1), ('REJECTED', 1), ('SUBMITTED', 91)]:
            request = Requisition.objects.create(requester=self.user, title=status, status=status,
                                                 submitted_at=now - timedelta(days=age))
            RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=100)
        item = with_usage(published_items(), now=now).get(pk=self.item.pk)
        self.assertEqual((item.request_count, item.requested_quantity), (5, 25))
        response = self.client.get('/api/catalogue/items/').data['results'][0]
        self.assertEqual(response['usage'], 'High')
        self.assertEqual(response['unit'], 'Piece')

    def test_invalid_department_school_pair_is_rejected(self):
        from rest_framework.exceptions import ValidationError
        outside = Department.objects.create(name='Outside', code='OUT', campus='Elsewhere')
        with self.assertRaises(ValidationError):
            validate_availability([{'school': self.school.pk, 'department': outside.pk}])

    def test_import_reads_units_without_importing_quantities(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Unit of measure', 'Quantity'])
        book.active.append(['Lab supplies', 'Test tube', 'Pcs', 500])
        stream = BytesIO()
        book.save(stream)
        rows = extract_rows(SimpleUploadedFile('catalogue.xlsx', stream.getvalue()))
        self.assertEqual(rows[0]['unit'], 'Piece')
        self.assertNotIn('quantity', rows[0])

    def test_finance_publication_preserves_units_and_paired_availability(self):
        from django.contrib.auth.models import Group
        from rest_framework.test import APIRequestFactory
        from .services import submit_catalogue, review_catalogue
        finance = get_user_model().objects.create_user(username='finance')
        finance.groups.add(Group.objects.create(name='Finance'))
        factory = APIRequestFactory()
        request = factory.post('/api/catalogue/submissions/')
        request.user = self.admin
        submission = submit_catalogue(request, route_test_rows([
            {'name': 'Measuring cylinder', 'category': self.category.name, 'type': 'goods', 'unit': 'Pcs',
             'availability': [{'school': self.school.pk, 'department': self.department.pk}]},
            {'name': '', 'category': 'School resources', 'type': 'goods',
             'availability': [{'school': self.school.pk, 'department': None}]},
        ], self.reviewer_category))
        self.assertFalse(CatalogueItem.objects.filter(name='Measuring cylinder').exists())
        request = factory.post('/api/catalogue/submissions/review/')
        request.user = finance
        review_catalogue(request, submission.pk, 'approve', '')
        item = CatalogueItem.objects.get(name='Measuring cylinder')
        self.assertEqual(item.unit, 'Piece')
        self.assertTrue(item.code.startswith('ITM-'))
        self.assertEqual(list(item.availability.values_list('school_id', 'department_id')),
                         [(self.school.pk, self.department.pk)])
        category = CatalogueCategory.objects.get(name='School resources')
        self.assertEqual(list(category.availability.values_list('school_id', 'department_id')),
                         [(self.school.pk, None)])

    def test_excel_school_columns_keep_multiple_assignments(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Unit', 'School', 'Department'])
        book.active.append([self.category.name, 'Test tube', 'Pcs', self.school.code, self.department.code])
        book.active.append([self.category.name, 'Test tube', 'Pieces', self.other.code, self.department.code])
        stream = BytesIO()
        book.save(stream)
        rows = extract_rows(SimpleUploadedFile('catalogue.xlsx', stream.getvalue()))
        self.assertEqual(len(rows), 1)
        self.assertEqual({(row['school'], row['department']) for row in rows[0]['availability']},
                         {(self.school.pk, self.department.pk), (self.other.pk, self.department.pk)})
