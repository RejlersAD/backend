"""Man Power Request -> Open job handoff, the Open jobs detail, and automatic pipeline status moves."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from apps.core.models import Enquiry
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
class WaitingForApprovalTests(ManPowerToOpenJobTests):
    """The Waiting for approval list, followed through the real approval actions."""

    def setUp(self):
        super().setUp()
        self.hr.is_staff = True  # HR approver who also has Talent Acquisition access
        self.hr.save()

    def waiting(self, enquiry, user=None):
        rows = self.api(user or self.admin).get(f'{OPENINGS}pending-requests/').data
        return next((row for row in rows if row['id'] == enquiry.pk), None)

    def decide(self, enquiry, user, decision='approved'):
        response = self.api(user).post(f'{GENERAL}{enquiry.pk}/requisition/', {'decision': decision}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def two_steps(self):
        """Reporting Manager first, then HR."""
        with patch('apps.core.enquiry_workflow._requester_manager', return_value=self.manager):
            return self.manpower()

    def test_request_is_listed_at_each_step_and_leaves_when_fully_approved(self):
        enquiry = self.two_steps()
        row = self.waiting(enquiry)
        self.assertEqual((row['step'], row['steps'], row['waiting_on'], row['approver']),
                         (1, 2, 'Reporting Manager', self.manager.get_full_name() or self.manager.username))
        self.assertEqual((row['title'], row['department'], str(row['positions'])), ('Machine Learning Engineer', 'AI', '2'))
        self.assertFalse(self.waiting(enquiry, self.hr)['can_approve'])  # not HR's turn yet
        self.decide(enquiry, self.manager)
        self.assertFalse(RecruitmentOpening.objects.filter(requisition=enquiry).exists())
        row = self.waiting(enquiry, self.hr)
        self.assertEqual((row['step'], row['waiting_on'], row['waiting_days'], row['can_approve']), (2, 'HR Approval', 0, True))
        self.decide(enquiry, self.hr)
        self.assertIsNone(self.waiting(enquiry))
        opening = RecruitmentOpening.objects.get(requisition=enquiry)
        self.assertEqual((opening.positions, opening.department, str(opening.target_join_date)), (2, 'AI', '2027-02-01'))

    def test_request_leaves_when_refused_or_closed_and_no_position_opens(self):
        refused, closed = self.two_steps(), self.two_steps()
        self.decide(refused, self.manager, 'rejected')
        closed.status = 'closed'
        closed.save()
        self.assertIsNone(self.waiting(refused))
        self.assertIsNone(self.waiting(closed))
        self.assertFalse(RecruitmentOpening.objects.exists())

    def test_overdue_request_stays_with_its_real_waiting_time(self):
        enquiry = self.two_steps()
        Enquiry.objects.filter(pk=enquiry.pk).update(created_at=timezone.now() - timedelta(days=29), status='escalated')
        self.assertEqual(self.waiting(enquiry)['waiting_days'], 29)
        self.decide(enquiry, self.manager)
        self.assertEqual(self.waiting(enquiry)['waiting_days'], 0)  # a new step starts counting again

    def test_approver_who_left_is_flagged(self):
        enquiry = self.two_steps()
        self.assertFalse(self.waiting(enquiry)['approver_left'])
        self.manager.is_active = False
        self.manager.save()
        self.assertTrue(self.waiting(enquiry)['approver_left'])
        # At the HR step the rest of the HR team can still decide, so nothing is stuck.
        self.at_hr_stage(enquiry, approver=self.manager)
        row = self.waiting(enquiry, self.hr)
        self.assertEqual((row['approver_left'], row['can_approve']), (False, True))

    def replace(self, enquiry, approver, user=None, reason='Manager left'):
        return self.api(user or self.hr).post(f'{OPENINGS}pending-requests/{enquiry.pk}/set-approver/',
                                              {'approver': approver.pk, 'reason': reason}, format='json')

    def stuck(self):
        enquiry = self.two_steps()
        self.manager.is_active = False
        self.manager.save()
        return enquiry

    def test_stuck_step_goes_to_a_new_person_who_can_then_approve(self):
        enquiry = self.stuck()
        self.assertTrue(self.waiting(enquiry, self.hr)['can_change_approver'])
        people = [row['id'] for row in self.api(self.hr).get(f'{OPENINGS}pending-requests/{enquiry.pk}/set-approver/').data]
        self.assertIn(self.colleague.pk, people)
        for person in (self.hr, self.employee, self.manager):  # self, the requester, the one who left
            self.assertNotIn(person.pk, people)
        response = self.replace(enquiry, self.colleague)
        self.assertEqual(response.status_code, 200, response.data)
        row = self.waiting(enquiry, self.hr)
        self.assertEqual((row['step'], row['approver'], row['approver_left'], row['can_change_approver']),
                         (1, 'John Test', False, False))
        enquiry.refresh_from_db()
        self.assertEqual((enquiry.assigned_to, enquiry.approval_status), (self.colleague, 'pending'))
        change = enquiry.requisition_details['approval_stages'][0]['changes'][0]
        self.assertEqual((change['from_name'], change['to_name'], change['by_name'], change['reason']),
                         ('Ivan Test', 'John Test', 'Hana Test', 'Manager left'))
        self.assertTrue(enquiry.activities.filter(action='requisition_approver_changed', actor=self.hr).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.colleague, title__startswith='Approval required').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.employee, title__startswith='New approver').exists())
        # The new person decides step 1, HR step 2, and the position opens with the change in its history.
        self.decide(enquiry, self.colleague)
        self.decide(enquiry, self.hr)
        job = next(item for item in self.api(self.admin).get(OPENINGS).data['results'] if item['requisition'] == enquiry.pk)
        self.assertEqual(job['request_details']['approvals'][0]['changes'][0]['to_name'], 'John Test')

    def test_change_of_approver_is_refused_when_it_should_be(self):
        enquiry = self.two_steps()
        self.assertEqual(self.replace(enquiry, self.colleague).status_code, 400)  # the approver is still here
        self.manager.is_active = False
        self.manager.save()
        for person in (self.hr, self.employee, self.manager):
            self.assertEqual(self.replace(enquiry, person).status_code, 400)
        self.assertEqual(self.replace(enquiry, self.colleague, reason=' ').status_code, 400)
        # Talent Acquisition access alone is not enough: only the HR team may change approvers.
        self.head.is_staff = True  # a department head who holds the HR role
        self.head.save()
        self.assertFalse(self.waiting(enquiry, self.head)['can_change_approver'])
        self.assertEqual(self.replace(enquiry, self.hr2, user=self.head).status_code, 403)
        self.assertEqual(self.replace(enquiry, self.hr2, user=self.employee).status_code, 403)
        before = Enquiry.objects.get(pk=enquiry.pk).requisition_details['approval_stages'][0]
        self.assertEqual((before['approver_id'], 'changes' in before), (self.manager.pk, False))
        self.at_hr_stage(enquiry, approver=self.manager)
        self.assertEqual(self.replace(enquiry, self.colleague).status_code, 400)  # any HR member can decide this step

    def test_only_hr_sees_the_list_and_everyone_on_it_can_open_the_request(self):
        enquiry = self.two_steps()
        self.assertEqual(self.api(self.manager).get(f'{OPENINGS}pending-requests/').status_code, 403)
        for user in (self.admin, self.hr):
            self.assertIsNotNone(self.waiting(enquiry, user))
            self.assertEqual(self.api(user).get(f'{GENERAL}{enquiry.pk}/requisition/').status_code, 200)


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
