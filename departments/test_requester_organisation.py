from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import Campus, CostCenter, Department, DepartmentMembership
from audit.models import AuditLog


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


class UserOrganisationAssignmentTests(APITestCase):
    lookup = RequesterOrganisationTests.lookup

    def setUp(self):
        RequesterOrganisationTests.setUp(self)
        self.admin = get_user_model().objects.create_user(username='admin', is_staff=True)
        self.path = f'/api/user-organisation-assignments/{self.user.pk}/'
        self.client.force_authenticate(self.admin)

    def assign(self, school=None, department=None):
        return self.client.patch(self.path, {
            'school': (school or self.school).pk,
            'department': (department or self.department).pk,
        }, format='json')

    def test_assignment_fills_school_and_department_and_is_audited(self):
        school = Campus.objects.create(name='Other school', code='OTHER')
        self.department.campuses.add(school)
        response = self.assign()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['username'], self.user.username)
        audit = AuditLog.objects.filter(actor=self.admin, object_type='departments.DepartmentMembership').latest('id')
        self.assertEqual(audit.action, AuditLog.Action.CREATE)
        self.assertEqual(audit.changes['school']['to'], self.school.pk)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.lookup()['campus'], 'Kibuli')
        self.assertEqual(self.lookup()['department'], str(self.department.pk))

    def test_reassignment_replaces_previous_primary_and_keeps_roles(self):
        from django.contrib.auth.models import Group
        self.user.groups.add(Group.objects.create(name='General User'))
        self.assertEqual(self.assign().status_code, 200)
        other = Department.objects.create(name='Catering', code='CAT', campus='Kibuli')
        self.assertEqual(self.assign(department=other).status_code, 200)
        old = DepartmentMembership.objects.get(user=self.user, department=self.department)
        self.assertFalse(old.is_active)
        self.assertFalse(old.is_primary)
        self.assertEqual(DepartmentMembership.objects.filter(user=self.user, is_primary=True, is_active=True).count(), 1)
        self.assertEqual(list(self.user.groups.values_list('name', flat=True)), ['General User'])
        self.client.force_authenticate(self.user)
        self.assertEqual(self.lookup()['department'], str(other.pk))

    def test_reuses_existing_membership_without_duplicates(self):
        DepartmentMembership.objects.create(user=self.user, department=self.department, is_active=False)
        self.assertEqual(self.assign().status_code, 200)
        self.assertEqual(self.assign().status_code, 200)
        self.assertEqual(DepartmentMembership.objects.filter(user=self.user).count(), 1)

    def test_school_and_department_must_match_and_failed_change_preserves_assignment(self):
        self.assign()
        other = Campus.objects.create(name='Other school', code='OTH')
        self.assertEqual(self.assign(school=other).status_code, 400)
        self.assertEqual(DepartmentMembership.objects.get(user=self.user, is_primary=True).school_id, self.school.pk)

    def test_only_admin_can_list_or_change_assignments(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.assign().status_code, 403)
        self.assertEqual(self.client.get('/api/user-organisation-assignments/').status_code, 403)
        self.assertFalse(DepartmentMembership.objects.exists())

    def test_inactive_or_pending_organisation_cannot_be_assigned(self):
        self.department.activation_pending = True
        self.department.save()
        self.assertEqual(self.assign().status_code, 400)
        self.department.activation_pending = False
        self.department.save()
        self.school.is_active = False
        self.school.save()
        self.assertEqual(self.assign().status_code, 400)

    def test_list_includes_existing_users_and_saved_assignment(self):
        self.assign()
        response = self.client.get('/api/user-organisation-assignments/')
        self.assertEqual(response.status_code, 200)
        entry = next(row for row in response.data if row['id'] == self.user.pk)
        self.assertEqual(entry['school_name'], 'Kibuli')
        self.assertEqual(entry['department_name'], 'Science')
        self.assertEqual(self.client.get(self.path).status_code, 200)
        self.assertEqual(self.client.patch('/api/user-organisation-assignments/', {}, format='json').status_code, 405)

    def test_invalidated_primary_is_not_silently_replaced_by_another_department(self):
        self.assign()
        self.department.is_active = False
        self.department.save()
        other = Department.objects.create(name='Other', code='OTH', campus='Kibuli', head=self.user)
        self.client.force_authenticate(self.user)
        self.assertEqual(self.lookup()['department'], '')
