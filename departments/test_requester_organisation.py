from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import Campus, CostCenter, Department, DepartmentMembership


class RequesterOrganisationTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='requester')
        self.client.force_authenticate(self.user)
        self.school = Campus.objects.create(name='Kibuli', code='KIB')
        self.department = Department.objects.create(name='Science', code='SCI', campus='Kibuli')
        self.department.campuses.add(self.school)

    def lookup(self):
        response = self.client.get('/api/requisition-lookups/requester/')
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_head_and_member_receive_their_assignment(self):
        self.department.head = self.user
        self.department.save()
        self.assertEqual(self.lookup()['department'], str(self.department.pk))
        self.department.head = None
        self.department.save()
        DepartmentMembership.objects.create(user=self.user, department=self.department)
        result = self.lookup()
        self.assertEqual(result['campus'], 'Kibuli')
        self.assertEqual(result['department_name'], 'Science')

    def test_unassigned_user_is_not_assigned_another_users_department(self):
        self.assertEqual(self.lookup()['department'], '')
        self.assertTrue(self.lookup()['message'])

    def test_inactive_membership_is_ignored(self):
        DepartmentMembership.objects.create(user=self.user, department=self.department, is_active=False)
        self.assertEqual(self.lookup()['department'], '')

    def test_cost_centre_owner_can_resolve_department(self):
        CostCenter.objects.create(name='Lab', code='LAB', department=self.department, owner=self.user)
        self.assertEqual(self.lookup()['department'], str(self.department.pk))

    def test_multiple_schools_or_departments_are_not_guessed(self):
        DepartmentMembership.objects.create(user=self.user, department=self.department)
        self.department.campuses.add(Campus.objects.create(name='Other school', code='OTHER'))
        self.assertEqual(self.lookup()['campus'], '')
        other = Department.objects.create(name='Other department', code='OTH')
        DepartmentMembership.objects.create(user=self.user, department=other)
        self.assertEqual(self.lookup()['department'], '')

    def test_login_is_required(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get('/api/requisition-lookups/requester/').status_code, (401, 403))
