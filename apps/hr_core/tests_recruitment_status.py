"""Candidate statuses: the offer steps, their rules."""
from django.test import override_settings

from apps.hr_core.models import HRAuditEvent, RecruitmentCandidate
from apps.hr_core.recruitment import advance_status, conversion_block
from apps.hr_core.recruitment_status import STATUSES
from apps.hr_core.tests_help_desk import HelpDeskTestCase
from apps.procurement.tests.approval_fixtures import grant_approval

CANDIDATES = '/api/v1/hr/recruitment-candidates/'


@override_settings(ROOT_URLCONF='apps.hr_core.tests_help_desk')
class StatusRulesTests(HelpDeskTestCase):
    def setUp(self):
        super().setUp()
        self.hr = self.user('hadi', 'HR Administrator', self.role('hr_admin', 'hr_management'))
        self.candidate = RecruitmentCandidate.objects.create(
            name='Omar Example', email='omar.candidate@example.test', position='Process Engineer',
            department='Engineering', status='Applied')
        self.url = f'{CANDIDATES}{self.candidate.pk}/'

    def move(self, status, note='', user=None, **extra):
        return self.api(user or self.hr).post(f'{self.url}status/', {'status': status, 'note': note, **extra}, format='json')

    def options(self, user=None):
        return {row['value']: row for row in self.api(user or self.hr).get(self.url).data['status_options']}

    def test_the_full_offer_route(self):
        for status, note in (('Shortlisted', ''), ('Interview', ''), ('Selected', ''), ('Management Approval', ''),
                             ('Offer Sent', 'Example Director'), ('Offer Accepted', '')):
            response = self.move(status, note)
            self.assertEqual(response.status_code, 200, (status, response.data))
            self.assertEqual(response.data['status'], status)
        self.assertTrue(response.data['conversion']['allowed'])
        labels = [row['label'] for row in response.data['timeline']]
        self.assertIn('Status: Management Approval → Offer Sent (changed by HR). Approved by (name): Example Director', labels)

    def test_steps_cannot_be_skipped(self):
        for status in ('Management Approval', 'Offer Sent', 'Offer Accepted', 'Offer Declined', 'Hired', 'Onboarding', 'Joined', 'Nonsense', ''):
            self.assertEqual(self.move(status).status_code, 400, status)
            self.assertEqual(self.api(self.hr).patch(self.url, {'status': status}, format='json').status_code, 400, status)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Applied')
        options = self.options()
        self.assertEqual(list(options), list(STATUSES))
        self.assertEqual((options['Offer Sent']['allowed'], options['Offer Sent']['hint']), (False, 'after Management Approval'))
        self.assertTrue(options['Shortlisted']['allowed'])

    def test_offer_needs_an_approver_a_position_an_email_and_no_negative_interview(self):
        RecruitmentCandidate.objects.filter(pk=self.candidate.pk).update(status='Management Approval')
        self.assertIn('required', str(self.move('Offer Sent').data))
        self.assertEqual(self.api(self.hr).patch(self.url, {'status': 'Offer Sent'}, format='json').status_code, 400)
        for field, bad, good in (('position', '', 'Engineer'), ('email', '', 'a@example.test'),
                                 ('interview_outcome', 'not_proceeding', '')):
            RecruitmentCandidate.objects.filter(pk=self.candidate.pk).update(**{field: bad})
            self.assertEqual(self.move('Offer Sent', 'Director').status_code, 400, field)
            RecruitmentCandidate.objects.filter(pk=self.candidate.pk).update(**{field: good})
        self.assertEqual(self.move('Offer Sent', 'Director').status_code, 200)

    def test_open_offer_waits_and_a_declined_offer_can_be_revised(self):
        for status in ('Management Approval', 'Offer Sent', 'Offer Declined'):
            self.candidate.status = status
            self.assertFalse(advance_status(self.candidate, 'Pending docs'))
            self.assertIn('Offer Accepted', conversion_block(self.candidate))
        self.candidate.save()
        self.assertEqual(self.move('Selected').status_code, 400)
        self.assertEqual(self.move('Offer Sent').status_code, 200)
        self.assertEqual(self.move('Offer Declined', 'Salary').status_code, 200)
        self.assertTrue(HRAuditEvent.objects.filter(metadata__label__endswith='Reason: Salary').exists())

    def test_rejecting_needs_approval_permission_and_can_be_undone(self):
        self.assertEqual(self.options()['Rejected']['hint'], 'needs approval permission')
        self.assertEqual(self.move('Rejected').status_code, 403)
        grant_approval(self.hr, 'hr_management')
        self.assertTrue(self.options()['Rejected']['allowed'])
        # The general edit form can never record a rejection, even with the permission.
        self.assertEqual(self.api(self.hr).patch(self.url, {'status': 'Rejected'}, format='json').status_code, 403)
        self.assertEqual(self.move('Rejected', 'Not a match').status_code, 200)
        self.assertEqual(self.move('Shortlisted').status_code, 200)

    def test_stale_page_and_people_outside_hr_are_refused(self):
        self.assertEqual(self.move('Shortlisted', **{'from': 'Interview'}).status_code, 400)
        self.assertIn(self.move('Shortlisted', user=self.employee).status_code, (403, 404))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Applied')

    def test_new_candidates_start_early_in_the_pipeline(self):
        data = {'name': 'New', 'email': 'new@example.test', 'position': 'Engineer', 'department': 'Engineering'}
        api = self.api(self.hr)
        self.assertEqual(api.post(CANDIDATES, {**data, 'status': 'Shortlisted'}, format='json').status_code, 201)
        self.assertEqual(api.post(CANDIDATES, data, format='json').data['status'], 'Applied')
        self.assertEqual(api.post(CANDIDATES, {**data, 'status': 'Offer Sent'}, format='json').status_code, 400)

    def test_no_migration_is_needed(self):
        self.assertEqual(max(map(len, STATUSES)), 19)
        self.assertLessEqual(19, RecruitmentCandidate._meta.get_field('status').max_length)
