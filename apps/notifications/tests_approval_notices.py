"""Approvals and Notifications agree: a finished request closes its notices for every recipient."""
from io import StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.enquiry_workflow import _notify_requisition_stage_assignment
from apps.core.models import Enquiry
from apps.hr_core.models import HRWorkflowEvent
from apps.hr_core.workflows import HRWorkflowService
from apps.notifications import tests_hr_delivery
from apps.notifications.delivery import notification_action_url
from apps.notifications.models import Notification
from apps.procurement.models import PurchaseOrder, PurchaseRequisition, Vendor
from apps.procurement.services.procurement_lifecycle import delete_order, delete_requisition
from apps.procurement.services.purchase_order_approvals import notify_assigned_approvers
from apps.procurement.services.requisition_workflow import RequisitionWorkflowService
from apps.procurement.tests.approval_fixtures import grant_approval, set_position
from apps.rbac.route_guard import secure_module_endpoints

urlpatterns = [
    path('api/v1/notifications/', include('apps.notifications.urls')),
    path('api/v1/hr/', include('apps.hr_core.urls')),
    path('api/v1/enquiry/', include('apps.core.urls_enquiry')),
]
secure_module_endpoints(urlpatterns)  # The same action guard as config/urls.py.
QUIET = {'TEAMS_APPROVAL_WEBHOOK_URL': '', 'WEB_PUSH_VAPID_PRIVATE_KEY': '',
         'EMAIL_BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}


class InboxMixin:
    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def unread(self, user):
        return self.client_for(user).get('/api/v1/notifications/unread_count/').data['unread_count']

    def waiting(self, user):
        """Approval notices the inbox list still shows as waiting for this person."""
        rows = self.client_for(user).get('/api/v1/notifications/').data['results']
        return [row for row in rows if row['awaiting_decision']]


@override_settings(ROOT_URLCONF=__name__, **QUIET)
class ProcurementNoticeTests(InboxMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.first, self.second, self.requester = [get_user_model().objects.create_user(
            f'notices-{index}', email=f'notices-{index}@example.test') for index in range(3)]
        for user in (self.first, self.second, self.requester):
            grant_approval(user)
            set_position(user, 'Procurement Manager')
        Notification.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            self.pr = PurchaseRequisition.objects.create(
                pr_number='PR-NOTICE', title='Pipes', issued_by=self.requester, status='submitted', po_applicable=False,
                approval_workflow_config=[self.stage(self.first)])
            RequisitionWorkflowService._notify_level(self.pr, self.pr.approval_workflow_config, 0)
            self.po = PurchaseOrder.objects.create(
                po_number='PO-NOTICE', title='Pipes', created_by=self.requester, total_amount='100.00', pr_reference=self.pr,
                vendor=Vendor.objects.create(vendor_code='NOTICE', name='Supplier'), approval_log=[self.stage(self.first)])
            notify_assigned_approvers(self.po)
        self.assertEqual(len(self.waiting(self.first)), 2)

    @staticmethod
    def stage(user, **fields):
        return {'level': 0, 'role': 'Procurement Manager', 'stage': 'Procurement Review', 'user_id': str(user.pk),
                'user_email': user.email, 'approver_email': user.email, 'status': 'pending', 'assignment_id': str(uuid4()), **fields}

    def pr_notice(self):
        return Notification.objects.get(recipient=self.first, metadata__entity_type='purchase_recommendation',
                                        metadata__event_type='approval_assignment')

    def test_a_decided_requisition_closes_its_notice_and_leaves_the_order_waiting(self):
        self.assertEqual(self.unread(self.first), 2)
        self.pr.status, self.pr.approval_workflow_config = 'approved', [self.stage(self.first, status='approved')]
        with self.captureOnCommitCallbacks(execute=True):
            self.pr.save()
        self.assertEqual([row['metadata']['entity_type'] for row in self.waiting(self.first)], ['purchase_order'])
        self.assertEqual(self.unread(self.first), 1)
        notice = self.pr_notice()
        self.assertTrue(notice.is_read)
        self.assertEqual(notice.logs.filter(action='approval_closed').count(), 1)

    def test_an_edit_that_keeps_the_request_pending_changes_no_notice(self):
        self.pr.title = 'Longer pipes'
        with self.captureOnCommitCallbacks(execute=True):
            self.pr.save()
        self.assertEqual(len(self.waiting(self.first)), 2)
        self.assertEqual(self.unread(self.first), 2)

    def test_reassignment_moves_the_waiting_notice_to_the_new_approver(self):
        self.pr.approval_workflow_config = [self.stage(self.second)]
        with self.captureOnCommitCallbacks(execute=True):
            self.pr.save()
            RequisitionWorkflowService._notify_level(self.pr, self.pr.approval_workflow_config, 0)
        self.assertEqual([row['metadata']['entity_type'] for row in self.waiting(self.first)], ['purchase_order'])
        self.assertEqual(len(self.waiting(self.second)), 1)

    def test_a_request_sent_for_approval_again_is_announced_again(self):
        workflow = self.pr.approval_workflow_config
        for status in ('cancelled', 'submitted'):
            self.pr.status = status
            with self.captureOnCommitCallbacks(execute=True):
                self.pr.save()
        self.assertEqual(len(self.waiting(self.first)), 1)
        with self.captureOnCommitCallbacks(execute=True):
            RequisitionWorkflowService._notify_level(self.pr, workflow, 0)
            RequisitionWorkflowService._notify_level(self.pr, workflow, 0)
        self.assertEqual(len(self.waiting(self.first)), 2)

    def test_deleting_an_order_closes_every_notice_and_removes_dead_links(self):
        info = Notification.objects.create(recipient=self.second, title='Order created', message='For information', status='SENT',
            action_url=f'/procurement/orders/{self.po.pk}',
            metadata={'po_id': str(self.po.pk), 'entity_type': 'purchase_order', 'entity_id': str(self.po.pk), 'event_type': 'po_created'})
        with self.captureOnCommitCallbacks(execute=True):
            delete_order(self.po.pk)
        self.assertEqual([row['metadata']['entity_type'] for row in self.waiting(self.first)], ['purchase_recommendation'])
        info.refresh_from_db()
        self.assertFalse(info.is_read)  # information stays in the inbox
        for notice in Notification.objects.filter(metadata__po_id=str(self.po.pk)):
            self.assertTrue(notice.metadata['record_removed'])
            self.assertEqual(notification_action_url(notice), '/notifications')

    def test_deleting_a_requisition_keeps_the_surviving_order_notice(self):
        with self.captureOnCommitCallbacks(execute=True):
            delete_requisition(self.pr.pk)
        self.assertEqual([row['metadata']['entity_type'] for row in self.waiting(self.first)], ['purchase_order'])

    def test_a_rolled_back_change_closes_nothing(self):
        self.pr.status = 'cancelled'
        with self.captureOnCommitCallbacks(execute=False):
            self.pr.save()
        self.assertEqual(len(self.waiting(self.first)), 2)

    def test_tidy_up_command_lists_first_and_closes_only_when_asked(self):
        PurchaseRequisition.objects.filter(pk=self.pr.pk).update(status='cancelled')  # finished before this feature
        out = StringIO()
        call_command('close_finished_approval_notices', stdout=out)
        self.assertIn('still look open: 1 (1 unread)', out.getvalue())
        self.assertEqual(len(self.waiting(self.first)), 2)
        call_command('close_finished_approval_notices', '--apply', stdout=out)
        self.assertIn('Closed: 1', out.getvalue())
        self.assertEqual([row['metadata']['entity_type'] for row in self.waiting(self.first)], ['purchase_order'])


@override_settings(ROOT_URLCONF=__name__, **QUIET)
class LeaveNoticeTests(InboxMixin, TestCase):
    setUp = tests_hr_delivery.HRNotificationEligibilityTests.setUp
    notice = tests_hr_delivery.HRNotificationEligibilityTests.notice

    def test_cancelled_leave_closes_the_approver_notice_and_keeps_the_result_for_the_employee(self):
        cache.clear()
        self.notice(self.manager)
        result = self.notice(self.employee, title='Leave request updated',
                             metadata={'leave_request_id': str(self.request.pk), 'requires_action': False})
        self.assertEqual(len(self.waiting(self.manager)), 1)
        with self.captureOnCommitCallbacks(execute=True):
            HRWorkflowService.cancel(self.instance, self.hr, 'Not needed')
            self.request.status = 'CANCELLED'
            self.request.save()
        self.assertEqual(self.waiting(self.manager), [])
        result.refresh_from_db()
        self.assertFalse(result.is_read)

    def test_referral_closes_the_notice_of_the_previous_reviewer(self):
        self.notice(self.manager)
        HRWorkflowEvent.objects.create(instance=self.instance, event_type='referred', stage_code='manager_review')
        self.manager_task.assigned_to = self.hr
        with self.captureOnCommitCallbacks(execute=True):
            self.manager_task.save()
        self.assertEqual(self.waiting(self.manager), [])


@override_settings(ROOT_URLCONF=__name__, **QUIET)
class ManpowerRequestTests(InboxMixin, TestCase):
    def setUp(self):
        cache.clear()
        self.manager, self.other = [get_user_model().objects.create_user(
            f'manpower-{index}', email=f'manpower-{index}@example.test') for index in range(2)]
        for user in (self.manager, self.other):
            grant_approval(user, 'hr_self_service')
            set_position(user, 'Project Manager')
        self.enquiry = Enquiry.objects.create(
            name='Requester', email='requester@example.test', phone='1', subject='Piping Engineer', message='Need one',
            inquiry_type='talent_requisition', approval_required=True, approval_status='pending', status='assigned',
            assigned_to=self.manager, assigned_at=timezone.now(), requisition_details={
                'job_title': 'Piping Engineer', 'num_positions': '1', 'reason': 'new_position', 'current_stage': 0,
                'approval_stages': [{'key': 'reporting_manager', 'label': 'Reporting Manager',
                                     'approver_id': self.manager.pk, 'status': 'pending'}]})
        _notify_requisition_stage_assignment(self.enquiry)

    def queue(self, user):
        return [row for row in self.client_for(user).get('/api/v1/hr/assigned-approvals/').data['results'] if row['kind'] == 'manpower']

    def test_both_pages_show_the_request_to_its_approver_until_it_is_decided(self):
        self.assertEqual(self.queue(self.other), [])
        row, = self.queue(self.manager)
        self.assertEqual(len(self.waiting(self.manager)), 1)
        command = row['decisions']['reject']
        payload = {**command['payload'], 'note': 'No budget'}
        self.assertEqual(self.client_for(self.other).post(f"/api/v1{command['url']}", payload, format='json').status_code, 403)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client_for(self.manager).post(f"/api/v1{command['url']}", payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.requisition_details['approval_stages'][0]['comment'], 'No budget')
        self.assertEqual(self.queue(self.manager), [])
        self.assertEqual(self.waiting(self.manager), [])

    def test_handing_the_enquiry_to_a_colleague_keeps_the_step_with_its_approver(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.enquiry.assigned_to, self.enquiry.assigned_at = self.other, timezone.now()
            self.enquiry.save()
        call_command('close_finished_approval_notices', '--apply', stdout=StringIO())
        self.assertEqual(len(self.queue(self.manager)), 1)
        self.assertEqual(len(self.waiting(self.manager)), 1)
        self.assertEqual(self.queue(self.other), [])
        # Once the step itself moves on, it leaves the first approver on both pages.
        with self.captureOnCommitCallbacks(execute=True):
            stages = [{**self.enquiry.requisition_details['approval_stages'][0], 'status': 'approved'},
                      {'key': 'hr', 'label': 'HR Approval', 'approver_id': self.other.pk, 'status': 'pending'}]
            self.enquiry.requisition_details = {**self.enquiry.requisition_details, 'approval_stages': stages, 'current_stage': 1}
            self.enquiry.save()
        self.assertEqual((self.queue(self.manager), self.waiting(self.manager)), ([], []))
        self.assertEqual(len(self.queue(self.other)), 1)

    def test_a_deleted_request_leaves_neither_page_waiting(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.enquiry.delete()
        self.assertEqual(self.queue(self.manager), [])
        self.assertEqual(self.waiting(self.manager), [])
