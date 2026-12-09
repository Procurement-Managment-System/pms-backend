"""Tests for department management and department-head assignment."""
from io import StringIO

from core.testing import requires_auth

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from audit.models import AuditLog
from .models import Campus, CostCenter, Department

User = get_user_model()


class GreenhillDepartmentSeedCommandTests(TestCase):
    def test_seed_command_creates_all_nine_departments_per_campus(self):
        call_command("seed_greenhill_departments", stdout=StringIO())

        campuses = Campus.objects.in_bulk(field_name="code")
        self.assertEqual(set(campuses), {"KIB", "GIS-KAN", "BUW"})
        self.assertEqual(Department.objects.count(), 27)
        for campus_code, campus_name in (
            ("KIB", "Kibuli"),
            ("GIS-KAN", "GIS Kansanga"),
            ("BUW", "Buwaate"),
        ):
            departments = Department.objects.filter(campus=campus_name)
            self.assertEqual(departments.count(), 9)
            self.assertEqual(
                departments.filter(campuses=campuses[campus_code]).count(), 9
            )
            self.assertFalse(departments.exclude(head__isnull=True).exists())

    def test_seed_command_is_idempotent(self):
        call_command("seed_greenhill_departments", stdout=StringIO())
        call_command("seed_greenhill_departments", stdout=StringIO())

        self.assertEqual(Campus.objects.count(), 3)
        self.assertEqual(Department.objects.count(), 27)

    def test_seed_command_reuses_existing_campus_and_preserves_its_code(self):
        kibuli = Campus.objects.create(name="Kibuli", code="GH-CEN-001")

        call_command("seed_greenhill_departments", stdout=StringIO())

        kibuli.refresh_from_db()
        self.assertEqual(kibuli.code, "GH-CEN-001")
        self.assertEqual(Campus.objects.filter(name="Kibuli").count(), 1)


@override_settings(PMS_OPEN_ACCESS=False)
class AssignedCostCenterTests(APITestCase):
    def setUp(self):
        from django.contrib.auth.models import Group

        self.holder = User.objects.create_user(username="assigned-holder")
        self.holder.groups.add(Group.objects.get_or_create(name="Budget Holder")[0])
        self.other = User.objects.create_user(username="other-holder")
        self.department = Department.objects.create(name="Assigned department", code="ASSIGNED")
        self.foreign_department = Department.objects.create(name="Other department", code="OTHER")
        self.centre = CostCenter.objects.create(name="Owned", code="OWNED", department=self.department, owner=self.holder)
        CostCenter.objects.create(name="Other owner", code="OTHER-OWNER", department=self.foreign_department, owner=self.other)
        CostCenter.objects.create(name="Unassigned", code="UNASSIGNED", department=self.department)
        CostCenter.objects.create(name="Inactive", code="INACTIVE", department=self.department, owner=self.holder, is_active=False)
        inactive_department = Department.objects.create(name="Inactive department", code="INACTIVE", is_active=False)
        CostCenter.objects.create(name="Inactive department centre", code="INACTIVE-DEPT", department=inactive_department, owner=self.holder)
        self.client.force_authenticate(self.holder)

    def test_holder_can_discover_only_own_active_department_assignments(self):
        response = self.client.get("/api/cost-centers/assigned/", {"owner_id": self.other.pk})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([item["id"] for item in response.data["results"]], [self.centre.pk])
        self.assertEqual(response.data["results"][0]["department_id"], self.department.pk)

    def test_no_assignments_returns_empty_list(self):
        self.client.force_authenticate(User.objects.create_user(username="no-assignments"))
        response = self.client.get("/api/cost-centers/assigned/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [])

    def test_overview_reads_work_with_an_actual_budget_holder_session(self):
        self.client.force_authenticate(None)
        self.client.force_login(self.holder)
        session = self.client.get("/api/auth/session/")
        self.assertTrue(session.json()["authenticated"])
        self.assertIn("Budget Holder", session.json()["user"]["roles"])
        for path in (
            "/api/cost-centers/assigned/?page=1",
            "/api/requisitions/review/?page_size=100&page=1",
            f"/api/requisitions/budget/?department={self.department.pk}",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.client.get("/api/cost-centers/").status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_and_inactive_accounts_cannot_read_assignments(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/api/cost-centers/assigned/").status_code, status.HTTP_403_FORBIDDEN)
        self.holder.is_active = False
        self.holder.save(update_fields=["is_active"])
        self.client.force_authenticate(self.holder)
        self.assertEqual(self.client.get("/api/cost-centers/assigned/").status_code, status.HTTP_403_FORBIDDEN)

    def test_assignment_read_does_not_grant_administration_or_write_access(self):
        self.assertEqual(self.client.get("/api/cost-centers/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post("/api/cost-centers/", {}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post("/api/cost-centers/assigned/", {}, format="json").status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        detail = f"/api/cost-centers/{self.centre.pk}/"
        self.assertEqual(self.client.patch(detail, {"name": "Changed"}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(detail).status_code, status.HTTP_403_FORBIDDEN)
        self.centre.refresh_from_db()
        self.assertEqual(self.centre.name, "Owned")

    def test_budget_summary_still_enforces_department_ownership(self):
        response = self.client.get("/api/requisitions/budget/", {"department": self.department.pk})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.get("/api/requisitions/budget/", {"department": self.foreign_department.pk})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class DepartmentSchoolAssignmentTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(User.objects.create_user(username="school-admin", is_staff=True))
        self.first = Campus.objects.create(name="First school", code="FIRST")
        self.second = Campus.objects.create(name="Second school", code="SECOND")
        self.department = Department.objects.create(name="Shared department", code="SHARED", campus=self.first.name)
        self.department.campuses.set([self.first, self.second])

    def test_inactive_schools_are_hidden_from_directory_and_assignment_lookups(self):
        inactive = Campus.objects.create(name="Inactive school", code="INACTIVE", is_active=False)

        campuses = self.client.get("/api/campuses/")
        structure = self.client.get("/api/organisation-structure/schools/")

        self.assertNotIn(inactive.pk, [item["id"] for item in campuses.data["results"]])
        self.assertNotIn(inactive.pk, [item["id"] for item in structure.data])

    def test_department_can_be_assigned_to_multiple_existing_schools(self):
        response = self.client.post("/api/departments/", {
            "name": "New department", "code": "NEW",
            "campus_ids": [self.first.pk, self.second.pk],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertCountEqual(response.data["campus_ids"], [self.first.pk, self.second.pk])
        self.assertEqual(Campus.objects.count(), 2)

    def test_cost_centre_must_belong_to_a_school_assigned_to_its_department(self):
        third = Campus.objects.create(name="Other school", code="OTHER")
        response = self.client.post("/api/cost-centers/", {
            "name": "Centre", "code": "WRONG", "department_id": self.department.pk, "campus": third.name,
        }, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(CostCenter.objects.exists())

    def test_cost_centre_school_cannot_be_removed_from_department(self):
        CostCenter.objects.create(name="Centre", code="CENTRE", department=self.department, campus=self.second.name)
        response = self.client.patch(f"/api/departments/{self.department.pk}/", {
            "campus_ids": [self.first.pk],
        }, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.department.campuses.count(), 2)

    def test_same_cost_centre_name_can_have_separate_department_records(self):
        other = Department.objects.create(name="Other department", code="OTHER-D", campus=self.first.name)
        for department, code in [(self.department, "CENTRE-A"), (other, "CENTRE-B")]:
            response = self.client.post("/api/cost-centers/", {
                "name": "Supplies", "code": code, "department_id": department.pk, "campus": self.first.name,
            }, format="json")
            self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(CostCenter.objects.filter(name="Supplies").count(), 2)

    def test_renaming_school_preserves_department_and_cost_centre_links(self):
        centre = CostCenter.objects.create(name="Existing centre", code="EXISTING", department=self.department, campus=self.first.name)
        response = self.client.patch(f"/api/campuses/{self.first.pk}/", {"name": "Renamed school"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        centre.refresh_from_db()
        self.department.refresh_from_db()
        self.assertEqual(centre.campus, "Renamed school")
        self.assertEqual(self.department.campus, "Renamed school")
        self.assertTrue(self.department.campuses.filter(pk=self.first.pk).exists())


class DepartmentAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="department-admin", password="pass12345", is_staff=True
        )
        self.user = User.objects.create_user(username="department-user", password="pass12345")

    @requires_auth
    def test_department_list_requires_admin(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/departments/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_create_department_and_code_is_normalized(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/departments/",
            {
                "name": "Finance",
                "code": " fin ",
                "campus": "Main Campus",
                "description": "Finance team",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["code"], "FIN")
        self.assertEqual(response.data["campus"], "Main Campus")
        self.assertTrue(Department.objects.filter(code="FIN").exists())

    def test_department_campus_is_returned_after_reload(self):
        department = Department.objects.create(
            name="Finance", code="FIN", campus="Main Campus"
        )
        self.client.force_authenticate(self.admin)

        response = self.client.get(f"/api/departments/{department.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["campus"], "Main Campus")

    def test_admin_can_assign_active_department_head(self):
        department = Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/departments/{department.id}/assign-head/",
            {"user_id": self.user.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        department.refresh_from_db()
        self.assertEqual(department.head, self.user)

    def test_admin_cannot_assign_nonexistent_department_head(self):
        department = Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/departments/{department.id}/assign-head/",
            {"user_id": 999999},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        department.refresh_from_db()
        self.assertIsNone(department.head)

    def test_head_candidate_picker_and_assignment_reject_already_assigned_user(self):
        assigned_department = Department.objects.create(
            name="Existing department", code="EXISTING", head=self.user
        )
        target_department = Department.objects.create(
            name="Target department", code="TARGET"
        )
        available_user = User.objects.create_user(username="available-candidate")
        self.client.force_authenticate(self.admin)

        candidates = self.client.get("/api/department-head-candidates/")
        candidate_ids = {item["id"] for item in candidates.data["results"]}
        self.assertNotIn(self.user.pk, candidate_ids)
        self.assertIn(available_user.pk, candidate_ids)

        response = self.client.post(
            f"/api/departments/{target_department.pk}/assign-head/",
            {"user_id": self.user.pk},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already assigned", response.data["head_id"][0])
        target_department.refresh_from_db()
        assigned_department.refresh_from_db()
        self.assertIsNone(target_department.head)
        self.assertEqual(assigned_department.head, self.user)

    def test_delete_deactivates_department_and_records_audit(self):
        department = Department.objects.create(name="Finance", code="FIN")
        self.client.force_authenticate(self.admin)
        response = self.client.delete(f"/api/departments/{department.id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        department.refresh_from_db()
        self.assertFalse(department.is_active)
        self.assertTrue(AuditLog.objects.filter(module="departments", action="update").exists())

    def test_admin_can_create_and_update_campus_record(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/campuses/",
            {"name": "Main Campus", "code": "gh-cen-01", "region": "Central", "owner_id": self.user.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["code"], "GH-CEN-01")
        self.assertEqual(response.data["owner"]["id"], self.user.id)

        update = self.client.patch(
            f"/api/campuses/{response.data['id']}/", {"address": "Kampala"}, format="json"
        )
        self.assertEqual(update.status_code, status.HTTP_200_OK, update.data)
        self.assertEqual(update.data["address"], "Kampala")
        self.assertTrue(Campus.objects.filter(name="Main Campus", address="Kampala").exists())

    def test_admin_can_create_and_list_cost_center(self):
        department = Department.objects.create(name="Finance", code="FIN", campus="Main Campus")
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/cost-centers/",
            {"name": "Finance Operations", "code": "cc-001", "department_id": department.id,
             "campus": "Main Campus", "owner_id": self.user.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["department_id"], department.id)
        self.assertEqual(response.data["department_name"], department.name)
        self.assertEqual(response.data["owner_name"], self.user.get_username())
        self.assertTrue(CostCenter.objects.filter(code="CC-001").exists())

        listing = self.client.get("/api/cost-centers/")
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        self.assertEqual(listing.data["results"][0]["id"], response.data["id"])


class SchoolMetadataTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="school-creator", first_name="School", last_name="Admin")
        self.client.force_authenticate(self.user)

    def test_server_codes_and_creator_are_automatic(self):
        first = self.client.post('/api/configuration/codes/', {'kind': 'school'}, format='json')
        second = self.client.post('/api/configuration/codes/', {'kind': 'school'}, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertNotEqual(first.data['code'], second.data['code'])
        self.assertTrue(first.data['code'].startswith('SCH-'))
        result = self.client.post('/api/campuses/', {'name': 'Created school'}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        school = Campus.objects.get(pk=result.data['id'])
        self.assertEqual(school.created_by, self.user)
        self.assertNotIn(school.code, [first.data['code'], second.data['code']])
        self.assertEqual(self.client.post('/api/configuration/codes/', {'kind': 'unknown'}, format='json').status_code, 400)

    def test_future_department_is_activated_once_and_creator_cannot_be_spoofed(self):
        from datetime import timedelta
        from configuration.services import activate_due_organisations, organisation_today
        date = organisation_today() + timedelta(days=2)
        result = self.client.post('/api/departments/', {'name': 'Scheduled department', 'effective_from': str(date), 'created_by': 999999}, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        department = Department.objects.get(pk=result.data['id'])
        self.assertFalse(department.is_active)
        self.assertTrue(department.activation_pending)
        self.assertEqual(department.created_by, self.user)
        self.assertEqual(activate_due_organisations(today=date - timedelta(days=1)), 0)
        self.assertEqual(activate_due_organisations(today=date), 1)
        department.refresh_from_db()
        self.assertTrue(department.is_active)
        department.is_active = False
        department.save()
        self.assertEqual(activate_due_organisations(today=date + timedelta(days=1)), 0)


class SchoolMigrationTests(TransactionTestCase):
    def test_existing_school_data_and_assignments_survive_rename(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([('departments', '0004_departmentmembership')])
            old = executor.loader.project_state([('departments', '0004_departmentmembership')]).apps
            school = old.get_model('departments', 'Campus').objects.create(name='Existing school', code='KEEP-CODE')
            department = old.get_model('departments', 'Department').objects.create(name='Existing department', code='KEEP-DEP', campus=school.name)
            centre = old.get_model('departments', 'CostCenter').objects.create(name='Existing centre', code='KEEP-CC', department_id=department.pk)
            executor = MigrationExecutor(connection)
            executor.migrate(latest)
            current = executor.loader.project_state(latest).apps
            saved = current.get_model('departments', 'School').objects.get(pk=school.pk)
            saved_department = current.get_model('departments', 'Department').objects.get(pk=department.pk)
            self.assertEqual(saved.code, 'KEEP-CODE')
            self.assertEqual(list(saved_department.campuses.values_list('pk', flat=True)), [school.pk])
            self.assertEqual(current.get_model('departments', 'CostCenter').objects.get(pk=centre.pk).campus, school.name)
            self.assertIn('departments_school', connection.introspection.table_names())
            self.assertNotIn('departments_campus', connection.introspection.table_names())
        finally:
            MigrationExecutor(connection).migrate(latest)
