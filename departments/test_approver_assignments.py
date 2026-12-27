"""School and shop approvers come from GreenHill Auth, never from PMS settings.

A person approves for a school when they hold the Approver grant and are
linked to that school (an active membership, synced from their Auth
placement); likewise for a shop via an Auth shop grant.
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from shared_auth.grants import organisation_approvers
from shared_auth.models import AuthIdentity

from .models import DepartmentMembership, School, Shop
from .structure import OrganisationApproversView, OrganisationStructureView


from shared_auth.authorization import REVIEW_SHOP_PERMISSION


@override_settings(OIDC_ISSUER="https://auth.example.test")
class AuthManagedApproverTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_superuser("admin")
        self.approver = users.create_user("approver", first_name="Ada")
        self.reviewer = users.create_user("reviewer")
        self.expired = users.create_user("expired-approver")
        self.elsewhere = users.create_user("other-school-approver")
        for person in (self.approver, self.reviewer, self.expired, self.elsewhere):
            AuthIdentity.objects.create(
                user=person,
                issuer="https://auth.example.test",
                subject=person.username,
                can_approve_requests=person != self.reviewer,
                can_review_requests=True,
                permission_codes=[REVIEW_SHOP_PERMISSION],
                grants_checked_at=timezone.now() - (timedelta(days=2) if person == self.expired else timedelta()),
            )
        self.school = School.objects.create(name="Primary", code="PRI", owner=self.admin)
        other = School.objects.create(name="Secondary", code="SEC")
        self.shop = Shop.objects.create(name="Uniform Shop")
        for person in (self.approver, self.reviewer, self.expired):
            DepartmentMembership.objects.create(user=person, school=self.school)
        DepartmentMembership.objects.create(user=self.elsewhere, school=other)
        DepartmentMembership.objects.create(user=self.approver, shop=self.shop)
        self.factory = APIRequestFactory()

    def call(self, view, method, user=None, data=None, **kwargs):
        request = getattr(self.factory, method)("/", data or {}, format="json")
        force_authenticate(request, user=user or self.admin)
        return view.as_view()(request, **kwargs)

    def test_only_linked_staff_with_a_fresh_approver_grant_approve(self):
        self.assertEqual(list(organisation_approvers(school=self.school)), [self.approver])
        self.assertEqual(list(organisation_approvers(shop=self.shop)), [self.approver])

    def test_inactive_membership_or_store_manager_role_is_not_an_approver(self):
        DepartmentMembership.objects.filter(user=self.approver, school=self.school).update(is_active=False)
        self.assertFalse(organisation_approvers(school=self.school).exists())
        self.approver.groups.add(Group.objects.get_or_create(name="Store Manager")[0])
        self.assertFalse(organisation_approvers(shop=self.shop).exists())

    def test_admin_can_view_approvers_but_not_assign_them(self):
        response = self.call(OrganisationApproversView, "get", kind="schools", pk=self.school.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.data], [self.approver.pk])

        listing = self.call(OrganisationStructureView, "get", kind="schools")
        row = next(item for item in listing.data if item["id"] == self.school.pk)
        self.assertEqual([person["name"] for person in row["approvers"]], ["Ada"])

        for kind, pk in (("schools", self.school.pk), ("shops", self.shop.pk)):
            self.assertEqual(
                self.call(OrganisationApproversView, "patch", kind=kind, pk=pk, data={}).status_code, 405,
            )
        self.assertEqual(
            self.call(OrganisationStructureView, "get", kind="approver-candidates").status_code, 404,
        )

    def test_non_admin_cannot_view_approvers(self):
        response = self.call(OrganisationApproversView, "get", user=self.approver, kind="schools", pk=self.school.pk)
        self.assertEqual(response.status_code, 403)

    def test_schools_cannot_be_edited_or_deleted_in_pms(self):
        edit = self.call(OrganisationStructureView, "patch", kind="schools", pk=self.school.pk,
                         data={"school_type": "secondary"})
        self.assertEqual(edit.status_code, 405)
        delete = self.call(OrganisationStructureView, "delete", kind="schools", pk=self.school.pk)
        self.assertEqual(delete.status_code, 405)
        self.assertTrue(School.objects.filter(pk=self.school.pk).exists())

    def test_shop_reviewers_come_from_role_and_shop_link(self):
        from shared_auth.grants import shop_reviewers

        # reviewer, approver and expired all hold the Review grant; only approver is linked to the shop.
        DepartmentMembership.objects.create(user=self.reviewer, shop=self.shop)
        self.assertCountEqual(shop_reviewers(self.shop), [self.approver, self.reviewer])
        listing = self.call(OrganisationStructureView, "get", kind="shops")
        row = next(item for item in listing.data if item["id"] == self.shop.pk)
        self.assertCountEqual([person["id"] for person in row["reviewers"]], [self.approver.pk, self.reviewer.pk])

    def test_reviewer_scopes_cannot_be_added_changed_or_removed_in_pms(self):
        for method, pk in (("post", None), ("patch", 1), ("delete", 1)):
            response = self.call(OrganisationStructureView, method, kind="reviewers", pk=pk,
                                 data={"user": self.reviewer.pk, "school": self.school.pk, "title": "x"})
            self.assertEqual(response.status_code, 405, method)
