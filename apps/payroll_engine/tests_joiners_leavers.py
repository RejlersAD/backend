"""Joiners and leavers on a payroll run, from the recorded dates to the HR approval. Every person is made up."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster

from .models import PayrollAdjustment, PayrollRun, Payslip, PayslipLineItem
from .test_support import active_profile, grant_payroll
from .tests_pay_options import API, FIRST, LAST, MID, PayOptionTestCase


class JoinersLeaversTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        # As on the live system: the UAE pay screens are switched off
        switch = mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': ''})
        switch.start()
        self.addCleanup(switch.stop)
        user = get_user_model().objects.create_user(username='head', email='head@example.test', is_superuser=True)
        grant_payroll(user, 'super_admin', actions=('read', 'create', 'update', 'delete', 'approve'), level=1)
        self.boss = APIClient(raise_request_exception=False)
        self.boss.force_authenticate(user)
        self.person('FULL')
        self.person('JOIN', joined=MID)
        self.person('LEFT', left=date(2099, 11, 20))
        self.run_ = self.build()
        self.url = f'{API}runs/{self.run_.pk}/joiners-leavers/'

    def rows(self, client=None):
        response = (client or self.hr).get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        return {row['employee_no']: row for row in response.data['rows']}

    def add(self, *codes, client=None):
        return (client or self.hr).post(self.url, {'employee_nos': list(codes)}, format='json')

    def net(self, code):
        return Payslip.objects.get(run=self.run_, employee__employee_number=code).net_payable

    def approve(self, **data):
        with mock.patch('apps.payroll_engine.services.workflow.can_transition', return_value=True), \
                mock.patch('apps.payroll_engine.services.workflow._check_role'):
            return self.boss.post(f'{API}runs/{self.run_.pk}/hr-approve/', data, format='json')

    def test_lists_and_adds_amounts_while_the_uae_screens_are_off(self):
        self.assertEqual(self.proposal('part-month').status_code, 404)
        rows = self.rows()
        self.assertEqual({code: row['state'] for code, row in rows.items()}, {'JOIN': 'unsent', 'LEFT': 'unsent'})
        self.assertEqual((D(rows['JOIN']['amount']), rows['LEFT']['preselect']), (D('1000'), False))
        self.assertEqual(self.net('JOIN'), D('2300'))
        response = self.add('JOIN', 'LEFT')
        self.assertEqual((response.status_code, response.data['open']), (200, 0), response.data)
        self.assertEqual((self.net('JOIN'), self.net('LEFT'), self.net('FULL')), (D('1300'), D('0'), D('2300')))
        self.assertEqual(self.add('JOIN').status_code, 200)  # a second click adds nothing
        self.assertEqual((self.net('JOIN'), PayrollAdjustment.objects.count()), (D('1300'), 2))

    def test_a_date_corrected_later_is_asked_again(self):
        self.add('JOIN', 'LEFT')
        EmployeeMaster.objects.filter(employee_number='JOIN').update(join_date=date(2099, 12, 22))
        self.assertEqual(self.rows()['JOIN']['state'], 'check')

    def test_amount_waiting_in_adjustments_asks_for_a_rebuild(self):
        with mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': 'all'}):
            self.send('part-month', 'JOIN')
        self.assertEqual(self.rows()['JOIN']['state'], 'waiting')
        self.build(overwrite=True)
        self.assertEqual(self.rows()['JOIN']['state'], 'done')

    def test_days_already_taken_off_by_hand_are_not_asked_again(self):
        PayslipLineItem.objects.create(payslip=Payslip.objects.get(run=self.run_, employee__employee_number='JOIN'),
                                       kind='deduction', component_code='absent', label='Late start', amount='900')
        self.assertEqual(self.rows()['JOIN']['state'], 'by_hand')

    def test_new_joiner_without_pay_is_listed(self):
        user = get_user_model().objects.create_user(username='newbie', email='newbie@example.test')
        active_profile(user)
        person = self.person('NEW', joined=MID, user=user, employment_status='probation')
        EmployeeMaster.objects.filter(pk=person.pk).update(payroll_enabled=False)
        self.assertEqual(self.rows()['NEW']['state'], 'not_on_payroll')

    def test_hr_approval_warns_once_and_can_go_ahead(self):
        refused = self.approve()
        self.assertEqual((refused.status_code, refused.data['code']), (409, 'joiners_leavers'))
        self.assertIn('2 people', refused.data['error'])
        self.run_.refresh_from_db()
        self.assertEqual(self.run_.status, 'draft')
        self.assertEqual(self.approve(joiners_leavers_checked=True).status_code, 200)
        self.assertEqual(self.add('JOIN').status_code, 409)

    def test_hr_approval_does_not_ask_when_everything_is_settled(self):
        self.add('JOIN', 'LEFT')
        self.assertEqual(self.approve().status_code, 200)

    def test_a_failed_rebuild_leaves_nothing_behind(self):
        from .services.run_generator import GenerationError
        with mock.patch('apps.payroll_engine.services.run_generator.generate_monthly_run',
                        side_effect=GenerationError('Cannot rebuild.')):
            self.assertEqual(self.add('JOIN').status_code, 409)
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_only_payroll_roles(self):
        staff, finance = self.login('staff'), self.login('finance', 'finance')
        self.assertEqual((staff.get(self.url).status_code, self.add('JOIN', client=staff).status_code,
                          self.add('JOIN', client=finance).status_code), (403, 403, 403))
        self.assertEqual((self.add().status_code, self.hr.get(f'{API}runs/999999/joiners-leavers/').status_code), (400, 404))
