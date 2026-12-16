from django.contrib.auth import get_user_model
from django.test import TestCase

from departments.models import DepartmentMembership, PhysicalCampus, School
from .organisation_assignments import sync_auth_organisation_assignments
from .organisation_directory import sync_auth_organisation_directory


class AuthOrganisationScopeTests(TestCase):
    def test_directory_keeps_campuses_separate_from_school_choices(self):
        claims = {
            "organization_directory": {
                "campuses": [{"id": 501, "name": "Kibuli", "is_active": True}],
                "schools": [
                    {
                        "id": 502, "name": "Kibuli", "campus_id": 501,
                        "school_type": "campus", "is_active": True,
                    },
                    {
                        "id": 503, "name": "Kibuli Primary", "campus_id": 501,
                        "school_type": "primary", "is_active": True,
                    },
                ],
                "departments": [],
            },
        }

        sync_auth_organisation_directory(claims)

        self.assertTrue(PhysicalCampus.objects.filter(auth_id=501, name="Kibuli").exists())
        self.assertFalse(School.objects.filter(auth_id=502).exists())
        self.assertTrue(School.objects.filter(auth_id=503, school_type="primary").exists())

    def test_campus_only_assignment_does_not_create_a_school_membership(self):
        user = get_user_model().objects.create_user(username="campus-only")

        sync_auth_organisation_assignments(user, {
            "organization_assignments": {
                "PMS": [{
                    "campus_id": 501,
                    "campus": "Kibuli",
                    "school_id": None,
                    "school": "",
                    "department_id": None,
                    "department": "",
                }],
            },
        })

        self.assertFalse(DepartmentMembership.objects.filter(user=user).exists())
