from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings
from rest_framework.test import APITestCase

from catalogue.models import CatalogueCategory, CatalogueItem, ReviewerCategory
from departments.models import Department
from notifications.models import Notification

from .models import Requisition, RequisitionItem, RequisitionMessage


@override_settings(PMS_SSO_ENABLED=False)
class ClarificationTests(APITestCase):
    def setUp(self):
        self.requester = self.person("asker", "General User")
        self.expert = self.person("expert", "Head of Department")
        self.other_reviewer = self.person("other-reviewer", "Head of Department")
        self.officer = self.person("officer", "Procurement Officer")
        self.store = self.person("store", "Store Manager")
        self.outsider = self.person("outsider", "General User")
        department = Department.objects.create(name="ICT", code="CLR-ICT")
        department.reviewer_staff.add(self.expert)
        reviewer_category = ReviewerCategory.objects.create(name="ICT", department=department)
        category = CatalogueCategory.objects.create(name="ICT goods", code="CLR-G", type="goods")
        item = CatalogueItem.objects.create(
            name="Laptop", code="CLR-1", unit="Each", type="goods", category=category.name,
            category_record=category, procurement_class="academic", reviewer_category=reviewer_category,
        )
        self.req = Requisition.objects.create(title="Laptops", requester=self.requester, request_type="goods")
        RequisitionItem.objects.create(requisition=self.req, catalogue_item=item, quantity=2, unit="Each", estimated_unit_cost=900)
        self.url = f"/api/requisitions/{self.req.pk}/clarifications/"

    def person(self, name, role):
        user = get_user_model().objects.create_user(username=name)
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user

    def ask(self, team="technical", user=None, **data):
        self.client.force_authenticate(user or self.requester)
        return self.client.post(self.url, {"team": team, "message": "Which model?", **data})

    def recipients(self):
        return set(Notification.objects.filter(related_type="requisitions.RequisitionMessage").values_list("recipient__username", flat=True))

    def test_technical_question_reaches_the_item_reviewers_who_can_answer(self):
        response = self.ask()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.recipients(), {"expert"})
        detail = f"/api/requisitions/clarifications/{response.data['id']}/"

        self.client.force_authenticate(self.expert)
        seen = self.client.get(detail)
        self.assertEqual(seen.status_code, 200)
        self.assertEqual(seen.data["items"][0]["name"], "Laptop")
        # No price or total is shown to the people asked.
        self.assertEqual(set(seen.data["items"][0]), {"id", "name", "quantity", "unit", "specification"})
        self.assertFalse({key for key in seen.data if "cost" in key or "amount" in key or "total" in key})
        # Being asked does not open the private draft itself.
        self.assertEqual(self.client.get(f"/api/requisitions/{self.req.pk}/").status_code, 404)
        self.assertEqual(self.client.post(detail, {"message": "14 inch, 16GB"}).status_code, 201)

        self.assertIn("asker", self.recipients())
        self.client.force_authenticate(self.requester)
        thread = self.client.get(self.url).data[0]
        self.assertEqual([reply["body"] for reply in thread["replies"]], ["14 inch, 16GB"])

    def test_each_team_resolves_to_its_own_staff(self):
        for team, expected in (("procurement", "officer"), ("stores", "store")):
            Notification.objects.all().delete()
            self.assertEqual(self.ask(team).status_code, 201)
            self.assertEqual(self.recipients(), {expected})

    def test_technical_question_without_items_goes_to_all_reviewers(self):
        self.req.items.all().delete()
        self.assertEqual(self.ask().status_code, 201)
        self.assertEqual(self.recipients(), {"expert", "other-reviewer"})

    def test_other_people_cannot_ask_read_or_answer(self):
        self.assertEqual(self.ask(user=self.outsider).status_code, 404)
        pk = self.ask().data["id"]
        for user in (self.outsider, self.other_reviewer, self.officer, self.store):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(f"/api/requisitions/clarifications/{pk}/").status_code, 404)
            self.assertEqual(self.client.post(f"/api/requisitions/clarifications/{pk}/", {"message": "x"}).status_code, 404)
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_invalid_questions_save_nothing(self):
        self.assertEqual(self.ask("unknown").status_code, 400)
        self.assertEqual(self.ask(message="  ").status_code, 400)
        self.store.groups.clear()
        self.assertEqual(self.ask("stores").status_code, 400)
        self.req.status = "SUBMITTED"
        self.req.save()
        self.assertEqual(self.ask().status_code, 400)
        self.assertFalse(RequisitionMessage.objects.exists())
