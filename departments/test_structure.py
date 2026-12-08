from django.contrib.auth import get_user_model
from django.test import TestCase

from approvals.models import ApprovalLevel
from configuration.models import BudgetItem
from departments.models import Department, ReviewerAssignment, School, Section
from requisitions.budget_ledger import scoped_plans
from requisitions.models import Requisition
from requisitions.services import base_approvers, is_budget_holder
from users.auth_views import _user_data


class OrganisationScopeTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.requester = users.create_user("requester")
        self.reviewer = users.create_user("section-reviewer")
        self.head = users.create_user("school-head")
        self.school = School.objects.create(name="School One", code="S1", owner=self.head)
        self.other_school = School.objects.create(name="School Two", code="S2")
        self.department = Department.objects.create(name="Operations", code="OPS")
        self.department.campuses.add(self.school, self.other_school)
        self.section = Section.objects.create(name="Primary section", school=self.school)
        self.child = Section.objects.create(name="Class group", school=self.school, parent=self.section)
        self.request = Requisition(
            requester=self.requester, school=self.school, section=self.child, department=self.department,
        )

    def test_section_reviewers_cover_descendants_within_school(self):
        ReviewerAssignment.objects.create(
            user=self.reviewer, school=self.school, section=self.section, title="Section lead",
        )
        level = ApprovalLevel.objects.create(name="Review", role="Reviewer", order=1)
        self.assertEqual(base_approvers(level, self.request), [self.reviewer])
        self.request.school = self.other_school
        self.request.section = None
        self.assertEqual(base_approvers(level, self.request), [])

    def test_school_owner_receives_budget_holder_access(self):
        level = ApprovalLevel.objects.create(name="Budget", role="Budget Holder", order=1)
        self.assertTrue(is_budget_holder(self.head))
        self.assertIn("Budget Holder", _user_data(self.head)["roles"])
        self.assertEqual(base_approvers(level, self.request), [self.head])

    def test_section_limit_precedes_school_and_shared_limits(self):
        section = BudgetItem(school=self.school, section=self.section, catalogue_item_id=1)
        school = BudgetItem(school=self.school, catalogue_item_id=1)
        shared = BudgetItem(school=self.school, shared_department=True, catalogue_item_id=1)
        self.assertEqual(scoped_plans(self.request, [shared, school, section]), {1: [section]})
        self.request.school = self.other_school
        self.request.section = None
        self.assertEqual(scoped_plans(self.request, [shared, school, section]), {1: [shared]})
    def test_admin_can_configure_sections_and_reviewers(self):
        from rest_framework.test import APIClient

        admin = get_user_model().objects.create_superuser("organisation-admin")
        client = APIClient()
        client.force_login(admin)
        base = "/api/organisation-structure/"
        campus = client.post(base + "physical-campuses/", {"name": "Example Campus"}, format="json")
        self.assertEqual(campus.status_code, 201, campus.data)
        school = client.patch(
            base + f"schools/{self.school.pk}/",
            {"physical_campus": campus.data["id"], "school_type": "primary"}, format="json",
        )
        self.assertEqual(school.status_code, 200, school.data)
        section = client.post(base + "sections/", {
            "name": "Additional section", "school": self.school.pk, "parent": self.section.pk,
        }, format="json")
        self.assertEqual(section.status_code, 201, section.data)
        reviewer = client.post(base + "reviewers/", {
            "title": "Section lead", "user": self.reviewer.pk, "section": section.data["id"],
        }, format="json")
        self.assertEqual(reviewer.status_code, 201, reviewer.data)
        self.assertEqual(reviewer.data["school"], self.school.pk)

        assignment = client.patch(f"/api/user-organisation-assignments/{self.requester.pk}/", {
            "school": self.school.pk, "section": section.data["id"], "department": self.department.pk,
        }, format="json")
        self.assertEqual(assignment.status_code, 200, assignment.data)
        self.assertEqual(assignment.data["section_name"], "Additional section")
