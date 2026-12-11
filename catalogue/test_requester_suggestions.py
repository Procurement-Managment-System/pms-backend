from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import reverse
from rest_framework.test import APITestCase

from .models import CatalogueCategory, CatalogueItem, CatalogueSubmission
from .testing_helpers import create_test_reviewer_category


class RequesterCatalogueSuggestionTests(APITestCase):
    def setUp(self):
        User = get_user_model()
        self.requester = User.objects.create_user(username="suggestion-requester")
        self.other_requester = User.objects.create_user(username="suggestion-other")
        self.finance = User.objects.create_user(username="suggestion-finance")
        self.finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        self.reviewer_category = create_test_reviewer_category()
        self.url = reverse("catalogue-suggestions")
        self.payload = {
            "category": "Laboratory equipment",
            "items": [
                {"name": "Digital microscope", "description": "USB microscope", "unit": "Each", "type": "goods"},
                {"name": "Prepared slides", "description": "Microscope slides", "unit": "Pack", "type": "goods"},
            ],
        }

    def submit(self):
        self.client.force_authenticate(self.requester)
        response = self.client.post(self.url, self.payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_requester_suggestion_waits_for_finance_routing_before_publication(self):
        suggestion = self.submit()
        self.assertEqual(suggestion["submission_type"], CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION)
        self.assertEqual(len(suggestion["rows"]), 2)
        self.assertFalse(CatalogueItem.objects.exists())
        self.assertFalse(CatalogueCategory.objects.exists())

        self.client.force_authenticate(self.other_requester)
        self.assertEqual(self.client.get(self.url).data["results"], [])
        self.client.force_authenticate(self.requester)
        self.assertEqual(len(self.client.get(self.url).data["results"]), 1)

        review_url = reverse("catalogue-review", args=[suggestion["id"]])
        self.client.force_authenticate(self.finance)
        incomplete = self.client.post(review_url, {"decision": "approve"}, format="json")
        self.assertEqual(incomplete.status_code, 400, incomplete.data)
        self.assertFalse(CatalogueItem.objects.exists())

        routed_rows = [
            {
                **row,
                "procurement_class": "academic",
                "reviewer_category": self.reviewer_category.pk,
            }
            for row in suggestion["rows"]
        ]
        approved = self.client.post(
            review_url,
            {"decision": "approve", "rows": routed_rows},
            format="json",
        )
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(CatalogueItem.objects.count(), 2)
        self.assertEqual(CatalogueCategory.objects.get().name, "Laboratory equipment")
        self.assertTrue(all(
            item.reviewer_category_id == self.reviewer_category.pk
            and item.procurement_class == "academic"
            for item in CatalogueItem.objects.all()
        ))

    def test_only_suggestions_can_use_requester_endpoint_and_revise_returned_suggestions(self):
        self.client.force_authenticate(self.requester)
        invalid_type = {**self.payload, "items": [{**self.payload["items"][0], "type": "goods"},
                                                     {**self.payload["items"][1], "type": "services"}]}
        self.assertEqual(self.client.post(self.url, invalid_type, format="json").status_code, 400)
        self.assertEqual(self.client.post(self.url, {**self.payload, "items": []}, format="json").status_code, 400)

        suggestion = self.submit()
        self.client.force_authenticate(self.finance)
        returned = self.client.post(
            reverse("catalogue-review", args=[suggestion["id"]]),
            {"decision": "return", "note": "Clarify the required slide size."},
            format="json",
        )
        self.assertEqual(returned.status_code, 200, returned.data)
        self.client.force_authenticate(self.requester)
        revised = self.client.post(
            self.url,
            {**self.payload, "revision_of": suggestion["id"]},
            format="json",
        )
        self.assertEqual(revised.status_code, 201, revised.data)
        saved = CatalogueSubmission.objects.get(pk=revised.data["id"])
        self.assertEqual(saved.revision_of_id, suggestion["id"])
        self.assertEqual(saved.submission_type, CatalogueSubmission.SubmissionType.REQUESTER_SUGGESTION)

    def test_reviewer_category_choices_are_finance_only_and_active(self):
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get(reverse("catalogue-reviewer-categories")).status_code, 403)
        self.client.force_authenticate(self.finance)
        response = self.client.get(reverse("catalogue-reviewer-categories"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, [{"id": self.reviewer_category.pk, "name": self.reviewer_category.name}])
