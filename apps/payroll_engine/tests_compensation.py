"""Increments, promotions and bonuses on the Compensation tab. Every person is made up."""
import uuid
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster

from .models import CompensationRecord, PayrollAdjustment, PayrollRun, Payslip
from .services import compensation
from .services.run_generator import generate_monthly_run
from .test_support import active_profile, grant_payroll

API = '/api/v1/payroll-engine/'
TODAY = date(2099, 12, 10)  # a Thursday; December 2099 has 23 working days


class CompensationTests(TestCase):
    def setUp(self):
        self.set_today(TODAY)
        self.hr = self.login('hr', 'hr_manager')
        self.person = self.employee('E1', payroll_basic='10000', payroll_housing='4000', payroll_transport='1000',
                                    designation='Engineer', payroll_grade='Engineer')

    def set_today(self, day):
        if hasattr(self, 'clock'):
            self.clock.stop()
        self.clock = mock.patch('django.utils.timezone.localdate', return_value=day)
        self.clock.start()
        self.addCleanup(mock.patch.stopall)

    def login(self, name, role=None):
        user = get_user_model().objects.create_user(username=name, email=f'{name}@example.test')
        grant_payroll(user, role, actions=('read', 'create', 'update', 'delete')) if role else active_profile(user)
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        client.user = user
        return client

    def employee(self, code, **extra):
        return EmployeeMaster.objects.create(
            employee_number=code, employee_code=code, emp_code=code, first_name='Sample', last_name=code,
            email=f'{code}@example.test', join_date=date(2090, 1, 1), payroll_full_name=f'Sample {code}',
            payroll_enabled=True, employment_status='active', **extra)

    def post(self, client=None, person=None, **data):
        body = {'reference': str(uuid.uuid4()), 'reason': 'Yearly review', 'kind': 'increment',
                'salary': {'basic': '11000', 'housing': '4400', 'transport': '1100'}, **data}
        return (client or self.hr).post(f'{API}compensation/{(person or self.person).pk}/', body, format='json')

    def ok(self, **data):
        response = self.post(**data)
        self.assertEqual(response.status_code, 201, response.content)
        return response.data

    def refused(self, text, **data):
        response = self.post(**data)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(text, str(response.data))

    def cancel(self, pk, reason='Mistake'):
        return self.hr.post(f'{API}compensation/records/{pk}/cancel/', {'reason': reason}, format='json')

    def history(self, client=None):
        return (client or self.hr).get(f'{API}compensation/{self.person.pk}/')

    def run_payroll(self, year, month, overwrite=False):
        run = generate_monthly_run(year, month, overwrite=overwrite,
                                   attendance_snapshot={'year': year, 'month': month, 'employees': []})
        return run, Payslip.objects.get(run=run, employee=self.person)

    def basic(self):
        self.person.refresh_from_db()
        return self.person.payroll_basic

    # ── Increments ──

    def test_increment_from_the_first_of_this_month(self):
        data = self.ok(effective_date='2099-12-01')
        self.assertEqual((data['status'], data['payroll_from'], data['amount']), ('applied', '2099-12', '0.00'))
        self.assertEqual((data['previous_total'], data['new_total']), ('15000.00', '16500.00'))
        self.assertEqual(self.basic(), D('11000'))
        self.assertFalse(PayrollAdjustment.objects.exists())
        self.assertEqual(self.run_payroll(2099, 12)[1].gross_earnings, D('16500'))

    def test_backdated_increment_pays_the_difference_once(self):
        _, october = self.run_payroll(2099, 10)
        self.run_payroll(2099, 11)
        data = self.ok(effective_date='2099-10-01')
        self.assertEqual([(l['month'], l['amount']) for l in data['calculation']],
                         [('2099-10', '1500.00'), ('2099-11', '1500.00')])
        self.assertEqual(data['payment'], {'state': 'pending', 'amount': '3000.00', 'month': '2099-12'})
        _, december = self.run_payroll(2099, 12)
        self.assertEqual((december.basic, december.gross_earnings), (D('11000'), D('19500')))
        # Rebuilding the older draft must not pay the new salary a second time.
        _, october = self.run_payroll(2099, 10, overwrite=True)
        self.assertEqual(october.gross_earnings, D('15000'))
        self.assertEqual(self.history().data['records'][0]['payment']['state'], 'on_payslip')

    def test_backdated_to_the_middle_of_a_month_and_unpaid_leave(self):
        run, november = self.run_payroll(2099, 11)
        Payslip.objects.filter(pk=november.pk).update(unpaid_leave_days=D('2.6'))  # 2.6 / 26 = 10%
        data = self.ok(effective_date='2099-10-16')  # 11 of 22 working days
        self.assertEqual([l['amount'] for l in data['calculation']], ['750.00', '1350.00'])
        self.assertIn('No payslip', data['calculation'][0]['notes'][0])

    def test_increment_in_the_middle_of_this_month(self):
        data = self.ok(effective_date='2099-12-09')  # 17 of 23 working days
        self.assertEqual((data['payroll_from'], data['amount']), ('2100-01', '1108.70'))
        self.assertEqual(self.basic(), D('11000'))
        _, december = self.run_payroll(2099, 12)
        self.assertEqual((december.basic, december.gross_earnings), (D('10000'), D('16108.70')))
        self.assertEqual(self.run_payroll(2100, 1)[1].gross_earnings, D('16500'))

    def test_future_increment_waits_for_its_date(self):
        data = self.ok(effective_date='2100-02-01')
        self.assertEqual((data['status'], self.basic()), ('scheduled', D('10000')))
        self.assertEqual(self.run_payroll(2100, 1)[1].basic, D('10000'))
        self.assertEqual(self.run_payroll(2100, 2)[1].basic, D('11000'))  # generated ahead of time
        self.refused('already scheduled', effective_date='2100-03-01')
        self.set_today(date(2100, 2, 1))
        self.assertEqual(compensation.start_due(), 1)
        self.assertEqual((compensation.start_due(), self.basic()), (0, D('11000')))

    def test_approved_month_moves_the_payment_to_the_next_open_month(self):
        run, _ = self.run_payroll(2099, 12)
        PayrollRun.objects.filter(pk=run.pk).update(status='hr_approved')
        data = self.ok(effective_date='2099-12-01')
        self.assertEqual((data['payroll_from'], data['payment']['month'], data['amount']), ('2100-01', '2100-01', '1500.00'))
        self.refused('already approved', effective_date='2099-12-05', payroll_month='2099-12', salary={'basic': '12000'})
        # The change above is paid from January, so the next one cannot start in an earlier payroll.
        self.ok(effective_date='2099-12-05', salary={'basic': '12000'})

    def test_already_settled_difference_is_recorded_but_not_paid(self):
        data = self.ok(effective_date='2099-11-01', paid_outside=True)
        self.assertEqual((data['amount'], data['payment']['state']), ('1500.00', 'outside'))
        self.assertFalse(PayrollAdjustment.objects.exists())

    def test_two_changes_in_a_row_add_up(self):
        self.ok(effective_date='2099-10-01')
        self.refused('later date', effective_date='2099-10-01', salary={'basic': '12000'})
        self.ok(effective_date='2099-11-01', salary={'basic': '12000'})
        _, december = self.run_payroll(2099, 12)
        # 2 months × 1,500 and 1 month × 1,000, plus the new salary of 17,500
        self.assertEqual(december.gross_earnings, D('21500'))
        self.assertEqual(self.run_payroll(2099, 10)[1].gross_earnings, D('15000'))

    def test_a_later_change_cannot_overtake_the_payroll_of_the_last_one(self):
        self.ok(effective_date='2099-11-01', payroll_month='2100-02')
        self.refused('is paid from Feb 2100', effective_date='2099-12-01', salary={'basic': '12000'})

    def test_wrong_input_is_refused(self):
        self.refused('higher than', effective_date='2099-12-01', salary={'basic': '9000'})
        self.refused('30% limit', effective_date='2099-12-01', salary={'basic': '13001'})
        self.refused('valid effective date', effective_date='soon')
        self.refused('joining date', effective_date='2089-12-01')
        self.refused('months ago', effective_date='2097-11-30')
        self.refused('Enter the reason', effective_date='2099-12-01', reason=' ')
        self.refused('valid salary', effective_date='2099-12-01', salary={'basic': 'NaN'})
        self.refused('Reload', effective_date='2099-12-01', reference='x')
        self.assertFalse(CompensationRecord.objects.exists())

    def test_preview_saves_nothing_and_a_repeat_saves_once(self):
        response = self.post(effective_date='2099-11-01', preview=True)
        self.assertEqual((response.status_code, response.data['amount'], response.data['pay_month']), (200, '1500.00', '2099-12'))
        self.assertFalse(CompensationRecord.objects.exists() or PayrollAdjustment.objects.exists())
        same = str(uuid.uuid4())
        self.assertEqual(self.post(effective_date='2099-11-01', reference=same).status_code, 201)
        self.assertEqual(self.post(effective_date='2099-11-01', reference=same).status_code, 200)
        self.assertEqual((CompensationRecord.objects.count(), PayrollAdjustment.objects.count()), (1, 1))

    # ── Promotion ──

    def test_promotion_changes_position_grade_and_salary(self):
        self.refused('new position or grade', kind='promotion', effective_date='2099-12-01', designation='Engineer')
        data = self.ok(kind='promotion', effective_date='2099-12-01', designation='Senior Engineer', grade='Senior Engineer')
        self.person.refresh_from_db()
        self.assertEqual((self.person.designation, self.person.job_title_uae, self.person.payroll_grade, self.person.payroll_basic),
                         ('Senior Engineer', 'Senior Engineer', 'Senior Engineer', D('11000')))
        self.assertEqual(data['previous']['designation'], 'Engineer')
        self.assertEqual(self.run_payroll(2099, 11)[1].snapshot_designation, 'Engineer')
        self.assertEqual(self.cancel(data['id']).status_code, 200)
        self.person.refresh_from_db()
        self.assertEqual((self.person.designation, self.person.payroll_grade, self.person.payroll_basic),
                         ('Engineer', 'Engineer', D('10000')))

    # ── Bonus ──

    def test_bonus_goes_to_payroll(self):
        data = self.ok(kind='bonus', bonus_type='performance', basis='basic', times='1.5', payroll_month='2099-12')
        self.assertEqual((data['amount'], data['payment']['state']), ('15000.00', 'pending'))
        _, slip = self.run_payroll(2099, 12)
        line = slip.line_items.get()
        self.assertEqual((line.component_code, line.label, slip.gross_earnings), ('bonus', 'Performance bonus', D('30000')))
        self.assertEqual(self.basic(), D('10000'))
        self.refused('Select the type', kind='bonus', bonus_type='x', amount='10', payroll_month='2099-12')
        self.refused('month has passed', kind='bonus', bonus_type='spot', amount='10', payroll_month='2099-11')

    def test_bonus_paid_earlier_is_history_only(self):
        self.refused('future date', kind='bonus', bonus_type='annual', amount='500', paid_outside=True, paid_on='2099-12-11')
        self.ok(kind='bonus', bonus_type='annual', amount='500', paid_outside=True, paid_on='2098-12-31')
        self.assertFalse(PayrollAdjustment.objects.exists())

    # ── Cancelling and history ──

    def test_cancel_takes_the_payment_off_a_draft(self):
        self.run_payroll(2099, 11)
        record = self.ok(effective_date='2099-11-01')
        run, _ = self.run_payroll(2099, 12)
        self.assertEqual(self.cancel(record['id'], ' ').status_code, 400)
        response = self.cancel(record['id'])
        self.assertEqual((response.status_code, response.data['status'], self.basic()), (200, 'cancelled', D('10000')))
        self.assertFalse(Payslip.objects.get(run=run, employee=self.person).line_items.exists())
        self.assertEqual(PayrollAdjustment.objects.get().status, 'cancelled')
        _, slip = self.run_payroll(2099, 12, overwrite=True)
        self.assertEqual(slip.gross_earnings, D('15000'))
        self.assertEqual(len(self.history().data['records']), 1)  # the entry stays in the history

    def test_cancel_is_refused_after_approval_or_a_later_edit(self):
        record = self.ok(effective_date='2099-12-01')
        run, _ = self.run_payroll(2099, 12)
        PayrollRun.objects.filter(pk=run.pk).update(status='released')
        self.assertIn('already approved', str(self.cancel(record['id']).data))
        PayrollRun.objects.filter(pk=run.pk).update(status='draft')
        EmployeeMaster.objects.filter(pk=self.person.pk).update(payroll_basic='11500')
        self.assertIn('changed again', str(self.cancel(record['id']).data))

    def test_direct_edit_is_kept_in_the_history(self):
        admin = self.login('boss', 'super_admin')
        url = f'{API}employees/{self.person.pk}/'
        self.assertEqual(admin.patch(url, {'basic': '10000.00', 'notes': 'x'}, format='json').status_code, 200)
        self.assertFalse(CompensationRecord.objects.exists())
        self.assertEqual(admin.patch(url, {'basic': '10500'}, format='json').status_code, 200)
        record = CompensationRecord.objects.get()
        self.assertEqual((record.kind, record.previous['basic'], record.new['basic']), ('correction', '10000.00', '10500.00'))
        self.ok(effective_date='2100-01-01')
        self.assertEqual(admin.patch(url, {'basic': '10600'}, format='json').status_code, 400)

    def test_scheduled_difference_follows_a_salary_changed_by_import(self):
        record = self.ok(effective_date='2099-12-17')  # 11 of 23 working days
        self.assertEqual(record['amount'], '717.39')
        EmployeeMaster.objects.filter(pk=self.person.pk).update(payroll_basic='10500')
        self.set_today(date(2099, 12, 17))
        compensation.start_due()
        self.assertEqual(PayrollAdjustment.objects.get().amount, D('478.26'))  # 1,000 × 11 / 23

    # ── Access ──

    def test_access(self):
        finance, staff = self.login('money', 'finance_manager'), self.login('staff', 'engineer')
        self.assertEqual((self.history().data['can_edit'], self.history(finance).data['can_edit']), (True, False))
        self.assertEqual(self.history(staff).status_code, 403)
        for client in (finance, staff):
            self.assertEqual(self.post(client=client, effective_date='2099-12-01').status_code, 403)
        EmployeeMaster.objects.filter(pk=self.person.pk).update(user=self.hr.user)
        self.refused('your own pay', effective_date='2099-12-01')
        other = self.employee('RIN1', payroll_basic='1000')
        EmployeeMaster.objects.filter(pk=other.pk).update(payroll_enabled=False)
        self.refused('not on RAD payroll', person=other, effective_date='2099-12-01', salary={'basic': '1100'})
