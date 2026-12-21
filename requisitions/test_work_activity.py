from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from audit.models import AuditLog
from .models import Requisition, Solicitation, SolicitationRequisition, CatalogueWorkflowDecision
from .serializers import RequisitionSerializer
from .work_activity import activity_for_requests


@override_settings(PMS_OPEN_ACCESS=False)
class WorkActivityTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username='request-owner')
        self.jane = User.objects.create_user(username='jane', first_name='Jane', last_name='Officer')
        self.other = User.objects.create_user(username='other')
        self.req = Requisition.objects.create(requester=self.owner, title='Keyboard', status='APPROVED')
        self.hidden = Requisition.objects.create(requester=self.other, title='Private draft')

    def event(self, actor=None, target=None, **kwargs):
        target = target or self.req
        return AuditLog.objects.create(actor=actor, object_type=target._meta.label,
            object_id=str(target.pk), module='requisitions', action=kwargs.pop('action', 'update'), **kwargs)

    def test_action_identity_and_time_without_private_payloads(self):
        self.event(self.jane, details='Private note', changes={'secret': 'hidden'}, ip_address='127.0.0.1')
        self.event(self.other, action='view')
        self.event(self.other, status='failure')
        self.event(self.other, target=self.hidden)
        events = activity_for_requests([self.req.pk])[self.req.pk]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['actor_id'], self.jane.pk)
        self.assertEqual(events[0]['actor_name'], 'Jane Officer')
        self.assertEqual(events[0]['action'], 'Updated')
        self.assertEqual(set(events[0]), {'id', 'actor_id', 'actor_name', 'action', 'subject', 'timestamp'})

    def test_deleted_or_missing_person_is_not_guessed(self):
        self.event(actor_name_snapshot='Former colleague')
        self.event()
        names = {event['actor_name'] for event in activity_for_requests([self.req.pk])[self.req.pk]}
        self.assertEqual(names, {'Former colleague', 'Person not recorded'})

    def test_grouped_sourcing_attributes_each_visible_lot(self):
        doc = Solicitation.objects.create(requisition=self.req, kind='RFQ', created_by=self.jane,
            closing_at=timezone.now() + timedelta(days=3), instructions='Please submit a quotation.')
        SolicitationRequisition.objects.create(solicitation=doc, requisition=self.hidden)
        self.event(self.jane, target=doc, action='create')
        result = activity_for_requests([self.hidden.pk])
        self.assertEqual(set(result), {self.hidden.pk})
        self.assertEqual(result[self.hidden.pk][0]['subject'], 'Sourcing document')

    def test_catalogue_decisions_include_actor_without_private_reason(self):
        CatalogueWorkflowDecision.objects.create(requisition=self.req, actor=self.jane,
            revision=1, action='approve', reason='Private decision note')
        event = activity_for_requests([self.req.pk])[self.req.pk][0]
        self.assertEqual(event['actor_name'], 'Jane Officer')
        self.assertEqual(event['action'], 'Approved')
        self.assertNotIn('reason', event)

    def test_batch_queries_do_not_grow_per_request(self):
        self.event(self.jane)
        with CaptureQueriesContext(connection) as single:
            activity_for_requests([self.req.pk])
        with CaptureQueriesContext(connection) as multiple:
            activity_for_requests([self.req.pk, self.hidden.pk])
        self.assertEqual(len(single), len(multiple))

    def test_viewer_does_not_change_recorded_actor(self):
        self.event(self.jane)
        for viewer in (self.jane, self.other):
            serializer = RequisitionSerializer(context={'request': SimpleNamespace(user=viewer)})
            self.assertEqual(serializer.get_work_activity(self.req)[0]['actor_id'], self.jane.pk)

    def test_attribution_is_read_only(self):
        serializer = RequisitionSerializer(instance=self.req, data={'work_activity': [{'actor_id': self.other.pk}]}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('work_activity', serializer.validated_data)

    def test_request_access_still_protects_private_draft(self):
        self.jane.groups.add(Group.objects.get_or_create(name='Procurement Officer')[0])
        self.event(self.other, target=self.hidden)
        client = APIClient()
        client.force_login(self.jane)
        self.assertEqual(client.get(f'/api/requisitions/{self.hidden.pk}/').status_code, 404)
        self.event(self.jane)
        response = client.get(f'/api/requisitions/{self.req.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['work_activity'][0]['actor_id'], self.jane.pk)
