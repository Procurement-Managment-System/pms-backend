from datetime import datetime
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from audit.models import AuditLog
from departments.models import Campus


@override_settings(PMS_OPEN_ACCESS=False)
class DashboardActivityConnectionTests(APITestCase):
    url = '/api/frontend/dashboard/'

    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_user(username='activity-admin', is_staff=True)
        self.owner = users.create_user(username='activity-owner')
        self.other = users.create_user(username='activity-other')
        Campus.objects.create(name='Main', code='ACT-MAIN', owner=self.owner)
        Campus.objects.create(name='Other', code='ACT-OTHER', owner=self.other)
        self.client.force_authenticate(self.admin)

    def log(self, date, actor=None, module='users', status='success'):
        event = AuditLog.objects.create(actor=actor or self.owner, module=module, status=status)
        AuditLog.objects.filter(pk=event.pk).update(created_at=datetime.fromisoformat(date).replace(tzinfo=ZoneInfo('Africa/Kampala')))

    def fetch(self, **filters):
        return self.client.get(self.url, {'from': '2025-12-31', 'to': '2026-01-02', 'workspaceId': 'Main', **filters})

    def test_explicit_historical_range_returns_exact_dates_counts_and_workspace(self):
        self.log('2025-12-30T23:59:59')
        self.log('2025-12-31T00:00:00')
        self.log('2026-01-02T23:59:59')
        self.log('2026-01-03T00:00:00')
        self.log('2026-01-01T12:00:00', actor=self.other)
        response = self.fetch()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['activity']['total'], 2)
        self.assertEqual([(p['date'], p['value']) for p in response.data['activity']['points']], [
            ('2025-12-31', 1), ('2026-01-01', 0), ('2026-01-02', 1),
        ])

    def test_module_and_status_counts_use_all_records_not_recent_feed_limit(self):
        for _ in range(15):
            self.log('2026-01-01T01:00:00', module='configuration')
        self.log('2026-01-01T01:00:00', module='configuration', status='failed')
        self.log('2026-01-01T01:00:00', module='users')
        response = self.fetch(module='configuration', status='success')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['activity']['total'], 15)
        self.assertEqual(response.data['activity']['points'][1]['value'], 15)

    def test_single_day_without_activity_is_a_real_zero(self):
        response = self.fetch(**{'from': '2024-02-29', 'to': '2024-02-29'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['activity']['points'], [{'date': '2024-02-29', 'label': 'Feb 29', 'value': 0}])

    def test_invalid_or_incomplete_ranges_are_rejected(self):
        for query in [
            {'from': '2026-01-02'},
            {'from': 'invalid', 'to': '2026-01-02'},
            {'from': '2026-01-02', 'to': '2025-12-31'},
            {'from': '2024-01-01', 'to': '2026-01-01'},
        ]:
            self.assertEqual(self.client.get(self.url, query).status_code, 400)

    def test_non_admin_cannot_read_admin_activity(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.fetch().status_code, 403)
