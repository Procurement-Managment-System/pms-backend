from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from catalogue.models import ReviewerCategory
from shared_auth.models import AuthIdentity

from .models import Department
from .structure import OrganisationStructureView


@override_settings(OIDC_ISSUER="https://auth.example.test")
class SharedDepartmentSetupTests(TestCase):
    def test_team_configuration_filters_candidates_and_preserves_existing_workflow_roles(self):
        users = get_user_model().objects
        administrator = users.create_superuser("administrator")
        reviewer = users.create_user("reviewer")
        outside_reviewer = users.create_user("outside-reviewer")
        approver = users.create_user("approver")
        for person in (reviewer, outside_reviewer, approver):
            AuthIdentity.objects.create(
                user=person, issuer="https://auth.example.test", subject=person.username,
                can_review_requests=person != approver, grants_checked_at=timezone.now(),
            )
        department = Department.objects.create(name="IT", code="DEP-IT", head=administrator)
        factory = APIRequestFactory()
        view = OrganisationStructureView.as_view()

        def call(method, kind, *, pk=None, data=None):
            request = getattr(factory, method)("/", data=data, **({"format": "json"} if method != "get" else {}))
            force_authenticate(request, user=administrator)
            return view(request, kind=kind, pk=pk)

        invalid = call("patch", "shared-departments", pk=department.pk, data={"reviewer_staff": [approver.pk]})
        self.assertEqual(invalid.status_code, 400)
        saved = call("patch", "shared-departments", pk=department.pk, data={
            "head": reviewer.pk, "reviewer_staff": [reviewer.pk],
        })
        self.assertEqual(saved.status_code, 200, saved.data)
        department.refresh_from_db()
        self.assertEqual(department.head, administrator)
        self.assertEqual(department.reviewer_head, reviewer)

        candidates = call("get", "reviewer-candidates", data={"department": department.pk})
        self.assertEqual(candidates.data, [{"id": reviewer.pk, "name": "reviewer"}])
        category = call("post", "reviewer-categories", data={
            "name": "IT and software", "department": department.pk,
        })
        self.assertEqual(category.status_code, 201, category.data)
        self.assertEqual(category.data["reviewer_names"], {reviewer.pk: "reviewer"})
        self.assertEqual(category.data["reviewers"], [reviewer.pk])
        removed = call("patch", "shared-departments", pk=department.pk, data={"reviewer_staff": []})
        self.assertEqual(removed.status_code, 200, removed.data)
        refreshed = call("get", "reviewer-categories")
        self.assertEqual(refreshed.data[0]["reviewers"], [])
        self.assertEqual(ReviewerCategory.objects.get(pk=category.data["id"]).reviewers.count(), 0)
        added = call("patch", "shared-departments", pk=department.pk, data={"reviewer_staff": [outside_reviewer.pk]})
        self.assertEqual(added.status_code, 200, added.data)
        refreshed = call("get", "reviewer-categories")
        self.assertEqual(refreshed.data[0]["reviewers"], [outside_reviewer.pk])
