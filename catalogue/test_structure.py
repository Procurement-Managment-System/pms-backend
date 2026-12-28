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
from .availability import items_for
from .models import CatalogueCategory, CatalogueItem, ReviewerCategory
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
                                                category=self.category.name, category_record=self.category)
        self.item.categories.add(self.category)
        self.client.force_authenticate(self.user)

    def test_items_carry_no_school_scope_or_classification(self):
        # Items are open to every school, department and shop, and the request decides its class.
        response = self.client.get('/api/catalogue/items/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 1)
        detail = self.client.get(f'/api/catalogue/items/{self.item.pk}/').data
        for field in ('availability', 'school_types', 'procurement_class', 'classification_depends_on_use'):
            self.assertNotIn(field, detail)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get('/api/catalogue/items/').data['count'], 1)

    def test_categories_carry_no_school_limits(self):
        names = {row['name'] for row in self.client.get('/api/frontend/categories/').data['results']}
        self.assertIn(self.category.name, names)
        detail = self.client.get(f'/api/frontend/categories/{self.category.pk}/').data
        self.assertNotIn('availability', detail)
        self.assertNotIn('school_types', detail)

    def test_school_scoped_finance_user_sees_every_item(self):
        from django.contrib.auth.models import Group
        self.user.groups.add(Group.objects.create(name='Finance'))
        tagged = CatalogueItem.objects.create(name='Other school tag', code='ITM-OTHER', unit='Piece', category_record=self.category)
        tagged.categories.add(self.category)
        names = {item['name'] for item in self.client.get('/api/catalogue/items/').data['results']}
        self.assertEqual(names, {'Beaker', 'Other school tag'})
        self.assertEqual(self.client.get(f'/api/catalogue/items/{tagged.pk}/').status_code, 200)

    def test_system_admin_placed_at_a_school_keeps_the_management_view(self):
        # Placement does not narrow a system administrator's catalogue view.
        DepartmentMembership.objects.create(user=self.admin, department=self.department, school=self.school)
        self.category.is_active = False
        self.category.save(update_fields=['is_active'])

        def category_names():
            return {row['name'] for row in self.client.get('/api/frontend/categories/').data['results']}

        self.assertNotIn(self.category.name, category_names())
        self.client.force_authenticate(self.admin)
        self.assertIn(self.category.name, category_names())

    def test_an_inactive_category_hides_its_items(self):
        self.category.is_active = False
        self.category.save(update_fields=['is_active'])
        self.assertFalse(items_for(published_items(), [(self.school.pk, self.department.pk)]).exists())

    def test_every_item_is_listed_for_any_school(self):
        self.school.school_type = 'nursery'
        self.school.save(update_fields=['school_type'])
        nursery = CatalogueItem.objects.create(name='Nursery', code='ITM-N', unit='Piece', category_record=self.category)
        primary = CatalogueItem.objects.create(name='Primary', code='ITM-P', unit='Piece', category_record=self.category)
        nursery.categories.add(self.category)
        primary.categories.add(self.category)
        for url in ['/api/catalogue/items/', '/api/catalogue/items/?for_request=true', '/api/frontend/catalogue/']:
            data = self.client.get(url).data
            rows = data.get('results', data) if isinstance(data, dict) else data
            self.assertEqual({row['name'] for row in rows}, {'Beaker', 'Nursery', 'Primary'})

    def test_request_form_lists_every_item_for_any_assigned_destination(self):
        from departments.models import Shop
        self.school.school_type = 'nursery'
        self.school.save(update_fields=['school_type'])
        international = School.objects.create(name='International', code='INT', school_type='international')
        DepartmentMembership.objects.create(user=self.user, school=international)
        nursery = CatalogueItem.objects.create(name='Nursery', code='ITM-N', unit='Piece', category_record=self.category)
        nursery.categories.add(self.category)

        def names(url):
            data = self.client.get(url).data
            return {row['name'] for row in (data.get('results', data) if isinstance(data, dict) else data)}

        items = '/api/catalogue/items/?for_request=true'
        everything = {'Beaker', 'Nursery'}
        self.assertEqual(names(items), everything)
        self.assertEqual(names(f'{items}&school={self.school.pk}'), everything)
        self.assertEqual(names(f'{items}&school={international.pk}'), everything)
        # A school the user is not assigned to, or a malformed value, still shows nothing.
        self.assertEqual(names(f'{items}&school={self.other.pk}'), set())
        self.assertEqual(names(f'{items}&school=abc'), set())
        shop = Shop.objects.create(name='Uniform shop')
        DepartmentMembership.objects.create(user=self.user, shop=shop)
        self.assertEqual(names(f'{items}&shop={shop.pk}'), everything)

    def test_every_school_lists_and_opens_every_active_category(self):
        self.school.school_type = 'nursery'
        self.school.save(update_fields=['school_type'])
        other = CatalogueCategory.objects.create(name='Science', code='CAT-SCIENCE', type='goods')
        names = {row['name'] for row in self.client.get('/api/frontend/categories/?for_request=true').data['results']}
        self.assertIn(self.category.name, names)
        self.assertIn(other.name, names)
        self.assertEqual(self.client.get(f'/api/frontend/categories/{other.pk}/?for_request=true').status_code, 200)

    def test_direct_request_accepts_any_catalogue_item(self):
        request = Requisition.objects.create(requester=self.user, department=self.department,
                                             school=self.school, title='Lab', request_type='goods')
        RequisitionItem.objects.create(requisition=request, catalogue_item=self.item, quantity=2)
        payload = {'title': 'Lab', 'department': self.department.pk, 'campus': self.school.name,
                   'request_type': 'goods', 'items': [{'catalogue_item': self.item.pk, 'quantity': 2}]}
        response = self.client.post('/api/requisitions/my/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['items'][0]['catalogue_item_code'], 'ITM-0001')
        self.assertNotIn('items', submittable_errors(request))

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

    def test_import_reads_units_without_importing_quantities(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Unit of measure', 'Quantity'])
        book.active.append(['Lab supplies', 'Test tube', 'Pcs', 500])
        stream = BytesIO()
        book.save(stream)
        rows = extract_rows(SimpleUploadedFile('catalogue.xlsx', stream.getvalue()))
        self.assertEqual(rows[0]['unit'], 'Piece')
        self.assertNotIn('quantity', rows[0])

    def test_finance_publication_preserves_units(self):
        from django.contrib.auth.models import Group
        from rest_framework.test import APIRequestFactory
        from .services import submit_catalogue, review_catalogue
        finance = get_user_model().objects.create_user(username='finance')
        finance.groups.add(Group.objects.create(name='Finance'))
        factory = APIRequestFactory()
        request = factory.post('/api/catalogue/submissions/')
        request.user = self.admin
        submission = submit_catalogue(request, route_test_rows([
            {'name': 'Measuring cylinder', 'category': self.category.name, 'type': 'goods', 'unit': 'Pcs'},
            {'name': '', 'category': 'School resources', 'type': 'goods'},
        ], self.reviewer_category))
        self.assertFalse(CatalogueItem.objects.filter(name='Measuring cylinder').exists())
        request = factory.post('/api/catalogue/submissions/review/')
        request.user = finance
        review_catalogue(request, submission.pk, 'approve', '')
        item = CatalogueItem.objects.get(name='Measuring cylinder')
        self.assertEqual(item.unit, 'Piece')
        self.assertTrue(item.code.startswith('ITM-'))
        self.assertTrue(CatalogueCategory.objects.filter(name='School resources').exists())

    def test_excel_school_columns_are_ignored(self):
        book = Workbook()
        book.active.append(['Category', 'Item', 'Unit', 'School', 'Department'])
        book.active.append([self.category.name, 'Test tube', 'Pcs', self.school.code, self.department.code])
        book.active.append([self.category.name, 'Test tube', 'Pieces', self.other.code, self.department.code])
        stream = BytesIO()
        book.save(stream)
        rows = extract_rows(SimpleUploadedFile('catalogue.xlsx', stream.getvalue()))
        self.assertEqual(len(rows), 1)
        self.assertNotIn('availability', rows[0])
