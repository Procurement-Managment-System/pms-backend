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
        from django.contrib.auth.models import Group
        self.reviewer.groups.add(Group.objects.get_or_create(name="Head of Department")[0])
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
            assignment_source=ReviewerAssignment.AssignmentSource.AUTH,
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
        section = client.post(base + "sections/", {
            "name": "Additional section", "school": self.school.pk, "parent": self.section.pk,
        }, format="json")
        self.assertEqual(section.status_code, 201, section.data)
        # Reviewer scopes come from GreenHill Auth; PMS cannot add them.
        reviewer = client.post(base + "reviewers/", {
            "title": "Section lead", "user": self.reviewer.pk, "section": section.data["id"],
        }, format="json")
        self.assertEqual(reviewer.status_code, 405)

        assignment = client.patch(f"/api/user-organisation-assignments/{self.requester.pk}/", {
            "school": self.school.pk, "section": section.data["id"], "department": self.department.pk,
        }, format="json")
        self.assertEqual(assignment.status_code, 200, assignment.data)
        self.assertEqual(assignment.data["section_name"], "Additional section")

    def test_school_delete_api_is_refused_because_auth_owns_schools(self):
        from rest_framework.test import APIClient

        admin = get_user_model().objects.create_superuser("school-delete-api-admin")
        school = School.objects.create(name="Unused API school", code="S-API")
        client = APIClient()
        client.force_authenticate(admin)

        response = client.delete(f"/api/organisation-structure/schools/{school.pk}/")

        self.assertEqual(response.status_code, 405, response.data)
        self.assertTrue(School.objects.filter(pk=school.pk).exists())

    def test_school_configuration_creates_and_moves_school_between_campuses(self):
        from configuration.services import _payload
        from departments.models import PhysicalCampus
        from departments.serializers import CampusSerializer

        first = PhysicalCampus.objects.create(name="First campus")
        second = PhysicalCampus.objects.create(name="Second campus")
        record = {
            "id": "new-school", "kind": "School", "name": "New school", "code": "SNEW",
            "value": "", "scope": "All schools", "status": "Active",
            "details": {"physical_campus": first.pk},
        }

        def save_school(target=None):
            serializer = CampusSerializer(
                target, data=_payload("Schools & departments", record, target), partial=target is not None,
            )
            serializer.is_valid(raise_exception=True)
            return serializer.save()

        school = save_school()
        self.assertEqual(school.physical_campus_id, first.pk)
        record["id"] = f"campus:{school.pk}"
        record["details"]["physical_campus"] = second.pk
        school = save_school(school)
        self.assertEqual(school.physical_campus_id, second.pk)

        record["details"].pop("physical_campus")
        school = save_school(school)
        self.assertEqual(school.physical_campus_id, second.pk)

    def test_only_admin_can_register_and_update_shops(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from departments.models import PhysicalCampus, Shop
        from departments.structure import OrganisationStructureView

        campus = PhysicalCampus.objects.create(name="Shop campus")
        admin = get_user_model().objects.create_superuser("shop-admin")
        factory = APIRequestFactory()
        view = OrganisationStructureView.as_view()
        data = {"name": "Shop A", "physical_campus": campus.pk}

        request = factory.post("/api/organisation-structure/shops/", data, format="json")
        force_authenticate(request, user=self.head)
        self.assertEqual(view(request, kind="shops").status_code, 403)
        self.assertFalse(Shop.objects.exists())

        request = factory.post("/api/organisation-structure/shops/", data, format="json")
        force_authenticate(request, user=admin)
        response = view(request, kind="shops")
        self.assertEqual(response.status_code, 201, response.data)
        shop = Shop.objects.get(pk=response.data["id"])
        self.assertEqual(shop.physical_campus, campus)

        request = factory.patch(f"/api/organisation-structure/shops/{shop.pk}/", {"name": "Shop B"}, format="json")
        force_authenticate(request, user=admin)
        self.assertEqual(view(request, kind="shops", pk=shop.pk).status_code, 200)
        shop.refresh_from_db()
        self.assertEqual(shop.name, "Shop B")
        self.assertEqual(shop.physical_campus, campus)

    def test_staff_can_keep_multiple_roles_and_organisation_assignments(self):
        from types import SimpleNamespace

        from django.contrib.auth.models import Group
        from rest_framework.exceptions import PermissionDenied
        from rest_framework.test import APIRequestFactory, force_authenticate

        from catalogue.availability import organisation_pairs
        from departments.models import PhysicalCampus
        from departments.user_assignments import UserOrganisationAssignmentView
        from departments.views import RequisitionLookupView
        from requisitions.views import _requester_origin
        from users.serializers import UserSerializer

        campus = PhysicalCampus.objects.create(name="Second campus")
        self.other_school.physical_campus = campus
        self.other_school.save(update_fields=["physical_campus"])
        second_section = Section.objects.create(school=self.school, name="Upper primary")
        admin = get_user_model().objects.create_superuser("multi-assignment-admin")
        for role in ("General User", "Finance Officer"):
            Group.objects.get_or_create(name=role)
        serializer = UserSerializer(self.requester, data={"roles": ["General User", "Finance Officer"]}, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        self.assertCountEqual(serializer.data["roles"], ["General User", "Finance Officer"])
        update = UserSerializer(self.requester, data={"first_name": "Updated"}, partial=True)
        update.is_valid(raise_exception=True)
        update.save()
        self.assertCountEqual(update.data["roles"], ["General User", "Finance Officer"])

        factory = APIRequestFactory()
        url = f"/api/user-organisation-assignments/{self.requester.pk}/"
        payload = {"assignments": [
            {"school": self.school.pk, "department": self.department.pk, "section": self.section.pk, "is_primary": True},
            {"school": self.school.pk, "department": self.department.pk, "section": second_section.pk},
            {"school": self.other_school.pk, "department": self.department.pk},
            {"physical_campus": campus.pk},
        ]}
        view = UserOrganisationAssignmentView.as_view()
        for _ in range(2):
            request = factory.patch(url, payload, format="json")
            force_authenticate(request, user=admin)
            response = view(request, pk=self.requester.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(len(response.data["assignments"]), 4)
        self.assertCountEqual(organisation_pairs(self.requester), [
            (self.school.pk, self.department.pk), (self.other_school.pk, self.department.pk),
            (self.other_school.pk, None),
        ])

        request = factory.get("/api/requisition-lookups/requester/")
        force_authenticate(request, user=self.requester)
        response = RequisitionLookupView.as_view()(request, kind="requester")
        self.assertEqual(response.data["section"], self.section.pk)
        self.assertEqual(len(response.data["assignments"]), 3)
        draft = SimpleNamespace(instance=None, validated_data={
            "school": self.school, "department": self.department, "section": second_section,
        })
        self.assertEqual(_requester_origin(draft, self.requester)["section"], second_section)
        draft.validated_data["school"] = self.other_school
        with self.assertRaises(PermissionDenied):
            _requester_origin(draft, self.requester)

    def test_shop_reviews_route_to_its_reviewers_and_all_shop_heads(self):
        from django.contrib.auth.models import Group
        from rest_framework.exceptions import ValidationError

        from departments.models import Shop
        from requisitions.budget_holder_scope import requests_in_holder_scope
        from requisitions.services import (
            SHOP_BUDGET_HOLDER_ROLE, get_approvers, validate_shop_review_route,
        )

        shop = Shop.objects.create(name="Shop A")
        other_shop = Shop.objects.create(name="Shop B")
        # Shop reviewers: a role that reviews shop requests (Operations
        # Manager) plus an (Auth-synced) shop link.
        from departments.models import DepartmentMembership
        self.reviewer.groups.add(Group.objects.get_or_create(name="Operations Manager")[0])
        self.head.groups.add(Group.objects.get_or_create(name="Operations Manager")[0])
        DepartmentMembership.objects.create(user=self.reviewer, shop=shop)
        DepartmentMembership.objects.create(user=self.head, shop=other_shop)
        holder_one = get_user_model().objects.create_user("shop-holder-one")
        holder_two = get_user_model().objects.create_user("shop-holder-two")
        role, _ = Group.objects.get_or_create(name=SHOP_BUDGET_HOLDER_ROLE)
        holder_one.groups.add(role)
        holder_two.groups.add(role)
        review_level = ApprovalLevel.objects.create(name="Review", role="Reviewer", order=10)
        holder_level = ApprovalLevel.objects.create(name="Budget", role="Budget Holder", order=20)

        self.request.shop = shop
        self.request.title = "Shop request"
        self.request.save()
        validate_shop_review_route(self.request)
        self.assertEqual(get_approvers(review_level, self.request), [self.reviewer])
        self.assertCountEqual(get_approvers(holder_level, self.request), [holder_one, holder_two])
        self.assertIn("Reviewer", _user_data(self.reviewer)["roles"])
        self.assertIn("Budget Holder", _user_data(holder_one)["roles"])

        self.request.shop = other_shop
        self.request.save(update_fields=["shop"])
        self.assertEqual(get_approvers(review_level, self.request), [self.head])
        self.assertCountEqual(get_approvers(holder_level, self.request), [holder_one, holder_two])
        self.request.shop = None
        self.request.save(update_fields=["shop"])
        self.assertFalse(requests_in_holder_scope(Requisition.objects.all(), holder_one).exists())
        self.request.shop = shop

        review_level.is_active = False
        review_level.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            validate_shop_review_route(self.request)
