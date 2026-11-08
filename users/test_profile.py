import base64
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase


class PersonalProfileTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='grace', first_name='Grace', last_name='Akello')

    def test_profile_requires_authentication(self):
        self.assertIn(self.client.get('/api/users/me/').status_code, (401, 403))

    def test_save_reload_and_remove_photo_without_changing_permissions(self):
        self.client.force_authenticate(self.user)
        photo = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xff\xe0photo\xff\xd9').decode()
        result = self.client.patch('/api/users/me/', {'photo_url': photo, 'is_superuser': True}, format='json')
        self.assertEqual(result.status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)
        self.assertEqual(self.client.get('/api/users/me/').data['photo_url'], photo)
        self.assertEqual(self.client.patch('/api/users/me/', {'photo_url': ''}, format='json').status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.photo_url, '')

    def test_invalid_photo_is_rejected(self):
        self.client.force_authenticate(self.user)
        result = self.client.patch('/api/users/me/', {'photo_url': 'data:text/html;base64,abcd'}, format='json')
        self.assertEqual(result.status_code, 400)
