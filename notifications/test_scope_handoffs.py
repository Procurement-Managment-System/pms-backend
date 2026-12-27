from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta
from approvals.models import ApprovalLevel, ApprovalRule
from rest_framework.test import APITestCase

from catalogue.models import CatalogueSubmission
from catalogue.services import can_review_catalogue
from notifications.models import Notification, NotificationEvent
from notifications.services import notify_user, process_finance_notifications
from notifications import tests as notification_fixtures
from requisitions import test_catalogue_workflow as catalogue_fixtures
from shared_auth.models import AuthIdentity


@override_settings(PMS_SSO_ENABLED=False)
class PublicationNoticeTests(APITestCase):
    def test_catalogue_approval_inbox_only_current_finance_and_no_self(self):
        users = get_user_model().objects
        owner = users.create_user('notice-owner')
        finance = users.create_user('notice-finance')
        cfo = users.create_user('notice-cfo')
        approver = users.create_user('notice-approver')
        for user, role in [(finance, 'Finance'), (cfo, 'CFO'), (approver, 'Approver'), (owner, 'Finance')]:
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        submission = CatalogueSubmission.objects.create(submitted_by=owner, rows=[])
        for user in (owner, finance, cfo, approver):
            alert = notify_user(user, event=NotificationEvent.APPROVAL_REQUEST,
                title='Catalogue awaiting Finance approval', message='Review paper', related=submission)
            self.client.force_authenticate(user)
            response = self.client.get('/api/notifications/')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(bool(response.data['results']), user == finance)
            self.assertEqual(self.client.get(f'/api/notifications/{alert.pk}/').status_code, 200 if user == finance else 404)
            self.assertEqual(can_review_catalogue(user, submission), user == finance)
        finance.groups.clear()
        self.client.force_authenticate(finance)
        self.assertEqual(self.client.get('/api/notifications/').data['results'], [])


@override_settings(OIDC_ISSUER='https://auth.example.test', CATALOGUE_FINANCE_STEP=False)
class LateCatalogueAlertsTests(APITestCase):
    setUp = catalogue_fixtures.CatalogueWorkflowTests.setUp
    call = catalogue_fixtures.CatalogueWorkflowTests.call
    draft = catalogue_fixtures.CatalogueWorkflowTests.draft
    submitted = catalogue_fixtures.CatalogueWorkflowTests.submitted
    review = catalogue_fixtures.CatalogueWorkflowTests.review
    decide_group_as = catalogue_fixtures.CatalogueWorkflowTests.decide_group_as

    def test_late_review_staff_get_fresh_alert_once_and_revocation_hides_it(self):
        AuthIdentity.objects.filter(user__in=[self.expert, self.other_expert]).update(can_review_requests=False)
        req = self.submitted()
        self.client.force_authenticate(self.requester)
        self.assertEqual(self.client.get('/api/notifications/').data['results'], [])
        AuthIdentity.objects.filter(user=self.expert).update(can_review_requests=True)
        process_finance_notifications()
        alerts = Notification.objects.filter(recipient=self.expert, related_type=req._meta.label, related_id=str(req.pk), event=NotificationEvent.APPROVAL_REQUEST)
        self.assertEqual(alerts.count(), 2)
        process_finance_notifications()
        self.assertEqual(alerts.count(), 2)
        self.client.force_authenticate(self.expert)
        self.assertEqual(len(self.client.get('/api/notifications/').data['results']), 2)
        AuthIdentity.objects.filter(user=self.expert).update(can_review_requests=False)
        self.assertEqual(self.client.get('/api/notifications/').data['results'], [])

    def test_late_approver_and_higher_stage_get_fresh_alerts(self):
        AuthIdentity.objects.filter(user__in=[self.academic, self.admin]).update(can_approve_requests=False)
        level = ApprovalLevel.objects.create(name='CFO', role='CFO', order=5)
        ApprovalRule.objects.create(name='Above 225', min_amount=225, level=level)
        req = self.submitted()
        for group in req.approval_groups.all():
            self.review(group.review_tasks.get())
        AuthIdentity.objects.filter(user=self.academic).update(can_approve_requests=True)
        process_finance_notifications()
        approver_alerts = Notification.objects.filter(recipient=self.academic,
            related_id=str(req.pk), title='School/shop group ready for approval')
        self.assertEqual(approver_alerts.count(), 2)
        process_finance_notifications()
        self.assertEqual(approver_alerts.count(), 2)
        for group in req.approval_groups.all():
            response = self.decide_group_as(self.academic, group.pk, {'action':'approve','revision':1})
            self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(req.fulfilment_requests.exists())
        cfo = get_user_model().objects.create_user('late-cfo')
        cfo.groups.add(Group.objects.get_or_create(name='CFO')[0])
        AuthIdentity.objects.create(user=cfo, issuer='https://auth.example.test', subject='late-cfo',
            can_approve_requests=True, permission_codes=['pms.cfo.approve'], grants_checked_at=timezone.now())
        process_finance_notifications()
        cfo_alerts = Notification.objects.filter(recipient=cfo, related_id=str(req.pk), title='Higher catalogue approval required')
        self.assertEqual(cfo_alerts.count(), 1)
        process_finance_notifications()
        self.assertEqual(cfo_alerts.count(), 1)
        self.client.force_authenticate(cfo)
        self.assertEqual(self.client.get('/api/notifications/').data['count'], 1)
        response = self.call(cfo, reverse('catalogue-escalation-decision', args=[req.catalogue_escalations.get().pk]), {'action':'approve','revision':1})
        self.assertEqual(response.status_code, 200, response.data)
        req.refresh_from_db()
        self.assertEqual(req.status, 'COMPLETED')
        self.assertEqual(req.fulfilment_requests.count(), 2)



class LegacyRoleAlertTests(notification_fixtures.FinanceNotificationTests):
    def test_wrong_role_cannot_open_misassigned_legacy_approval(self):
        request = self.pending()
        reader = get_user_model().objects.create_user('general-notice-reader')
        reader.groups.add(Group.objects.get_or_create(name='General User')[0])
        alert = notify_user(reader, event=NotificationEvent.APPROVAL_REQUEST,
            title='Approval request', message='Review paper', related=request,
            approval_level=self.budget_level, submission_at=request.submitted_at)
        self.client.force_authenticate(reader)
        self.assertEqual(self.client.get('/api/notifications/').data['results'], [])
        for suffix in ('', 'read/', 'open/'):
            method = self.client.get if suffix == '' else self.client.post
            self.assertEqual(method(f'/api/notifications/{alert.pk}/{suffix}').status_code, 404)

@override_settings(PMS_SSO_ENABLED=True, OIDC_ISSUER='https://auth.example.test')
class CatalogueConfigurationNoticeTests(APITestCase):
    def test_stale_assignments_and_revoked_finance_cannot_read_or_decide(self):
        from configuration.models import ConfigurationChange
        from configuration.services import can_review_configuration
        from shared_auth.grants import FINANCE_PERMISSION, FINANCE_REVIEW_PERMISSION, REQUEST_PERMISSION
        users = get_user_model().objects
        actors = {}
        for role in ('General User', 'Approver', 'Finance', 'CFO'):
            actor = users.create_user('config-' + role.lower().replace(' ', '-'))
            actor.groups.add(Group.objects.get_or_create(name=role)[0])
            # As Auth's roles grant them: Finance officers also hold Finance review.
            grants = [REQUEST_PERMISSION] + ([FINANCE_PERMISSION] if role in ('Finance', 'CFO') else [])
            grants += [FINANCE_REVIEW_PERMISSION] if role == 'Finance' else []
            AuthIdentity.objects.create(user=actor, issuer='https://auth.example.test',
                subject=actor.username, permission_codes=grants, grants_checked_at=timezone.now())
            actors[role] = actor
        owner = users.create_user('config-owner')
        change = ConfigurationChange.objects.create(tab='Catalogue & categories',
            record={'id':'new-paper-category','name':'Paper category','scope':'All schools','owner':'Finance','value':'Dummy test','status':'Active','code':'PAPER-TEST','details':{'type':'goods'}}, reason='Dummy test', effective=timezone.localdate(),
            status='Pending review', proposed_by=owner)
        change.required_reviewers.set(actors.values())
        for role, actor in actors.items():
            alert = notify_user(actor, event=NotificationEvent.APPROVAL_REQUEST,
                title='Category approval required', message='Review paper group', related=change)
            self.client.force_authenticate(actor)
            expected = role == 'Finance'
            self.assertEqual(can_review_configuration(change, actor), expected)
            inbox = self.client.get('/api/notifications/')
            self.assertEqual(inbox.status_code, 200, inbox.data)
            self.assertEqual(bool(inbox.data['results']), expected)
            self.assertEqual(self.client.get(f'/api/notifications/{alert.pk}/').status_code, 200 if expected else 404)
            queue = self.client.get('/api/configuration/changes/?assigned=true')
            self.assertEqual(queue.status_code, 200, queue.data)
            self.assertEqual(str(change.pk) in [row['id'] for row in queue.data['results']], expected, queue.data)
            if not expected:
                self.assertEqual(self.client.post(f'/api/configuration/changes/{change.pk}/review/',
                    {'action':'reject', 'note':'Unauthorized dummy test'}).status_code, 403)
        finance = actors['Finance']
        AuthIdentity.objects.filter(user=finance).update(grants_checked_at=timezone.now()-timedelta(days=2))
        finance = users.get(pk=finance.pk)
        self.client.force_authenticate(finance)
        self.assertFalse(can_review_configuration(change, finance))
        self.assertEqual(self.client.get('/api/notifications/').data['results'], [])
        AuthIdentity.objects.filter(user=finance).update(grants_checked_at=timezone.now())
        finance = users.get(pk=finance.pk)
        self.client.force_authenticate(finance)
        self.assertEqual(self.client.post(f'/api/configuration/changes/{change.pk}/review/',
            {'action':'reject', 'note':'Authorized dummy test'}).status_code, 200)
