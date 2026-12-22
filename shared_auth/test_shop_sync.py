from django.contrib.auth import get_user_model
from django.test import TestCase

from departments.models import (
    Department, DepartmentMembership, PhysicalCampus, School, Shop,
)
from .organisation_assignments import (
    clear_auth_organisation_assignments,
    sync_auth_organisation_assignments,
    sync_auth_shop_assignments,
)
from .organisation_directory import sync_auth_organisation_directory

AUTH = DepartmentMembership.AssignmentSource.AUTH
PMS = DepartmentMembership.AssignmentSource.PMS


def directory(*shops):
    return {"organization_directory": {
        "campuses": [], "schools": [], "departments": [], "shops": list(shops),
    }}


def shop_row(source_id, code, name, is_active=True):
    return {"id": source_id, "code": code, "name": name, "is_active": is_active}


def grants(*rows, all_shops=False):
    return {"shop_assignments": {"PMS": {"all_shops": all_shops, "shops": list(rows)}}}


class AuthShopDirectoryTests(TestCase):
    def test_new_active_shop_is_created_and_linked(self):
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Cafe")))
        shop = Shop.objects.get(auth_id=11)
        self.assertEqual((shop.name, shop.auth_code), ("Cafe", "cafe"))

    def test_existing_pms_shop_is_linked_by_name_and_keeps_its_settings(self):
        campus = PhysicalCampus.objects.create(name="Kibuli")
        shop = Shop.objects.create(name="Cafe", physical_campus=campus)

        sync_auth_organisation_directory(directory(shop_row(11, "cafe", " cafe ")))

        shop.refresh_from_db()
        self.assertEqual((shop.auth_id, shop.auth_code), (11, "cafe"))
        self.assertEqual(shop.physical_campus, campus)
        self.assertEqual(Shop.objects.count(), 1)

    def test_rename_in_auth_renames_the_linked_shop(self):
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Cafe")))
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Main Cafe")))
        self.assertEqual(Shop.objects.get(auth_id=11).name, "Main Cafe")

    def test_rename_onto_a_used_name_keeps_the_old_name(self):
        Shop.objects.create(name="Bookshop")
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Cafe")))
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Bookshop")))
        self.assertEqual(Shop.objects.get(auth_id=11).name, "Cafe")

    def test_code_relinks_a_shop_after_its_auth_id_changes_only_when_unlinked(self):
        Shop.objects.create(name="Cafe", auth_code="cafe")
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Cafe")))
        self.assertEqual(Shop.objects.get(auth_code="cafe").auth_id, 11)

        sync_auth_organisation_directory(directory(shop_row(12, "cafe", "Cafe")))
        self.assertEqual(Shop.objects.get(auth_code="cafe").auth_id, 11)
        self.assertFalse(Shop.objects.filter(auth_id=12).exists())

    def test_name_already_linked_to_another_auth_shop_is_not_taken_over(self):
        sync_auth_organisation_directory(directory(shop_row(11, "cafe", "Cafe")))
        sync_auth_organisation_directory(directory(shop_row(12, "cafe-2", "Cafe")))
        self.assertEqual(Shop.objects.get(name="Cafe").auth_id, 11)
        self.assertFalse(Shop.objects.filter(auth_id=12).exists())

    def test_retired_shop_is_not_created_but_a_linked_one_keeps_its_link(self):
        sync_auth_organisation_directory(directory(shop_row(11, "kiosk", "Kiosk", is_active=False)))
        self.assertFalse(Shop.objects.exists())

        sync_auth_organisation_directory(directory(shop_row(12, "cafe", "Cafe")))
        sync_auth_organisation_directory(directory(shop_row(12, "cafe", "Old Cafe", is_active=False)))
        shop = Shop.objects.get(auth_id=12)
        self.assertEqual(shop.name, "Cafe")

    def test_malformed_or_too_long_rows_are_skipped(self):
        sync_auth_organisation_directory(directory(
            shop_row(11, "", "No code"),
            shop_row(True, "flag", "Bool id"),
            shop_row(13, "long", "x" * 121),
            "not a row",
            shop_row(14, "ok", "Fine"),
        ))
        self.assertEqual(list(Shop.objects.values_list("auth_id", flat=True)), [14])

    def test_older_auth_without_shops_still_syncs_the_rest(self):
        claims = directory()
        del claims["organization_directory"]["shops"]
        claims["organization_directory"]["campuses"] = [{"id": 1, "name": "Kibuli", "is_active": True}]
        self.assertTrue(sync_auth_organisation_directory(claims))
        self.assertTrue(PhysicalCampus.objects.filter(auth_id=1).exists())
        self.assertFalse(Shop.objects.exists())


class AuthShopAssignmentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="shop-staff")
        sync_auth_organisation_directory(directory(
            shop_row(11, "cafe", "Cafe"), shop_row(12, "bookshop", "Bookshop"),
        ))
        self.cafe = Shop.objects.get(auth_id=11)
        self.bookshop = Shop.objects.get(auth_id=12)

    def active_shops(self, source=AUTH):
        return set(DepartmentMembership.objects.filter(
            user=self.user, is_active=True, assignment_source=source,
        ).values_list("shop__name", flat=True))

    def test_grants_create_shop_only_memberships(self):
        self.assertTrue(sync_auth_shop_assignments(
            self.user, grants(shop_row(11, "cafe", "Cafe"), shop_row(12, "bookshop", "Bookshop")),
        ))
        self.assertEqual(self.active_shops(), {"Cafe", "Bookshop"})
        membership = DepartmentMembership.objects.get(user=self.user, shop=self.cafe)
        self.assertIsNone(membership.school)
        self.assertIsNone(membership.department)
        self.assertFalse(membership.is_primary)

    def test_removed_grant_is_deactivated_and_restored_later(self):
        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        sync_auth_shop_assignments(self.user, grants())
        self.assertEqual(self.active_shops(), set())

        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        self.assertEqual(self.active_shops(), {"Cafe"})
        self.assertEqual(DepartmentMembership.objects.filter(user=self.user).count(), 1)

    def test_missing_claim_leaves_memberships_alone(self):
        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        self.assertFalse(sync_auth_shop_assignments(self.user, {}))
        self.assertFalse(sync_auth_shop_assignments(self.user, {"shop_assignments": {"ISMP": {}}}))
        self.assertEqual(self.active_shops(), {"Cafe"})

    def test_unlinked_shop_is_skipped(self):
        sync_auth_shop_assignments(self.user, grants(shop_row(99, "new", "New")))
        self.assertEqual(self.active_shops(), set())

    def test_active_manual_membership_stays_manual(self):
        DepartmentMembership.objects.create(user=self.user, shop=self.cafe, assignment_source=PMS)
        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        sync_auth_shop_assignments(self.user, grants())
        self.assertEqual(self.active_shops(PMS), {"Cafe"})

    def test_inactive_manual_membership_is_taken_over(self):
        DepartmentMembership.objects.create(
            user=self.user, shop=self.cafe, assignment_source=PMS, is_active=False,
        )
        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        self.assertEqual(self.active_shops(), {"Cafe"})
        self.assertEqual(DepartmentMembership.objects.filter(user=self.user).count(), 1)

    def test_school_sync_and_shop_sync_do_not_undo_each_other(self):
        campus = PhysicalCampus.objects.create(name="Kibuli", auth_id=1)
        school = School.objects.create(
            name="Kibuli Primary", physical_campus=campus, auth_id=2, school_type="primary",
        )
        department = Department.objects.create(name="ICT", code="ICT")
        department.campuses.add(school)
        placement = {"organization_assignments": {"PMS": [{
            "campus_id": 1, "campus": "Kibuli", "school_id": 2, "school": "Kibuli Primary",
            "department_id": None, "department": "ICT",
        }]}}

        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        sync_auth_organisation_assignments(self.user, placement)
        self.assertEqual(self.active_shops(), {"Cafe", None})

        sync_auth_shop_assignments(self.user, grants())
        self.assertTrue(DepartmentMembership.objects.filter(
            user=self.user, school=school, is_active=True,
        ).exists())

    def test_losing_pms_access_clears_shop_memberships(self):
        sync_auth_shop_assignments(self.user, grants(shop_row(11, "cafe", "Cafe")))
        clear_auth_organisation_assignments(self.user)
        self.assertEqual(self.active_shops(), set())
