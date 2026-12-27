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

    def test_session_returns_only_the_signed_in_accounts_profile_photo(self):
        from django.contrib.auth.models import Group
        other = get_user_model().objects.create_user(username='other', photo_url='https://example.test/other.png')
        self.user.photo_url = 'https://example.test/grace.png'
        self.user.save(update_fields=['photo_url'])
        self.user.groups.add(Group.objects.get_or_create(name='Store Manager')[0])
        self.client.force_login(self.user)
        session = self.client.get('/api/auth/session/').json()
        self.assertEqual(session['user']['id'], str(self.user.pk))
        self.assertEqual(session['user']['photo_url'], self.user.photo_url)
        self.assertNotEqual(session['user']['photo_url'], other.photo_url)
        self.client.force_login(other)
        self.assertEqual(self.client.get('/api/auth/session/').json()['user']['photo_url'], other.photo_url)
        self.client.logout()
        self.assertIsNone(self.client.get('/api/auth/session/').json()['user'])
