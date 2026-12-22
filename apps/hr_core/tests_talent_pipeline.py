"""Man Power Request -> Open job handoff, the Open jobs detail, and automatic pipeline status moves."""
import json
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from apps.hr_core.models import HRAuditEvent, RecruitmentCandidate, RecruitmentFormInvitation, RecruitmentOpening
from apps.hr_core.recruitment import advance_status

from apps.notifications.models import Notification

from .tests_help_desk import DESK, GENERAL, HelpDeskTestCase

OPENINGS = '/api/v1/hr/recruitment-openings/'
CANDIDATES = '/api/v1/hr/recruitment-candidates/'
REQUISITION = {'req_department': 'AI', 'job_title': 'Machine Learning Engineer', 'num_positions': '2',
               'hiring_manager': 'Head of AI', 'proposed_salary': 'AED 25,000', 'reason': 'New project',
               'justification': 'Model development for the new platform.', 'target_join_date': '2027-02-01'}


@override_settings(ROOT_URLCONF='apps.hr_core.tests_help_desk')
class ManPowerToOpenJobTests(HelpDeskTestCase):
    def manpower(self):
        self.submit(inquiry_type='talent_requisition', service='talent_requisition', hr_topic='',
                    subject='Man Power Request – Machine Learning Engineer', message='Two ML engineers.',
                    requisition=json.dumps(REQUISITION))
        from apps.core.models import Enquiry
        return Enquiry.objects.latest('pk')

    def at_hr_stage(self, enquiry, *, approver=None):
        """Put the request at its HR Approval stage, optionally with nobody assigned (the stuck case)."""
        details = dict(enquiry.requisition_details)
        stages = [dict(stage) for stage in details['approval_stages']]
        index = next(i for i, stage in enumerate(stages) if stage['key'] == 'hr')
        for stage in stages[:index]:
            stage.update(status='approved', decided_at=timezone.now().isoformat(), decided_by_name='Line Manager')
        stages[index].update(approver_id=approver.pk if approver else None,
                             approver_name=approver.get_full_name() if approver else '')
        details.update(approval_stages=stages, current_stage=index)
        enquiry.requisition_details = details
        enquiry.assigned_to = approver
        enquiry.save()
        return enquiry

    def test_hr_desk_staff_are_hr_approvers_and_the_job_opens_after_final_approval(self):
        enquiry = self.at_hr_stage(self.manpower())
        # Stuck request (nobody assigned): any HR desk member may approve the HR stage.
        response = self.api(self.hr2).post(f'{GENERAL}{enquiry.pk}/requisition/', {'decision': 'approved'},
                                           format='json')
        self.assertEqual(response.status_code, 200, response.data)
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.approval_status, 'approved')
        opening = RecruitmentOpening.objects.get(requisition=enquiry)
        self.assertEqual((opening.title, opening.positions, opening.is_open), ('Machine Learning Engineer', 2, True))
        # Employees and general managers still cannot approve.
        self.assertEqual(self.api(self.manager).post(f'{GENERAL}{enquiry.pk}/requisition/',
                                                     {'decision': 'approved'}, format='json').status_code, 403)

    def test_stuck_request_gets_an_hr_approver_and_is_listed_as_waiting(self):
        enquiry = self.at_hr_stage(self.manpower())
        rows = self.api(self.admin).get(f'{OPENINGS}pending-requests/').data
        row = next(item for item in rows if item['id'] == enquiry.pk)
        self.assertEqual((row['title'], row['waiting_on']), ('Machine Learning Engineer', 'HR Approval'))
        self.assertTrue(row['approver'])
        enquiry.refresh_from_db()
        self.assertIn(enquiry.assigned_to_id, {self.hr.pk, self.hr2.pk})

    def test_open_job_shows_request_approvals_and_candidates(self):
        enquiry = self.at_hr_stage(self.manpower(), approver=self.hr)
        self.api(self.hr).post(f'{GENERAL}{enquiry.pk}/requisition/', {'decision': 'approved', 'comment': 'Budgeted'},
                               format='json')
        RecruitmentCandidate.objects.create(name='Lina Example', email='lina@example.test',
                                            position='machine learning engineer', department='AI', status='Applied')
        job = next(item for item in self.api(self.admin).get(OPENINGS).data['results']
                   if item['requisition'] == enquiry.pk)
        details = job['request_details']
        self.assertEqual(details['reference'], enquiry.reference)
        self.assertEqual(details['proposed_salary'], 'AED 25,000')
        self.assertEqual(details['approvals'][-1]['status'], 'approved')
        self.assertEqual(details['approvals'][-1]['comment'], 'Budgeted')
        self.assertEqual([person['name'] for person in job['candidates']], ['Lina Example'])
        self.assertFalse(any(item['id'] == enquiry.pk
                             for item in self.api(self.admin).get(f'{OPENINGS}pending-requests/').data))


@override_settings(ROOT_URLCONF='apps.hr_core.tests_help_desk')
class PipelineStatusTests(HelpDeskTestCase):
    def setUp(self):
        super().setUp()
        self.opening = RecruitmentOpening.objects.create(title='Process Engineer', department='Engineering')
        self.candidate = RecruitmentCandidate.objects.create(
            name='Omar Example', email='omar.candidate@example.test', position='Process Engineer',
            department='Engineering', status='Applied')

    def history(self):
        return list(HRAuditEvent.objects.filter(object_type='recruitment_candidate', object_id=str(self.candidate.pk),
                                                action='recruitment.status').values_list('metadata__label', flat=True))

    def test_status_only_moves_forward_and_never_touches_rejected_or_hired(self):
        self.assertFalse(advance_status(self.candidate, 'Invited'))
        self.assertTrue(advance_status(self.candidate, 'Selected', reason='test'))
        self.assertEqual(self.history(), ['Status: Applied → Selected (test)'])
        for final in ('Rejected', 'Hired'):
            self.candidate.status = final
            self.assertFalse(advance_status(self.candidate, 'Pending docs'))

    def test_suitable_interview_outcome_selects_the_candidate(self):
        self.candidate.status = 'Interview'
        self.candidate.save()
        response = self.api(self.admin).patch(f'{CANDIDATES}{self.candidate.pk}/', {'interview_outcome': 'suitable'},
                                              format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Selected')
        self.assertIn('Status: Interview → Selected (interview outcome: suitable)', self.history())
        labels = [row['label'] for row in self.api(self.admin).get(f'{CANDIDATES}{self.candidate.pk}/').data['timeline']]
        self.assertIn('Status: Interview → Selected (interview outcome: suitable)', labels)

    def test_manual_status_change_is_recorded_in_history(self):
        self.api(self.admin).patch(f'{CANDIDATES}{self.candidate.pk}/', {'status': 'Interview'}, format='json')
        self.assertEqual(self.history(), ['Status: Applied → Interview (changed by HR)'])

    def test_sending_the_pre_onboarding_form_sets_pending_docs(self):
        self.candidate.status, self.candidate.interview_outcome = 'Selected', 'suitable'
        self.candidate.save()
        response = self.api(self.admin).post('/api/v1/hr/recruitment-forms/',
                                             {'kind': 'pre_onboarding', 'candidate': self.candidate.pk,
                                              'opening': self.opening.pk}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Pending docs')
        self.assertTrue(RecruitmentFormInvitation.objects.filter(candidate=self.candidate,
                                                                 expires_at__gt=timezone.now() + timedelta(days=1)))


@override_settings(ROOT_URLCONF='apps.hr_core.tests_help_desk')
class MoveToTalentAcquisitionTests(ManPowerToOpenJobTests):
    """HR Help Desk: an approved Man Power Request moves to Talent Acquisition in one click."""

    def move(self, enquiry, user=None):
        return self.api(user or self.hr).post(f'{DESK}{enquiry.pk}/talent-acquisition/', {}, format='json')

    def test_pending_request_cannot_move_until_approved(self):
        enquiry = self.at_hr_stage(self.manpower(), approver=self.hr)
        detail = self.api(self.hr).get(f'{DESK}{enquiry.pk}/').data['enquiry']
        self.assertFalse(detail['can_move_to_talent'])
        self.assertIsNone(detail['talent_opening'])
        response = self.move(enquiry)
        self.assertEqual(response.status_code, 400)
        self.assertIn('waiting for approval', response.data['detail'])
        self.assertFalse(RecruitmentOpening.objects.filter(requisition=enquiry).exists())

    def test_approved_request_moves_once_and_completes_on_the_desk(self):
        enquiry = self.at_hr_stage(self.manpower(), approver=self.hr)
        self.api(self.hr).post(f'{GENERAL}{enquiry.pk}/requisition/', {'decision': 'approved'}, format='json')
        detail = self.api(self.hr).get(f'{DESK}{enquiry.pk}/').data['enquiry']
        self.assertTrue(detail['can_move_to_talent'])
        response = self.move(enquiry)
        self.assertEqual(response.status_code, 200, response.data)
        opening = RecruitmentOpening.objects.get(requisition=enquiry)
        self.assertEqual(response.data['opening_id'], opening.pk)
        self.assertEqual(response.data['enquiry']['talent_opening']['id'], opening.pk)
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status, 'resolved')
        self.assertIn('Talent Acquisition', enquiry.resolution_summary)
        self.assertTrue(Notification.objects.filter(recipient=enquiry.requester, title__startswith='Position opened').exists())
        # Moving again changes nothing and creates no second position.
        self.assertEqual(self.move(enquiry).status_code, 200)
        self.assertEqual(RecruitmentOpening.objects.filter(requisition=enquiry).count(), 1)
        # Only HR desk staff may move it.
        self.assertEqual(self.move(enquiry, self.employee).status_code, 403)

    def test_rejected_or_hr_enquiry_cannot_move(self):
        enquiry = self.at_hr_stage(self.manpower(), approver=self.hr)
        self.api(self.hr).post(f'{GENERAL}{enquiry.pk}/requisition/', {'decision': 'rejected'}, format='json')
        self.assertIn('not approved', self.move(enquiry).data['detail'])
        hr_enquiry = self.submit()
        self.assertIn('Only a Man Power Request', self.move(hr_enquiry).data['detail'])
