"""Requests raised under "Human Resource" go to the HR Help Desk, never to the general queue.

Covers HR enquiries and Man Power Requests (inquiry_type 'talent_requisition').
"""
import json

from django.core import mail
from django.test import override_settings

from apps.core.hr_help_desk import workspace_url
from apps.notifications.models import Notification

from .tests_help_desk import DESK, GENERAL, HelpDeskTestCase

REQUISITION = {'req_department': 'Piping', 'job_title': 'Piping Engineer', 'num_positions': '2',
               'hiring_manager': 'Head of Piping', 'proposed_salary': 'AED 20,000'}


@override_settings(ROOT_URLCONF='apps.hr_core.tests_help_desk')
class HRDeskRoutingTests(HelpDeskTestCase):
    def manpower(self):
        return self.submit(inquiry_type='talent_requisition', service='talent_requisition', hr_topic='',
                           subject='Man Power Request – Piping Engineer', message='Two engineers for the new project.',
                           requisition=json.dumps(REQUISITION))

    def general_ids(self, user):
        response = self.api(user).get(GENERAL)
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id'] for row in response.data['results']}

    def test_hr_and_manpower_requests_never_reach_the_general_queue(self):
        hr = self.submit()
        manpower = self.manpower()
        other = self.submit(inquiry_type='finance_request', service='finance_request', hr_topic='')
        # Not even for a Super Admin or a manager who also holds the HR module.
        for user in (self.admin, self.head, self.manager):
            self.assertEqual(self.general_ids(user), {other.pk}, user.username)
            for enquiry in (hr, manpower):
                self.assertEqual(self.api(user).get(f'{GENERAL}{enquiry.pk}/').status_code, 404)
        stats = self.api(self.admin).get(f'{GENERAL}stats/').data
        self.assertNotIn('hr', {row['name'] for row in stats['by_type']})
        self.assertNotIn('talent_requisition', {row['name'] for row in stats['by_type']})

    def test_hr_desk_lists_hr_and_manpower_requests(self):
        hr = self.submit()
        manpower = self.manpower()
        rows = {row['id']: row for row in self.api(self.hr).get(f'{DESK}?view=all').data['results']}
        self.assertEqual(set(rows), {hr.pk, manpower.pk})
        self.assertEqual(rows[manpower.pk]['hr_topic_label'], 'Man Power Request')
        only = self.api(self.hr).get(f'{DESK}?view=all&topic=manpower').data['results']
        self.assertEqual([row['id'] for row in only], [manpower.pk])
        unspecified = self.api(self.hr).get(f'{DESK}?view=all&topic=unspecified').data['results']
        self.assertNotIn(manpower.pk, [row['id'] for row in unspecified])
        summary = self.api(self.hr).get(f'{DESK}summary/').data
        self.assertEqual(summary['open_by_topic'].get('manpower'), 1)
        detail = self.api(self.hr).get(f'{DESK}{manpower.pk}/').data['enquiry']
        self.assertTrue(detail['is_manpower'])
        self.assertTrue(detail['awaiting_approval'])
        self.assertEqual(detail['requisition']['job_title'], 'Piping Engineer')
        # Employees and general managers cannot open the HR desk.
        self.assertEqual(self.api(self.manager).get(f'{DESK}{manpower.pk}/').status_code, 403)
        self.assertEqual(self.api(self.employee).get(f'{DESK}{manpower.pk}/').status_code, 403)

    def test_manpower_request_keeps_its_approval_chain(self):
        manpower = self.manpower()
        approver = manpower.assigned_to_id
        for change in ({'assigned_to': self.hr.pk}, {'status': 'in_progress'}, {'topic': 'payroll'}):
            response = self.api(self.hr).patch(f'{DESK}{manpower.pk}/', change, format='json')
            self.assertEqual(response.status_code, 400, change)
        resolve = self.api(self.hr).post(f'{DESK}{manpower.pk}/resolve/', {'summary': 'Done'}, format='json')
        self.assertEqual(resolve.status_code, 400)
        passed = self.api(self.hr).post(f'{DESK}{manpower.pk}/pass/', {'team': 'finance_request', 'reason': 'x'},
                                        format='json')
        self.assertEqual(passed.status_code, 400)
        self.assertIn('stays with Human Resources', passed.data['detail'])
        manpower.refresh_from_db()
        self.assertEqual((manpower.inquiry_type, manpower.assigned_to_id), ('talent_requisition', approver))
        # HR desk staff may read the approval page even without the general enquiry module.
        self.assertEqual(self.api(self.hr).get(f'{GENERAL}{manpower.pk}/requisition/').status_code, 200)

    def test_links_point_to_hr_desk_or_approval_page(self):
        hr = self.submit()
        manpower = self.manpower()
        self.assertEqual(workspace_url(hr), f'/hr/help-desk/{hr.pk}')
        self.assertEqual(workspace_url(manpower), f'/requisition-approvals/{manpower.pk}')
        manpower.approval_status = 'approved'
        self.assertEqual(workspace_url(manpower), f'/hr/help-desk/{manpower.pk}')
        urls = Notification.objects.filter(metadata__enquiry_id__in=[hr.pk, manpower.pk]).values_list('action_url', flat=True)
        self.assertFalse([url for url in urls if url.startswith('/admin/enquiries')], list(urls))

    def test_manpower_request_is_not_emailed_to_the_general_mailbox(self):
        self.manpower()
        self.assertEqual([m.to for m in mail.outbox], [[self.employee.email]])
