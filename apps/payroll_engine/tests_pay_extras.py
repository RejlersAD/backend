"""Salary advances, company costs, Emiratisation, PDF payslip and release notice. Every person is made up."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model

from apps.hr_core.models import EmployeeMaster
from apps.notifications.models import Notification
from apps.payroll.models import EmployeeLeaveMonthly, EmployeeLeaveRecord

from .models import PayrollAdjustment, PayrollCompanyCost, PayrollRun, Payslip
from .services.payroll_reports import _cell
from .services.payslip_pdf import _rows, export_payslip_pdf
from .services.release_notice import send_release_notice
from .services.run_generator import generate_monthly_run
from .services.salary_advances import instalments
from .test_support import active_profile, grant_payroll
from .tests_pay_options import API, MID, PayOptionTestCase


class SalaryAdvanceTests(PayOptionTestCase):
    URL = f'{API}pay-options/salary-advance/'

    def setUp(self):
        super().setUp()
        self.sample = self.person('ADV', payroll_basic='3000')

    def add(self, client=None, **changes):
        data = {'reference': 'a1b2c3d4e5f6', 'employee_no': 'ADV', 'amount': '1000', 'months': 3,
                'paid_in': '2099-11', 'recover_from': '2099-12', **changes}
        return (client or self.hr).post(self.URL, data, format='json')

    def test_instalments_always_add_up(self):
        self.assertEqual(instalments(D('1000'), 3), [D('333.33'), D('333.33'), D('333.34')])
        self.assertEqual(instalments(D('0.05'), 3), [D('0.01'), D('0.01'), D('0.03')])

    def test_creates_the_payment_and_recoveries_across_a_year_end(self):
        self.assertEqual((self.add().status_code, self.add().data['created']), (201, 0))  # the second click adds nothing
        rows = list(PayrollAdjustment.objects.order_by('target_year', 'target_month').values_list(
            'kind', 'target_year', 'target_month', 'amount', 'status'))
        self.assertEqual(rows, [('earning', 2099, 11, D('1000'), 'pending'), ('deduction', 2099, 12, D('333.33'), 'pending'),
                                ('deduction', 2100, 1, D('333.33'), 'pending'), ('deduction', 2100, 2, D('333.34'), 'pending')])

    def test_payroll_applies_it_and_the_list_shows_what_is_left(self):
        self.add()
        for year, month, net in ((2099, 11, '4000'), (2099, 12, '2666.67')):
            run = generate_monthly_run(year, month, attendance_snapshot={'year': year, 'month': month, 'employees': []})
            self.assertEqual(run.payslips.get().net_payable, D(net))
        line = self.hr.get(self.URL).data['advances'][0]
        self.assertEqual((line['amount'], line['recovered'], line['remaining'], line['paid_in'], line['last_recovery']),
                         ('1000.00', '333.33', '666.67', '2099-11', '2100-02'))

    def test_already_paid_advance_only_recovers(self):
        self.assertEqual(self.add(paid_in='').data['created'], 3)
        self.assertFalse(PayrollAdjustment.objects.filter(kind='earning').exists())

    def test_unsafe_plans_are_refused(self):
        bad = [{'amount': '0'}, {'amount': '10.001'}, {'amount': 'x'}, {'months': 0}, {'months': 25}, {'months': 'x'},
               {'paid_in': '2099-12'}, {'paid_in': '2020-01'}, {'recover_from': '2099-13'}, {'employee_no': 'NOBODY'},
               {'reference': ''}, {'amount': '5000'}]  # the last one takes more than half of a salary
        for change in bad:
            self.assertEqual(self.add(**change).status_code, 400, change)
        EmployeeMaster.objects.filter(pk=self.sample.pk).update(exit_date=MID)
        self.assertIn('leaves', self.add().data['detail'])
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_approved_month_and_unpaid_leave_are_refused(self):
        run = PayrollRun.objects.create(year=2100, month=1, cycle_code='2100-01', status='released')
        self.assertIn('2100-01', self.add().data['detail'])
        run.delete()
        self.leave('ADV', 'unpaid', date(2099, 11, 2), date(2099, 11, 3))
        self.assertIn('unpaid leave', self.add().data['detail'])
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_leaver_with_money_left_is_flagged(self):
        self.add()
        EmployeeMaster.objects.filter(pk=self.sample.pk).update(exit_date=MID)
        self.assertIn('Leaves before', self.hr.get(self.URL).data['advances'][0]['notes'][0])

    def test_only_payroll_roles(self):
        staff, finance = self.login('staff'), self.login('finance', 'finance')
        self.assertEqual((staff.get(self.URL).status_code, self.add(staff).status_code, self.add(finance).status_code),
                         (403, 403, 403))
        with mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': 'sick-leave'}):
            self.assertEqual((self.hr.get(self.URL).status_code, self.add().status_code), (404, 404))


class CompanyCostTests(PayOptionTestCase):
    def costs(self, **params):
        response = self.proposal('company-costs', **params)
        self.assertEqual(response.status_code, 200)
        return {line['employee_no']: line for line in response.data['lines']}, response.data['totals']

    def test_monthly_amounts(self):
        # Joined 1 Dec 2098: one year and 31 days of service at the end of December 2099.
        self.person('EXP', joined=date(2098, 12, 1), payroll_basic='3000', payroll_housing='1400')
        record = EmployeeLeaveRecord.objects.create(employee_code='EXP', employee_name='EXP', year=2099,
                                                    joining_date=date(2098, 12, 1), annual_entitlement=24)
        EmployeeLeaveMonthly.objects.create(record=record, month=12, taken=1)
        self.person('UAE', payroll_basic='10000', payroll_nationality_group='Emirati')
        lines, totals = self.costs(rate='10')
        one = lines['EXP']
        self.assertEqual((one['salary'], one['end_of_service_total'], one['end_of_service']),
                         (D('4400'), D('2278.36'), D('178.36')))     # 2100 x 31/365
        self.assertEqual((one['leave'], one['leave_total'], one['company_insurance']), (D('200'), D('4600'), D('0')))
        self.assertEqual(one['total'], D('4778.36'))
        self.assertEqual((lines['UAE']['end_of_service_total'], lines['UAE']['company_insurance']), (D('0'), D('1000')))
        self.assertEqual(totals['total'], one['total'] + lines['UAE']['total'])

    def test_first_year_is_set_aside_and_movements_match_balances(self):
        self.person('NEW', joined=date(2099, 11, 16), payroll_basic='3650')
        november, december = (self.costs(month=m)[0]['NEW'] for m in (11, 12))
        self.assertEqual(november['end_of_service'], november['end_of_service_total'])
        self.assertGreater(november['end_of_service'], 0)
        self.assertAlmostEqual(december['end_of_service_total'], november['end_of_service_total'] + december['end_of_service'],
                               delta=D('0.01'))

    def test_people_not_employed_are_left_out_and_nothing_is_saved(self):
        self.person('GONE', left=date(2099, 11, 30))
        self.person('LATER', joined=date(2100, 1, 4))
        self.assertEqual(self.costs()[0], {})
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_csv_file(self):
        person = self.person('EXP')
        EmployeeMaster.objects.filter(pk=person.pk).update(payroll_full_name='=1+1')
        response = self.proposal('company-costs', file='csv')
        text = response.content.decode('utf-8-sig')
        self.assertIn("EXP,'=1+1,2300.00", text)
        self.assertEqual(len(text.strip().splitlines()), 3)
        self.assertEqual((_cell('-5'), _cell('Sample')), ("'-5", 'Sample'))

    ITEMS = f'{API}pay-options/company-costs/items/'

    def add(self, client=None, **changes):
        return (client or self.hr).post(self.ITEMS, {
            'employee_no': 'EXP', 'type': 'visa', 'amount': '7310', 'start_date': '2099-01-01', 'end_date': '2100-12-31',
            **changes}, format='json')

    def test_costs_are_spread_over_the_days_they_cover(self):
        self.person('EXP')
        self.assertEqual(self.add(amount='7300').status_code, 201)             # 730 days: 10 a day
        self.add(type='medical', amount='1600', start_date='2099-12-16', end_date='2100-01-16')  # 32 days: 50 a day
        lines, totals = self.costs()
        one = lines['EXP']
        self.assertEqual((one['visa'], one['medical'], one['permit']), (D('310'), D('800'), D('0')))
        self.assertEqual(one['total'], one['salary'] + one['end_of_service'] + one['leave'] + D('1110'))
        self.assertEqual((totals['visa'], self.costs(month=11)[1]['medical']), (D('310'), D('0')))

    def test_costs_never_reach_payroll(self):
        self.person('EXP')
        self.add()
        self.build()
        self.assertEqual(Payslip.objects.get().net_payable, D('2300'))
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_the_same_cost_is_not_added_twice(self):
        self.person('EXP')
        self.person('TWO')
        self.add()
        self.assertEqual(self.add(start_date='2100-12-31', end_date='2101-12-30').status_code, 400)
        everyone = self.add(everyone=True, employee_no='')
        self.assertEqual((everyone.data['created'], everyone.data['skipped']), (1, 1))
        self.assertEqual(self.add(start_date='2101-01-01', end_date='2101-12-31').status_code, 201)  # the renewal
        self.assertEqual(PayrollCompanyCost.objects.count(), 3)

    def test_bad_costs_are_refused(self):
        self.person('EXP')
        for change in ({'type': 'car'}, {'type': ['visa']}, {'amount': '0'}, {'amount': '1.001'}, {'start_date': 'x'}, {'end_date': ''},
                       {'end_date': '2098-01-01'}, {'end_date': '2199-01-01'}, {'employee_no': 'NOBODY'}, {'everyone': 'yes', 'employee_no': ''}):
            self.assertEqual(self.add(**change).status_code, 400, change)
        self.assertFalse(PayrollCompanyCost.objects.exists())

    def test_costs_can_be_listed_and_removed_by_payroll_only(self):
        self.person('EXP')
        self.add()
        cost = self.hr.get(self.ITEMS).data['costs'][0]
        self.assertEqual((cost['type'], cost['amount'], cost['end_date']), ('Visa', '7310.00', '2100-12-31'))
        staff, finance, item = self.login('staff'), self.login('finance', 'finance'), f"{self.ITEMS}{cost['id']}/"
        self.assertEqual((staff.get(self.ITEMS).status_code, self.add(staff).status_code, self.add(finance).status_code,
                          staff.delete(item).status_code, finance.delete(item).status_code), (403,) * 5)
        self.assertEqual((self.hr.delete(item).status_code, self.hr.delete(item).status_code), (204, 404))

    def test_reports_are_closed_to_staff(self):
        staff = self.login('staff')
        for key in ('company-costs', 'emiratisation'):
            self.assertEqual(self.proposal(key, staff).status_code, 403)


class EmiratisationTests(PayOptionTestCase):
    def test_counts_people_at_month_end(self):
        self.person('A', payroll_nationality_group='Emirati', business_unit='PMC')
        self.person('B', business_unit='PMC')
        self.person('C', payroll_nationality_group='')
        self.person('D', payroll_nationality_group='Emirati', left=MID)
        data = self.proposal('emiratisation').data
        self.assertEqual(data['company'], {
            'total': 3, 'nationals': 1, 'unknown': 1, 'percent': '33.33',
            'skilled': 0, 'skilled_nationals': 0, 'skilled_percent': '0.00', 'skilled_unverified': 0, 'no_level': 3})
        self.assertEqual([(u['name'], u['percent']) for u in data['units']], [('Not set', '0.00'), ('PMC', '50.00')])
        self.assertEqual([(t['month'], t['nationals']) for t in data['trend']][-2:], [('2099-11', 2), ('2099-12', 1)])


    def save(self, levels, client=None):
        return (client or self.hr).post(f'{API}pay-options/emiratisation/', {'levels': levels}, format='json')

    def test_skilled_share(self):
        for code, pay, group in (('A', '4000', 'Emirati'), ('B', '9000', 'Expats'), ('C', '3999.99', 'Emirati'),
                                 ('D', '9000', 'Expats'), ('E', '9000', 'Expats')):
            self.person(code, payroll_basic=pay, payroll_nationality_group=group)
        self.assertEqual(self.save({'A': 5, 'B': 1, 'C': 2, 'D': 6}).data['saved'], 4)
        data = self.proposal('emiratisation').data
        company = data['company']  # C is paid too little, D is level 6, E has no level
        self.assertEqual((company['skilled'], company['skilled_nationals'], company['skilled_percent'], company['no_level']),
                         (2, 1, '50.00', 1))
        self.assertEqual({p['employee_no']: p['skill_level'] for p in data['people']}, {'A': 5, 'B': 1, 'C': 2, 'D': 6, 'E': None})
        self.save({'A': None})
        self.assertIsNone(EmployeeMaster.objects.get(employee_number='A').skill_level)

    def test_bad_levels_change_nothing(self):
        self.person('A')
        for levels in ({}, [1], None, {'A': 0}, {'A': 10}, {'A': '3'}, {'A': True}, {'A': 1.0}, {'A': 3, 'NOBODY': 3}):
            self.assertEqual(self.save(levels).status_code, 400, levels)
        self.assertIsNone(EmployeeMaster.objects.get().skill_level)

    def test_only_payroll_roles_save_levels(self):
        self.person('A')
        for client in (self.login('staff'), self.login('finance', 'finance')):
            self.assertEqual(self.save({'A': 3}, client).status_code, 403)


class PayslipPdfAndNoticeTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username='me', email='me@example.test')
        self.sample = self.person('PDF', payroll_basic='3000', payroll_housing='1000', user=self.user)
        PayrollAdjustment.objects.create(employee_id=self.sample.pk, target_year=2099, target_month=12, kind='earning',
                                         component_code='bonus', label='Bonus', description='[Tag 1] <b>Year & end', amount=500)
        self.run_ = self.build()
        self.slip = Payslip.objects.get()
        self.slip.snapshot_designation = 'Engineer <R&D>'  # must not break the PDF

    def test_each_side_adds_up_to_the_stored_totals(self):
        self.slip.unpaid_leave_days = 2
        from .services.calculator import recompute_payslip_totals
        recompute_payslip_totals(self.slip)
        earnings, deductions = _rows(self.slip)
        self.assertEqual(sum(a for _, a in earnings), self.slip.gross_earnings)
        self.assertEqual(sum(a for _, a in deductions), self.slip.total_deductions)
        self.assertEqual((earnings[-1][0], deductions[0][0]), ('Bonus: <b>Year & end', 'Unpaid leave (2 days)'))
        self.assertTrue(export_payslip_pdf(self.slip).startswith(b'%PDF'))

    def allow(self, action):
        grant_payroll(get_user_model().objects.get(username='hr'), 'hr_manager', actions=(action,))

    def test_downloads(self):
        url = f'{API}payslips/{self.slip.pk}/download-xlsx/?file=pdf'
        self.assertEqual(self.hr.get(url).status_code, 403)  # the same export right as the Excel file
        self.allow('export')
        hr = self.hr.get(url)
        self.assertEqual((hr.status_code, hr['Content-Type']), (200, 'application/pdf'))
        self.assertIn('spreadsheet', self.hr.get(f'{API}payslips/{self.slip.pk}/download-xlsx/')['Content-Type'])
        from rest_framework.test import APIClient
        active_profile(self.user)
        me, mine = APIClient(), f'{API}payslips/{self.slip.pk}/mine-download/?file=pdf'
        me.force_authenticate(self.user)
        self.assertEqual(me.get(mine).status_code, 404)  # not released yet
        PayrollRun.objects.update(status='released')
        self.assertTrue(me.get(mine).content.startswith(b'%PDF'))
        self.assertEqual(self.login('other').get(mine).status_code, 404)

    def test_notice_is_off_by_default_and_sent_once(self):
        before = Notification.objects.count()
        self.assertEqual(send_release_notice(self.run_), 0)
        with mock.patch.dict('os.environ', {'PAYROLL_RELEASE_NOTICE': 'true'}):
            self.assertEqual((send_release_notice(self.run_), send_release_notice(self.run_)), (1, 0))
            with mock.patch('apps.payroll_engine.services.release_notice._send', side_effect=RuntimeError):
                self.assertEqual(send_release_notice(self.run_), 0)  # a failure never blocks the release
        self.assertEqual(Notification.objects.count(), before + 1)
        notice = Notification.objects.get(recipient=self.user, title='Your payslip is ready')
        self.assertNotIn('3', notice.message)  # month and year only, no amount
        self.assertFalse(notice.send_email)

    def test_release_button_sends_the_notice_only_after_a_real_release(self):
        with mock.patch('apps.payroll_engine.services.release_notice.send_release_notice') as send:
            self.hr.post(f'{API}runs/{self.run_.pk}/release/')  # still a draft, so it is refused
            self.assertFalse(send.called)
            self.allow('approve')
            with mock.patch('apps.payroll_engine.views.workflow.release'):
                self.assertEqual(self.hr.post(f'{API}runs/{self.run_.pk}/release/').status_code, 200)
            send.assert_called_once()
