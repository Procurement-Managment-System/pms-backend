"""Tests for notification privacy and read actions."""
from core.testing import requires_auth 
 
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from .models import Notification

User = get_user_model()


class NotificationAPITests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="notice-user", password="pass12345")
        self.other = User.objects.create_user(username="other-user", password="pass12345")

    def test_user_only_sees_own_notifications(self):
        Notification.objects.create(recipient=self.other, title="Private", message="secret")
        Notification.objects.create(recipient=self.user, title="Mine", message="hello")
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/notifications/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["title"] for row in response.data["results"]], ["Mine"])

    def test_user_can_mark_own_notification_read(self):
        item = Notification.objects.create(recipient=self.user, title="Hello", message="World")
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/notifications/{item.id}/read/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item.refresh_from_db()
        self.assertTrue(item.is_read)
        self.assertIsNotNone(item.read_at)

    def test_user_cannot_mark_another_users_notification_read(self):
        item = Notification.objects.create(recipient=self.other, title="Private", message="secret")
        self.client.force_authenticate(self.user)
        response = self.client.post(f"/api/notifications/{item.id}/read/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
