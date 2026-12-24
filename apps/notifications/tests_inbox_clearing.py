"""Clearing an inbox archives the person's own notices, keeps waiting approvals and can be undone."""
from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.notifications.models import Notification, NotificationLog
from apps.notifications.tests_approval_notices import QUIET, InboxMixin
from apps.procurement.models import PurchaseRequisition
from apps.procurement.services.requisition_workflow import RequisitionWorkflowService
from apps.procurement.tests.approval_fixtures import grant_approval, set_position

BASE = '/api/v1/notifications/'


@override_settings(ROOT_URLCONF='apps.notifications.tests_approval_notices', **QUIET)
class InboxClearingTests(InboxMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.me, self.other = [get_user_model().objects.create_user(
            f'clear-{index}', email=f'clear-{index}@example.test') for index in range(2)]
        for user in (self.me, self.other):
            grant_approval(user)
            set_position(user, 'Procurement Manager')
        Notification.objects.all().delete()
        self.requisition('PR-WAITING')
        self.waiting_notice = Notification.objects.get()
        self.read = self.notice('Read', is_read=True, status='READ')
        self.unread = self.notice('Unread')
        self.old = self.notice('Old unread', days=45)
        self.theirs = self.notice('Theirs', recipient=self.other, is_read=True, status='READ')
        self.client = self.client_for(self.me)

    def requisition(self, number):
        with self.captureOnCommitCallbacks(execute=True):
            pr = PurchaseRequisition.objects.create(
                pr_number=number, title='Pipes', issued_by=self.other, status='submitted', po_applicable=False,
                approval_workflow_config=[{'level': 0, 'role': 'Procurement Manager', 'stage': 'Procurement Review',
                                           'user_id': str(self.me.pk), 'approver_name': self.me.username,
                                           'status': 'pending', 'assignment_id': str(uuid4())}])
            RequisitionWorkflowService._notify_level(pr, pr.approval_workflow_config, 0)
        return pr

    def notice(self, title, *, days=0, **fields):
        row = Notification.objects.create(**{'recipient': self.me, 'title': title, 'message': title, 'status': 'SENT', **fields})
        if days:
            Notification.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=days))
        return row

    def inbox(self, user=None):
        return {row['id'] for row in self.client_for(user or self.me).get(BASE).data['results']}

    def clear(self, scope):
        as_of = self.client.get(f'{BASE}clear_preview/').data['as_of']
        return self.client.post(f'{BASE}clear/', {'scope': scope, 'as_of': as_of}, format='json')

    def test_preview_counts_every_choice_and_changes_nothing(self):
        before = list(Notification.objects.order_by('pk').values())
        data = self.client.get(f'{BASE}clear_preview/').data
        self.assertEqual({key: data[key] for key in ('finished', 'old', 'all', 'waiting')},
                         {'finished': 1, 'old': 1, 'all': 3, 'waiting': 1})
        self.assertEqual(list(Notification.objects.order_by('pk').values()), before)

    def test_each_choice_clears_only_its_notices(self):
        for scope, gone in (('finished', {self.read.pk}), ('old', {self.old.pk}),
                            ('all', {self.unread.pk})):
            before = self.inbox()
            response = self.clear(scope)
            self.assertEqual((response.status_code, response.data['cleared']), (200, 1), scope)
            self.assertEqual(before - self.inbox(), gone, scope)
        self.assertEqual(self.inbox(), {self.waiting_notice.pk})
        self.assertEqual(self.unread_total(), 1)
        self.assertIn(self.theirs.pk, self.inbox(self.other))

    def unread_total(self):
        return self.client.get(f'{BASE}unread_count/').data['unread_count']

    def test_a_waiting_approval_stays_even_when_read_and_old(self):
        Notification.objects.filter(pk=self.waiting_notice.pk).update(
            is_read=True, status='READ', created_at=timezone.now() - timedelta(days=90))
        for scope in ('finished', 'old', 'all'):
            self.clear(scope)
        self.assertEqual(self.inbox(), {self.waiting_notice.pk})
        self.assertEqual(len(self.waiting(self.me)), 1)

    def test_an_outdated_approval_notice_is_closed_and_cleared(self):
        # Finished before notices were closed automatically: no signal has run for it.
        PurchaseRequisition.objects.all().update(status='approved')
        self.assertEqual(len(self.waiting(self.me)), 1)
        self.assertEqual(self.clear('finished').data['cleared'], 2)
        self.waiting_notice.refresh_from_db()
        self.assertEqual(self.waiting_notice.status, 'ARCHIVED')
        self.assertTrue(self.waiting_notice.metadata['approval_obsolete'])

    def test_undo_restores_the_same_notices_with_their_status(self):
        before, unread = self.inbox(), self.unread_total()
        batch = self.clear('all').data['batch']
        self.assertEqual(self.unread_total(), 1)
        self.assertEqual(self.client_for(self.other).post(f'{BASE}restore/', {'batch': batch}, format='json').data['restored'], 0)
        self.assertEqual(self.client.post(f'{BASE}restore/', {'batch': batch}, format='json').data['restored'], 3)
        self.assertEqual((self.inbox(), self.unread_total()), (before, unread))
        self.read.refresh_from_db()
        self.assertEqual(self.read.status, 'READ')
        self.assertEqual(self.client.post(f'{BASE}restore/', {'batch': batch}, format='json').data['restored'], 0)
        self.assertEqual(NotificationLog.objects.filter(action='RESTORED').count(), 3)

    def test_undo_does_not_bring_back_an_earlier_clear(self):
        self.clear('finished')
        batch = self.clear('old').data['batch']
        self.client.post(f'{BASE}restore/', {'batch': batch}, format='json')
        self.assertIn(self.old.pk, self.inbox())
        self.assertNotIn(self.read.pk, self.inbox())

    def test_a_notice_that_arrives_after_the_preview_stays(self):
        as_of = self.client.get(f'{BASE}clear_preview/').data['as_of']
        late = self.notice('Late')
        self.client.post(f'{BASE}clear/', {'scope': 'all', 'as_of': as_of}, format='json')
        self.assertEqual(self.inbox(), {self.waiting_notice.pk, late.pk})

    def test_mark_all_as_read_does_not_bring_cleared_notices_back(self):
        self.clear('all')
        self.client.post(f'{BASE}mark_all_as_read/')
        self.assertEqual(self.inbox(), {self.waiting_notice.pk})
        self.assertEqual(self.client.get(f'{BASE}stats/').data['total_count'], 1)

    def test_clearing_an_empty_choice_and_bad_input(self):
        self.clear('all')
        self.assertEqual(self.clear('all').data, {'cleared': 0, 'waiting': 1, 'batch': None})
        self.assertEqual(self.client.post(f'{BASE}clear/', {'scope': 'everything'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(f'{BASE}restore/', {'batch': 'x'}, format='json').status_code, 400)
