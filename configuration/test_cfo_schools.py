from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APITestCase

from departments.models import School

User = get_user_model()


class CfoSchoolApprovalTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="school-proposer", is_staff=True)
        self.cfo = User.objects.create_user(username="school-cfo")
        self.cfo.groups.add(Group.objects.get_or_create(name="Chief Financial Officer")[0])
        self.head = User.objects.create_user(username="assigned-school-head")
        self.other = User.objects.create_user(username="unassigned-reviewer")
        self.queue = "/api/configuration/changes/"
        self.filters = {"assigned": "true", "include_reviewed": "true", "kind": "School"}

    def submit(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.queue, {"tab": "Schools & departments", "effective": str(timezone.localdate()),
            "record": {"id": "new-school", "kind": "School", "name": "CFO approved learning school",
                       "scope": "All schools", "owner": self.head.username, "value": "Delivery gate",
                       "details": {"owner_id": self.head.pk, "phone": "0700000000"}}}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"]

    def test_real_non_admin_cfo_approves_and_school_is_visible_to_all_requesters(self):
        pk = self.submit()
        self.assertFalse(School.objects.exists())
        self.client.force_authenticate(self.cfo)
        queue = self.client.get(self.queue, self.filters)
        self.assertEqual(queue.status_code, 200, queue.data)
        self.assertTrue(queue.data["results"][0]["can_review"])
        approved = self.client.post(f"{self.queue}{pk}/review/", {"action": "approve", "note": "Registration confirmed."})
        self.assertEqual(approved.status_code, 200, approved.data)
        school = School.objects.get()
        self.assertEqual(school.created_by, self.admin)
        self.assertEqual(school.owner, self.head)
        self.assertTrue(school.is_active)
        history = self.client.get(self.queue, self.filters).data["results"]
        self.assertEqual(history[0]["status"], "Approved")
        self.assertFalse(history[0]["can_review"])
        self.assertEqual(self.client.get(self.queue, {"assigned": "true", "status": "Pending review"}).data["count"], 0)
        self.client.force_authenticate(self.other)
        choices = self.client.get("/api/requisition-lookups/schools/")
        self.assertEqual(choices.status_code, 200, choices.data)
        self.assertTrue(any(row["id"] == school.pk for row in choices.data))
        self.assertEqual(self.client.get(self.queue, self.filters).data["count"], 0)

    def test_rejection_notifies_proposer_and_does_not_publish_school(self):
        from notifications.models import Notification
        pk = self.submit()
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(f"{self.queue}{pk}/review/", {"action": "approve"}).status_code, 403)
        self.client.force_authenticate(self.cfo)
        self.assertEqual(self.client.post(f"{self.queue}{pk}/review/", {"action": "reject"}).status_code, 400)
        rejected = self.client.post(f"{self.queue}{pk}/review/", {"action": "reject", "note": "Confirm the delivery address."})
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.assertFalse(School.objects.exists())
        self.assertEqual(self.client.get(self.queue, self.filters).data["results"][0]["status"], "Rejected")
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title="School rejected").exists())
