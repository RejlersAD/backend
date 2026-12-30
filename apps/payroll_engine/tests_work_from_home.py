"""Work From Home: basic salary only, without changing the saved salary. Every person is made up."""
import uuid
from datetime import date
from decimal import Decimal as D
from unittest import mock

from . import tests_compensation
from .models import PayrollAdjustment, PayrollRun, WorkFromHomePeriod
from .services import excel_import, pay_options, payroll_reports

API = tests_compensation.API
URL = f'{API}pay-options/work-from-home/'
# Today is 10 December 2099. October has 22 working days, November 21, December 23.


class WorkFromHomeTests(tests_compensation.CompensationTests):
    # Only the helpers of the base class are wanted, not its tests.
    locals().update({name: None for name in dir(tests_compensation.CompensationTests) if name.startswith('test_')})

    def setUp(self):
        switch = mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': 'all'})
        switch.start()
        self.addCleanup(switch.stop)
        super().setUp()

    def add(self, client=None, person=None, **data):
        return (client or self.hr).post(URL, {
            'reference': str(uuid.uuid4()), 'employee_id': str((person or self.person).pk),
            'start_date': '2099-12-01', **data}, format='json')

    def home(self, **data):
        response = self.add(**data)
        self.assertEqual(response.status_code, 201, response.content)
        return WorkFromHomePeriod.objects.latest('pk')

    def change(self, pk, client=None, **data):
        return (client or self.hr).post(f'{URL}{pk}/', data, format='json')

    def no(self, text, response):
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(text, str(response.data))

    def fixed(self, slip):
        return [slip.basic, slip.housing, slip.transport, slip.home_leave]

    # ── Payslips ──

    def test_pays_basic_only_and_keeps_the_saved_salary(self):
        other = self.employee('E2', payroll_basic='5000', payroll_housing='2000')
        self.home()
        run, slip = self.run_payroll(2099, 12)
        self.assertEqual(self.fixed(slip), [D('10000'), 0, 0, 0])
        self.assertEqual((slip.gross_earnings, slip.net_payable), (D('10000'), D('10000')))
        self.assertEqual(run.payslips.get(employee=other).gross_earnings, D('7000'))
        self.person.refresh_from_db()
        self.assertEqual((self.person.payroll_housing, self.person.payroll_transport), (D('4000'), D('1000')))
        self.assertEqual(self.run_payroll(2099, 11)[1].gross_earnings, D('15000'))
        self.assertEqual(self.run_payroll(2100, 1)[1].gross_earnings, D('10000'))

    def test_part_months_split_allowances_by_working_day(self):
        self.home(start_date='2099-12-16', end_date='2100-01-15')  # 12 of 23, then 11 of 21 days at home
        self.assertEqual(self.run_payroll(2099, 12)[1].housing, (D('4000') * 11 / 23).quantize(D('0.01')))
        self.assertEqual(self.run_payroll(2100, 1)[1].housing, (D('4000') * 10 / 21).quantize(D('0.01')))
        self.assertEqual(self.run_payroll(2100, 2)[1].gross_earnings, D('15000'))

    def test_overtime_bonus_and_deductions_stay_and_unpaid_leave_uses_basic(self):
        self.home()
        for kind, amount in (('earning', '900'), ('deduction', '200')):
            PayrollAdjustment.objects.create(employee=self.person, target_year=2099, target_month=12, kind=kind,
                                             component_code='x', label='Item', amount=amount)
        run, slip = self.run_payroll(2099, 12)
        self.assertEqual((slip.gross_earnings, slip.net_payable), (D('10900'), D('10700')))
        slip.line_items.all().delete()
        slip.unpaid_leave_days = D('2.6')
        from .services.calculator import recompute_payslip_totals
        recompute_payslip_totals(slip)
        self.assertEqual(slip.total_deductions, D('1000'))  # 10% of basic, not of the full salary

    def test_joining_from_home_in_the_middle_of_a_month(self):
        self.person.join_date = date(2099, 12, 16)
        self.person.save()
        self.home(start_date='2099-12-16')
        self.assertEqual(self.run_payroll(2099, 12)[1].housing, 0)
        line = pay_options.build_proposal('part-month', 2099, 12)['lines'][0]
        self.assertEqual(D(line['amount']), (D('10000') * 11 / 23).quantize(D('0.01')))

    def test_draft_made_before_is_flagged_until_rebuilt(self):
        run, _ = self.run_payroll(2099, 12)
        self.home()
        self.assertEqual(self.hr.get(URL).data['drafts_to_rebuild'], [{'run_id': run.pk, 'month': 'Dec 2099'}])
        self.assertEqual(self.run_payroll(2099, 12, overwrite=True)[1].gross_earnings, D('10000'))
        self.assertEqual(self.hr.get(URL).data['drafts_to_rebuild'], [])
        self.change(WorkFromHomePeriod.objects.get().pk, action='remove')
        self.assertEqual(len(self.hr.get(URL).data['drafts_to_rebuild']), 1)
        self.assertEqual(self.run_payroll(2099, 12, overwrite=True)[1].gross_earnings, D('15000'))

    def test_run_table_says_work_from_home_instead_of_emirates(self):
        self.home()
        run, _ = self.run_payroll(2099, 12)
        rows = self.hr.get(f'{API}payslips/', {'run': run.pk}).data
        self.assertEqual((rows['results'] if 'results' in rows else rows)[0]['employee_category'], 'Work From Home')

    # ── Together with increments, reports and imports ──

    def test_backdated_increment_pays_only_the_basic_part_for_months_at_home(self):
        self.home(start_date='2099-11-01')
        self.run_payroll(2099, 11)
        data = self.ok(effective_date='2099-10-01')
        self.assertEqual([l['amount'] for l in data['calculation']], ['1500.00', '1000.00'])
        self.assertFalse(any('payslip shows' in n for l in data['calculation'] for n in l['notes']))
        slip = self.run_payroll(2099, 12)[1]
        self.assertEqual((slip.basic, slip.housing, slip.gross_earnings), (D('11000'), 0, D('13500')))

    def test_company_cost_and_salary_advance_use_basic(self):
        self.home()
        self.assertEqual(payroll_reports.company_costs(2099, 12)['lines'][0]['salary'], D('10000'))
        self.assertEqual(payroll_reports.company_costs(2099, 11)['lines'][0]['salary'], D('15000'))
        advance = {'reference': 'a1b2c3d4e5f6', 'employee_no': 'E1', 'months': 1, 'recover_from': '2099-12', 'paid_in': ''}
        post = lambda amount: self.hr.post(f'{API}pay-options/salary-advance/', {**advance, 'amount': amount}, format='json')
        self.assertEqual(post('6000').status_code, 400)
        response = post('5000')
        self.assertEqual(response.status_code, 201, response.content)

    def test_importing_a_downloaded_file_does_not_wipe_the_allowances(self):
        self.person.refresh_from_db()
        row = {'employee_no': 'E1', 'full_name': 'Sample E1', 'basic': 10500, 'joining_date': date(2090, 1, 1)}
        self.home()
        with mock.patch('apps.hr_core.identity.EmployeeIdentityService.resolve', return_value=self.person):
            excel_import._upsert_employee(row, excel_import.ImportSummary())
            self.person.refresh_from_db()
            self.assertEqual((self.person.payroll_basic, self.person.payroll_housing), (D('10500'), D('4000')))
            excel_import._upsert_employee({**row, 'housing': 4500}, excel_import.ImportSummary())  # a real change
            self.person.refresh_from_db()
            self.assertEqual((self.person.payroll_housing, self.person.payroll_transport), (D('4500'), 0))

    def test_valueframe_check_does_not_treat_them_as_absent(self):
        from apps.timesheet import valueframe
        self.home()
        with mock.patch.object(valueframe, '_matrix_office_days', return_value={}):
            found, _, _ = valueframe._presence(['E1'], date(2099, 11, 1), date(2099, 12, 31))
        self.assertEqual(len(found['E1']['wfh']), 23)

    # ── Rules ──

    def test_approved_months_cannot_change(self):
        PayrollRun.objects.create(year=2099, month=11, cycle_code='2099-11', status='released')
        self.no('Start on 1 Dec 2099', self.add(start_date='2099-11-15'))
        period = self.home()
        PayrollRun.objects.create(year=2099, month=12, cycle_code='2099-12', status='hr_approved')
        self.no('Set a last day instead', self.change(period.pk, action='remove'))
        self.no('31 Dec 2099 or later', self.change(period.pk, action='end', end_date='2099-12-15'))
        self.assertEqual(self.change(period.pk, action='end', end_date='2099-12-31').status_code, 200)

    def test_refused_entries(self):
        self.home(end_date='2099-12-20')
        self.no('already on Work From Home', self.add(start_date='2099-12-20'))
        self.no('end date is before', self.add(start_date='2100-01-05', end_date='2100-01-04'))
        self.no('before the joining date', self.add(start_date='2089-01-01', end_date='2089-01-02'))
        self.no('months ahead', self.add(start_date='2101-06-01'))
        self.no('valid start date', self.add(start_date='soon'))
        self.no('Select an employee', self.add(employee_id=''))
        self.no('No basic salary', self.add(person=self.employee('E3')))
        self.no('not on RAD payroll', self.add(person=self.employee('E4', payroll_basic='1', business_unit='EDC')))
        self.no('Choose to end or remove', self.change(WorkFromHomePeriod.objects.get().pk, action='x'))
        self.assertEqual(self.change(999, action='remove').status_code, 404)
        self.assertEqual(self.add(start_date='2099-12-21').status_code, 201)

    def test_a_repeated_save_is_recorded_once(self):
        reference = str(uuid.uuid4())
        self.assertEqual([self.add(reference=reference).status_code for _ in range(2)], [201, 200])
        self.assertEqual(WorkFromHomePeriod.objects.count(), 1)

    def test_who_may_do_what(self):
        period = self.home()
        finance, staff = self.login('fin', 'finance'), self.login('staff')
        self.assertEqual((finance.get(URL).status_code, finance.get(URL).data['can_edit']), (200, False))
        self.assertEqual(self.add(client=finance).status_code, 403)
        self.assertEqual(self.change(period.pk, client=finance, action='remove').status_code, 403)
        self.assertEqual(staff.get(URL).status_code, 403)
        self.person.user = self.hr.user
        self.person.save()
        self.no('own pay', self.add(start_date='2100-01-01'))
        self.no('own pay', self.change(period.pk, action='remove'))

    def test_switching_the_screen_off_does_not_change_pay(self):
        self.home()
        with mock.patch.dict('os.environ', {'PAYROLL_UAE_OPTIONS': 'sick-leave'}):
            self.assertEqual(self.hr.get(URL).status_code, 404)
            self.assertEqual(self.run_payroll(2099, 12)[1].gross_earnings, D('10000'))
