"""Joining watch: risk rules, check-ins, backups, withdrawals and the daily reminder."""
from datetime import date, timedelta

from django.test import SimpleTestCase
from django.utils import timezone

from apps.hr_core.joining_watch import assess, send_daily_reminder
from apps.hr_core.models import EmployeeMaster, HRAuditEvent, RecruitmentCandidate, RecruitmentOpening
from apps.hr_core import tests_candidate_conversion as conversion
from apps.notifications.models import Notification
from apps.onboarding.models import OffboardingRecord, OnboardingRecord

BASE = '/api/v1/hr/recruitment-candidates/'
DAY = date(2027, 1, 10)


class RiskRuleTests(SimpleTestCase):
    def level(self, **facts):
        return assess(**{'today': DAY, 'joins': DAY + timedelta(days=20), 'answer': 'confirmed', 'contact_days': 1,
                         'resignation': True, 'form_done': True, **facts})

    def test_levels(self):
        self.assertEqual(self.level(), ('low', []))
        self.assertEqual(self.level(resignation=False)[0], 'medium')
        self.assertEqual(self.level(resignation=False, joins=DAY + timedelta(days=60))[0], 'low')
        self.assertEqual(self.level(answer='no_reply')[0], 'medium')
        self.assertEqual(self.level(answer='no_reply', resignation=False)[0], 'high')
        self.assertEqual(self.level(answer='unsure', contact_days=7)[0], 'high')
        self.assertEqual(self.level(joins=DAY)[0], 'high')
        self.assertIn('passed 1 day ago', self.level(joins=DAY - timedelta(days=1))[1][0])
        self.assertIn('not agreed', self.level(joins=None)[1][0])
        self.assertEqual(self.level(joins=DAY, arrived=True), ('joined', []))


class JoiningWatchTests(conversion.CandidateConversionTests):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.opening = RecruitmentOpening.objects.create(title='process engineer', department='Engineering', is_open=False)
        self.backup = RecruitmentCandidate.objects.create(name='Backup Example', email='b@example.test',
            position='Process Engineer', department='Engineering', status='Shortlisted')
        self.set('Offer Accepted')

    def set(self, status):
        RecruitmentCandidate.objects.filter(pk=self.candidate.pk).update(status=status)
        self.candidate.refresh_from_db()

    def act(self, path, **data):
        return self.client.post(f'{BASE}{self.candidate.pk}/{path}/', data, format='json')

    def row(self):
        response = self.client.get(f'{BASE}joining-watch/')
        self.assertEqual(response.status_code, 200, response.data)
        return next((row for row in response.data['rows'] if row['id'] == self.candidate.pk), None)

    def hire(self, joins):
        response = self.client.post(conversion.CREATE, self.payload(joining_date=str(joins)), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.candidate.refresh_from_db()
        return self.candidate.employee

    def test_plan_check_in_and_forecast(self):
        row = self.row()
        self.assertIn('Joining date not agreed yet', row['reasons'])
        self.assertEqual([item['id'] for item in row['suggestions']], [self.backup.pk])
        joins = self.today + timedelta(days=20)
        self.assertEqual(self.act('joining-plan', joining_date=str(joins), resignation_confirmed=True, backup=self.backup.pk,
                                  search_days=50, backup_days=25).status_code, 200)
        self.assertEqual(self.act('check-in', answer='confirmed').status_code, 200)
        row = self.row()
        self.assertEqual((row['level'], row['days_to_join'], row['backup']['id']), ('low', 20, self.backup.pk))
        self.assertEqual((row['forecast']['with_backup'], row['forecast']['new_search']), (5, 30))
        self.act('check-in', answer='unsure')
        self.assertEqual(self.row()['level'], 'high')
        RecruitmentCandidate.objects.filter(pk=self.backup.pk).update(status='Rejected')
        row = self.row()
        self.assertEqual((row['backup'], row['backup_lost']), (None, True))

    def test_bad_input_is_refused(self):
        for path, data in (('check-in', {'answer': 'maybe'}), ('joining-plan', {'joining_date': 'soon'}),
                           ('joining-plan', {'backup': self.candidate.pk}), ('joining-plan', {'search_days': 0.5}),
                           ('withdrawal', {'outcome': 'withdrew'}), ('withdrawal', {'outcome': 'x', 'reason': 'personal'}),
                           ('withdrawal', {'outcome': 'left_early', 'reason': 'personal'}),
                           ('withdrawal', {'outcome': 'withdrew', 'reason': 'personal', 'close_account': True}),
                           ('withdrawal/undo', {})):
            self.assertEqual(self.act(path, **data).status_code, 400, (path, data))
        self.set('Applied')
        self.assertEqual(self.act('check-in', answer='confirmed').status_code, 400)
        self.assertIsNone(self.row())
        self.assertFalse(HRAuditEvent.objects.filter(object_id=str(self.candidate.pk)).exists())

    def test_withdrawal_before_hiring_reopens_the_position_and_can_be_undone(self):
        self.assertEqual(self.act('withdrawal', outcome='withdrew', reason='personal').status_code, 200)
        self.opening.refresh_from_db(); self.candidate.refresh_from_db()
        self.assertEqual((self.opening.is_open, self.candidate.status), (True, 'Withdrew'))
        row = self.row()
        self.assertEqual((row['level'], row['outcome']['reason'], row['outcome']['position_result']),
                         ('closed', 'Personal or family', 'The position was reopened'))
        self.assertEqual(self.client.post(conversion.CREATE, self.payload(), format='json').status_code, 400)
        self.assertEqual(self.act('status', status='Selected').status_code, 400)
        self.assertEqual(self.act('withdrawal/undo').status_code, 200)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Offer Accepted')

    def test_a_position_closed_on_the_careers_website_is_left_to_the_website(self):
        RecruitmentOpening.objects.filter(pk=self.opening.pk).update(source='rejlers_careers')
        self.assertEqual(self.act('withdrawal', outcome='withdrew', reason='visa').status_code, 200)
        self.opening.refresh_from_db()
        self.assertFalse(self.opening.is_open)
        self.assertIn('careers website', self.row()['outcome']['position_result'])

    def test_no_show_stops_onboarding_and_keeps_the_account_until_hr_decides(self):
        employee = self.hire(self.today)
        self.assertTrue(self.row()['arrival_due'])
        self.assertEqual(self.act('withdrawal', outcome='did_not_join', reason='not_given').status_code, 200)
        record = OnboardingRecord.objects.get(canonical_employee=employee)
        employee.user.refresh_from_db()
        self.assertEqual((record.status, employee.user.is_active), ('cancelled', True))
        self.assertTrue(self.row()['outcome']['account_open'])
        self.assertEqual(self.act('withdrawal/undo').status_code, 200)
        record.refresh_from_db(); self.candidate.refresh_from_db()
        self.assertEqual((record.status, self.candidate.status), ('initiated', 'Hired'))

    def test_closing_the_account_uses_the_normal_exit(self):
        employee = self.hire(self.today + timedelta(days=5))
        response = self.act('withdrawal', outcome='withdrew', reason='better_offer', close_account=True)
        self.assertEqual(response.status_code, 200, response.data)
        employee.user.refresh_from_db()
        self.assertFalse(employee.user.is_active)
        self.assertEqual(EmployeeMaster.objects.get(pk=employee.pk).employment_status, 'exited')
        self.assertTrue(OffboardingRecord.objects.filter(user=employee.user).exists())
        self.assertEqual(self.act('withdrawal/undo').status_code, 400)

    def test_early_leaver_after_joining(self):
        self.hire(self.today - timedelta(days=10))
        self.assertEqual(self.act('status', status='Joined').status_code, 200)
        self.assertEqual(self.row()['level'], 'joined')
        self.assertEqual(self.act('withdrawal', outcome='withdrew', reason='salary').status_code, 400)
        self.assertEqual(self.act('withdrawal', outcome='left_early', reason='salary').status_code, 200)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Left Early')

    def test_daily_reminder_has_numbers_and_no_names(self):
        self.act('joining-plan', joining_date=str(self.today))
        self.assertEqual(send_daily_reminder()['sent'], 1)
        notice = Notification.objects.get(title='Joining watch')
        self.assertIn('1 joining today or overdue', notice.message)
        self.assertNotIn('Amira', notice.message + str(notice.metadata))
        self.set('Rejected')
        self.assertEqual(send_daily_reminder()['sent'], 0)

    def test_people_outside_hr_are_refused(self):
        from django.contrib.auth import get_user_model
        self.client.force_authenticate(get_user_model().objects.create_user('outside', email='outside@example.test'))
        self.assertEqual(self.client.get(f'{BASE}joining-watch/').status_code, 403)
        self.assertEqual(self.act('check-in', answer='confirmed').status_code, 403)


# The inherited conversion tests already run in their own module.
for _name in [name for name in dir(conversion.CandidateConversionTests) if name.startswith('test_')]:
    setattr(JoiningWatchTests, _name, None)
