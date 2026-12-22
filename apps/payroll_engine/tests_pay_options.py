"""UAE pay options: amounts, and the safety rules they share. Every person is made up."""
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster
from apps.payroll.models import EmployeeLeaveMonthly, EmployeeLeaveRecord, LeaveRequest, LeaveType

from .models import PayrollAdjustment, PayrollRun, Payslip
from .services.pay_options import (
    OPTIONS, TITLES, days_outside, end_of_service_days, service_years, unpaid_sick_days, working_days,
)
from .services.run_generator import generate_monthly_run
from .test_support import active_profile, grant_payroll

API = '/api/v1/payroll-engine/'
# December 2099: the 1st is a Tuesday and there are 23 Monday-to-Friday days.
YEAR, MONTH, FIRST, LAST = 2099, 12, date(2099, 12, 1), date(2099, 12, 31)
MID = date(2099, 12, 15)


class PayOptionTestCase(TestCase):
    def setUp(self):
        switch = mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': 'all'})
        switch.start()
        self.addCleanup(switch.stop)
        self.hr = self.login('hr', 'hr_manager')

    def login(self, name, role=None):
        user = get_user_model().objects.create_user(username=name, email=f'{name}@example.test')
        if role:
            grant_payroll(user, role, actions=('read', 'create', 'update', 'delete'))
        else:
            active_profile(user)
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def person(self, code, joined=date(2090, 1, 1), left=None, **extra):
        values = {'employment_status': 'active', 'payroll_basic': '2300', 'payroll_nationality_group': 'Expats', **extra}
        return EmployeeMaster.objects.create(
            employee_number=code, employee_code=code, emp_code=code, first_name='Sample', last_name=code,
            email=f'{code}@example.test', join_date=joined, exit_date=left, payroll_full_name=f'Sample {code}',
            payroll_enabled=True, payroll_payment_mode='WPS', **values)

    def leave(self, code, category, start, end, **extra):
        kind, _ = LeaveType.objects.get_or_create(code=f'T-{category}'[:10], defaults={'name': category, 'category': category})
        return LeaveRequest.objects.create(employee_code=code, employee_name=code, leave_type=kind, start_date=start,
                                           end_date=end, **{'status': 'APPROVED', **extra})

    def proposal(self, key, client=None, **params):
        return (client or self.hr).get(f'{API}pay-options/{key}/', {'year': YEAR, 'month': MONTH, **params})

    def lines(self, key, **params):
        response = self.proposal(key, **params)
        self.assertEqual(response.status_code, 200, response.content)
        return {line['employee_no']: line for line in response.data['lines']}

    def send(self, key, *codes, client=None, **extra):
        return (client or self.hr).post(f'{API}pay-options/{key}/send/', {
            'year': YEAR, 'month': MONTH, 'employee_nos': list(codes), **extra}, format='json')

    def build(self, overwrite=False):
        return generate_monthly_run(YEAR, MONTH, overwrite=overwrite,
                                    attendance_snapshot={'year': YEAR, 'month': MONTH, 'employees': []})


class PartMonthTests(PayOptionTestCase):
    def test_counts_only_working_days(self):
        self.assertEqual(working_days(FIRST, LAST), 23)
        self.assertEqual(days_outside(MID, None, FIRST, LAST), 10)
        self.assertEqual(days_outside(None, MID, FIRST, LAST), 12)  # the 15th itself is paid
        self.assertEqual(days_outside(date(2099, 12, 8), MID, FIRST, LAST), 17)
        self.assertEqual(days_outside(date(2100, 1, 5), None, FIRST, LAST), 23)
        self.assertEqual(days_outside(None, date(2099, 11, 5), FIRST, LAST), 23)

    def test_lists_joiners_and_leavers_only(self):
        self.person('FULL')
        self.person('FIRST', joined=FIRST)
        self.person('JOIN', joined=MID)
        self.person('LEAVE', left=MID)
        self.person('LASTDAY', left=LAST)
        self.person('LATER', joined=date(2100, 1, 4))
        self.person('GONE', left=date(2099, 11, 30))
        lines = self.lines('part-month')
        self.assertEqual({k: (v['amount'], v['preselect']) for k, v in lines.items()}, {
            'JOIN': ('1000.00', True), 'LEAVE': ('1200.00', True), 'LATER': ('2300.00', False), 'GONE': ('2300.00', False)})
        self.assertNotIn('_employee_id', lines['JOIN'])

    def test_allowances_count_and_problems_are_never_sent(self):
        self.person('ALLOW', joined=MID, payroll_housing='1000', payroll_transport='200', payroll_home_leave='100')
        self.person('NODATE', employment_status='exited')
        self.person('SWAP', joined=MID, left=FIRST)
        self.person('ZERO', joined=MID, payroll_basic='0')
        lines = self.lines('part-month')
        self.assertEqual(lines['ALLOW']['amount'], '1565.22')
        self.assertEqual([lines[c]['problem'] for c in ('NODATE', 'SWAP', 'ZERO')], ['Check dates', 'Check dates', 'No salary saved'])
        self.assertEqual(self.send('part-month', 'NODATE', 'SWAP', 'ZERO').data['skipped'], ['NODATE', 'SWAP', 'ZERO'])
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_weekend_joiner_is_not_listed(self):
        self.person('AUG', joined=date(2099, 8, 2))  # 1 and 2 August 2099 are a weekend
        self.assertEqual(self.lines('part-month', month=8), {})

    def test_whole_month_out_pays_exactly_zero(self):
        self.person('LATER', joined=date(2100, 1, 4), payroll_basic='3333.33')
        self.send('part-month', 'LATER')
        self.build()
        self.assertEqual(Payslip.objects.get().net_payable, D('0'))


class SharedSafetyTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        self.joiner = self.person('JOIN', joined=MID)

    def test_sending_twice_never_deducts_twice(self):
        first, second = self.send('part-month', 'JOIN'), self.send('part-month', 'JOIN')
        self.assertEqual((first.status_code, first.data['created'], second.data['created'], second.data['updated']), (201, 1, 0, 1))
        item = PayrollAdjustment.objects.get()
        self.assertEqual((item.status, item.kind, item.amount, item.created_by.username), ('pending', 'deduction', D('1000'), 'hr'))

    def test_payroll_run_applies_it_once_and_keeps_it_on_rebuild(self):
        self.send('part-month', 'JOIN')
        self.build()
        self.assertEqual(Payslip.objects.get().net_payable, D('1300'))
        self.assertEqual(self.lines('part-month')['JOIN']['status'], 'applied')
        self.assertEqual(self.send('part-month', 'JOIN').data['skipped'], ['JOIN'])
        self.build(overwrite=True)
        slip = Payslip.objects.get()
        self.assertEqual((slip.net_payable, slip.line_items.count()), (D('1300'), 1))

    def test_existing_draft_takes_it_after_rebuild(self):
        run = self.build()
        self.assertEqual(self.send('part-month', 'JOIN').data['draft_run_id'], run.pk)
        self.assertEqual(Payslip.objects.get().net_payable, D('2300'))
        self.build(overwrite=True)
        self.assertEqual(Payslip.objects.get().net_payable, D('1300'))

    def test_cancelled_item_is_sent_again_only_on_purpose(self):
        self.send('part-month', 'JOIN')
        PayrollAdjustment.objects.update(status='cancelled')
        line = self.lines('part-month')['JOIN']
        self.assertEqual((line['status'], line['preselect']), ('cancelled', False))
        self.send('part-month', 'JOIN')
        self.assertEqual(PayrollAdjustment.objects.filter(status='pending').count(), 1)

    def test_changed_dates_are_flagged(self):
        self.send('part-month', 'JOIN')
        EmployeeMaster.objects.filter(pk=self.joiner.pk).update(join_date=date(2099, 12, 8))
        self.assertIn('was sent before', self.lines('part-month')['JOIN']['notes'][0])
        self.send('part-month', 'JOIN')
        self.assertEqual(PayrollAdjustment.objects.get().amount, D('500'))
        EmployeeMaster.objects.filter(pk=self.joiner.pk).update(join_date=FIRST)
        self.assertEqual(self.lines('part-month')['JOIN']['status'], 'remove')

    def test_similar_item_is_flagged_and_not_preselected(self):
        PayrollAdjustment.objects.create(employee_id=self.joiner.pk, target_year=YEAR, target_month=MONTH, kind='deduction',
                                         component_code='absent', label='Absent', amount=100)
        line = self.lines('part-month')['JOIN']
        self.assertEqual((line['preselect'], len(line['notes'])), (False, 1))

    def test_approved_and_past_months_are_read_only(self):
        self.build()
        for status in ('hr_approved', 'finance_approved', 'released'):
            PayrollRun.objects.update(status=status)
            self.assertIn('approved', self.proposal('part-month').data['blocked_reason'])
            self.assertEqual(self.send('part-month', 'JOIN').status_code, 400)
        self.assertIn('passed', self.proposal('part-month', year=2020, month=1).data['blocked_reason'])
        self.assertEqual(self.send('part-month', 'JOIN', year=2020, month=1).status_code, 400)
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_only_payroll_roles_can_see_or_send(self):
        staff, finance = self.login('staff'), self.login('finance', 'finance')
        for key in OPTIONS:
            self.assertEqual(self.proposal(key, staff).status_code, 403)
            self.assertEqual(self.send(key, 'JOIN', client=staff).status_code, 403)
            self.assertEqual(self.send(key, 'JOIN', client=finance).status_code, 403)

    def test_bad_input(self):
        for params in ({'month': 13}, {'year': 'x'}, {'rate': 'x'}, {'rate': '-1'}, {'rate': '31'}, {'rate': 'nan'}):
            self.assertEqual(self.proposal('social-insurance', **params).status_code, 400, params)
        self.assertEqual(self.send('part-month').status_code, 400)
        self.assertEqual(self.send('end-of-service', 'JOIN', daily_salaries={'JOIN': 0}).status_code, 400)
        self.assertEqual(self.send('end-of-service', 'JOIN', daily_salaries=[1]).status_code, 400)

    def test_each_option_has_its_own_switch(self):
        def shown():
            return [row['key'] for row in self.hr.get(f'{API}catalog/').data['uae_pay_options']]
        self.assertEqual(shown(), list(TITLES))
        with mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': 'sick-leave'}):
            self.assertEqual(shown(), ['sick-leave'])
            self.assertEqual((self.proposal('sick-leave').status_code, self.proposal('part-month').status_code,
                              self.send('part-month', 'JOIN').status_code), (200, 404, 404))
        import os
        with mock.patch.dict('os.environ'):
            os.environ.pop('PAYROLL_UAE_OPTIONS')
            self.assertEqual(shown(), [])  # DEBUG is off in tests, as on the live system
        self.assertEqual(self.proposal('unknown').status_code, 404)


class EndOfServiceTests(PayOptionTestCase):
    def test_service_years_and_days(self):
        self.assertEqual(service_years(date(2020, 1, 1), date(2020, 12, 31)), 1)
        self.assertEqual(service_years(date(2020, 2, 29), date(2021, 2, 28)), 1)
        self.assertEqual(service_years(date(2020, 1, 1), date(2024, 12, 31), D('366')), 4)  # 2020 is a leap year
        self.assertEqual(service_years(date(2020, 1, 1), date(2020, 1, 10), D('30')), 0)
        self.assertEqual([end_of_service_days(D(y)) for y in ('0.99', '1', '2.5', '5', '7', '60')],
                         [0, 21, D('52.5'), 105, 165, 720])

    def test_amounts_use_basic_salary_only(self):
        self.person('SHORT', joined=date(2099, 6, 1), left=MID)
        self.person('TWO', joined=date(2097, 12, 16), left=MID, payroll_basic='3000', payroll_housing='5000')
        self.person('SEVEN', joined=date(2092, 12, 16), left=MID, payroll_basic='3000')
        self.person('STAYS')
        lines = self.lines('end-of-service')
        self.assertEqual(set(lines), {'SHORT', 'TWO', 'SEVEN'})
        self.assertEqual(lines['SHORT']['problem'], 'Nothing due')
        self.assertEqual((lines['TWO']['amount'], lines['SEVEN']['amount']), ('4200.00', '16500.00'))

    def test_unpaid_leave_is_taken_off_service(self):
        self.person('AWAY', joined=date(2097, 12, 16), left=MID, payroll_basic='3000')
        self.leave('AWAY', 'unpaid', date(2098, 3, 1), date(2098, 3, 31))
        self.leave('AWAY', 'unpaid', date(2098, 5, 1), date(2098, 5, 31), status='PENDING')
        line = self.lines('end-of-service')['AWAY']
        self.assertIn('31 unpaid leave days', line['notes'][0])
        self.assertEqual(line['amount'], str((D(100) * 21 * (1 + D(334) / 365)).quantize(D('0.01'))))

    def test_nationals_are_left_to_the_pension(self):
        self.person('UAE', left=MID, payroll_nationality_group='Emirati')
        self.assertEqual(self.lines('end-of-service')['UAE']['problem'], 'Pension')
        self.assertEqual(self.send('end-of-service', 'UAE').data['skipped'], ['UAE'])

    def test_typed_daily_salary(self):
        self.person('TWO', joined=date(2097, 12, 16), left=MID, payroll_basic='3000')
        self.send('end-of-service', 'TWO', daily_salaries={'TWO': '150'})
        item = PayrollAdjustment.objects.get()
        self.assertEqual((item.amount, item.kind, item.component_code), (D('6300'), 'earning', 'eosb'))
        self.assertIn('AED 150.00 a day', item.description)

    def test_is_paid_once_even_if_the_month_or_date_changes(self):
        person = self.person('TWO', joined=date(2090, 12, 16), left=date(2099, 11, 16), payroll_basic='3000')
        self.assertEqual(self.send('end-of-service', 'TWO').data['created'], 1)
        january = self.proposal('end-of-service', year=2100, month=1).data['lines'][0]
        self.assertEqual(january['status'], 'other_month')
        EmployeeMaster.objects.filter(pk=person.pk).update(exit_date=MID)
        self.assertEqual(self.send('end-of-service', 'TWO').data['updated'], 1)
        self.assertEqual(PayrollAdjustment.objects.count(), 1)
        self.assertIn(str(MID), PayrollAdjustment.objects.get().description)

    def test_payment_reaches_the_payslip_in_full(self):
        self.person('TWO', joined=date(2097, 12, 16), left=MID, payroll_basic='3000')
        self.send('end-of-service', 'TWO')
        self.build()
        self.assertEqual(Payslip.objects.get().net_payable, D('7200'))

    def test_is_refused_in_a_month_with_unpaid_leave(self):
        self.person('TWO', joined=date(2097, 12, 16), left=MID, payroll_basic='3000')
        self.leave('TWO', 'unpaid', date(2099, 12, 1), date(2099, 12, 2))
        self.assertEqual(self.lines('end-of-service')['TWO']['problem'], 'Use another month')
        self.assertEqual(self.send('end-of-service', 'TWO').data['skipped'], ['TWO'])


class FinalLeaveTests(PayOptionTestCase):
    def record(self, code, **extra):
        return EmployeeLeaveRecord.objects.create(employee_code=code, employee_name=code, year=YEAR,
                                                  joining_date=date(2090, 1, 1), **extra)

    def test_balance_stops_on_the_last_working_day(self):
        self.person('LEAVE', left=MID, payroll_basic='2200')
        record = self.record('LEAVE', annual_entitlement=24, carryforward=2, total_taken=10)
        EmployeeLeaveMonthly.objects.create(record=record, month=3, taken=10)
        line = self.lines('final-leave')['LEAVE']
        # 2 brought in + 11 full months x 2 + 2 x 15/31 - 10 taken = 14.97 days x 100
        self.assertEqual(line['amount'], '1497.00')
        self.assertIn('14.97 days', line['calculation'])

    def test_problems_are_explained(self):
        self.person('NONE', left=MID)
        self.person('OVER', left=MID)
        self.record('OVER', total_taken=30)
        lines = self.lines('final-leave')
        self.assertEqual((lines['NONE']['problem'], lines['OVER']['problem']), ('No leave record', 'Nothing due'))
        self.assertIn('more than earned', lines['OVER']['calculation'])

    def test_sent_as_leave_payment_and_survives_rebuild(self):
        self.person('LEAVE', left=MID, payroll_basic='2200')
        self.record('LEAVE')
        self.send('final-leave', 'LEAVE')
        self.build()
        net = Payslip.objects.get().net_payable
        self.assertGreater(net, D('2200'))
        self.build(overwrite=True)
        self.assertEqual(Payslip.objects.get().net_payable, net)


class SickLeaveTests(PayOptionTestCase):
    def test_pay_levels(self):
        start = date(2099, 1, 1)
        days = {start + timedelta(days=n): D('1') for n in range(50)}
        # 15 full, 30 half, 5 unpaid; January holds days 1-31, February days 32-50
        self.assertEqual(unpaid_sick_days(days, start, date(2099, 1, 31)), (D('8'), 50))
        self.assertEqual(unpaid_sick_days(days, date(2099, 2, 1), date(2099, 2, 28)), (D('12'), 50))
        self.assertEqual(unpaid_sick_days({start: D('0.5')}, start, start), (0, D('0.5')))

    def test_days_add_up_through_the_year(self):
        self.person('SICK', payroll_basic='3000')
        self.person('FINE', payroll_basic='3000')
        self.leave('SICK', 'sick', date(2099, 3, 1), date(2099, 3, 12))
        self.leave('SICK', 'sick', date(2099, 12, 7), date(2099, 12, 13))  # days 13 to 19: 4 at half pay
        self.leave('FINE', 'sick', date(2099, 12, 7), date(2099, 12, 9))
        self.leave('FINE', 'sick', date(2098, 12, 1), date(2098, 12, 31))  # last year does not count
        lines = self.lines('sick-leave')
        self.assertEqual({k: v['amount'] for k, v in lines.items()}, {'SICK': '200.00'})
        self.assertEqual(self.lines('sick-leave', month=3), {})
        self.send('sick-leave', 'SICK')
        self.build()
        self.assertEqual(Payslip.objects.get(employee__employee_number='SICK').net_payable, D('2800'))

    def test_overlapping_requests_count_once(self):
        self.person('SICK', payroll_basic='3000')
        for _ in range(2):
            self.leave('SICK', 'sick', date(2099, 12, 1), date(2099, 12, 16))
        self.assertEqual(self.lines('sick-leave')['SICK']['amount'], '50.00')

    def test_probation_is_left_to_hr(self):
        self.person('NEW', joined=date(2099, 10, 1), probation_end_date=date(2100, 3, 31))
        self.leave('NEW', 'sick', date(2099, 12, 7), date(2099, 12, 8))
        self.assertEqual(self.lines('sick-leave')['NEW']['problem'], 'On probation')


class SocialInsuranceTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        self.person('UAE', payroll_basic='10000', payroll_nationality_group='Emirati')
        self.person('GCC', payroll_basic='10000', payroll_nationality_group='GCC Nationals')
        self.person('EXPAT', payroll_basic='10000')

    def test_nothing_is_calculated_without_a_rate(self):
        lines = self.lines('social-insurance')
        self.assertEqual({k: v['problem'] for k, v in lines.items()}, {'UAE': 'Enter the rate', 'GCC': 'Other rules'})
        self.assertEqual(self.send('social-insurance', 'UAE', 'GCC').data['created'], 0)

    def test_rate_and_salary_limit(self):
        line = self.lines('social-insurance', rate='5')['UAE']
        self.assertEqual((line['amount'], line['preselect']), ('500.00', False))
        self.assertEqual(self.lines('social-insurance', rate='11', salary_limit='8000')['UAE']['amount'], '880.00')
        sent = self.send('social-insurance', 'UAE', 'EXPAT', rate='5')
        self.assertEqual((sent.data['created'], sent.data['skipped']), (1, ['EXPAT']))

    def test_sent_line_stays_sent_when_the_rate_box_is_empty(self):
        self.send('social-insurance', 'UAE', rate='5')
        line = self.lines('social-insurance')['UAE']
        self.assertEqual((line['status'], line['amount'], line['notes']), ('sent', '500.00', []))
        self.assertEqual(self.send('social-insurance', 'UAE').data['skipped'], ['UAE'])
        self.assertEqual(PayrollAdjustment.objects.get().amount, D('500'))
