"""Leave balance rules, checked against an independent calculation.

The helpers at the top deliberately do not call the application's own day,
accrual or balance code.
"""
import random
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster
from apps.payroll.models import (
    EmployeeLeaveMonthly, EmployeeLeaveRecord, LeaveEncashmentRun, LeaveRequest, LeaveType, MonthlyLeaveAccrualLog,
)
from apps.payroll.services.leave_accrual import compute_accrual_for_record
from apps.payroll.services.leave_encashment import (
    EncashmentAlreadyRunError, EncashmentPeriodError, run_leave_encashment,
)
from apps.payroll.services.leave_workforce_sync import ensure_canonical_leave_records
from apps.payroll.tasks import run_monthly_leave_accrual
from apps.rbac.models import Module, Organization, Permission, UserProfile

TODAY = 'apps.payroll.services.leave_accrual.accrual_today'
CENT = Decimal('0.01')


def weekdays(start, end, year=None, month=None):
    """Mon-Fri days from start to end, counted one ordinal at a time."""
    days = (date.fromordinal(number) for number in range(start.toordinal(), end.toordinal() + 1))
    return sum(1 for day in days if day.isoweekday() <= 5
               and (year is None or day.year == year) and (month is None or day.month == month))


def expected_earned(joined, year, through, entitlement=22):
    total = Decimal(0)
    for month in range(1, through + 1):
        length = monthrange(year, month)[1]
        if joined is None or joined < date(year, month, 1):
            total += Decimal(entitlement) / 12
        elif (joined.year, joined.month) == (year, month):
            total += Decimal(entitlement) / 365 * (length - joined.day + 1)
    return total


class LeaveLedgerBase(TestCase):
    def setUp(self):
        self.annual = LeaveType.objects.create(code='AL-T', name='Annual', category='annual')
        self.sick = LeaveType.objects.create(code='SL-T', name='Sick', category='sick')
        self.freeze(date(2026, 11, 16))

    def freeze(self, today):
        patcher = patch(TODAY, return_value=today)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ledger(self, code='E1', joined=date(2020, 1, 1), year=2026, **extra):
        record = EmployeeLeaveRecord.objects.create(
            employee_code=code, employee_name=f'Employee {code}', year=year, joining_date=joined, **extra)
        compute_accrual_for_record(record, year)
        return record

    def approve(self, start, end, code='E1', leave_type=None, half_day=False):
        return LeaveRequest.objects.create(
            employee_code=code, employee_name=f'Employee {code}', leave_type=leave_type or self.annual,
            start_date=start, end_date=end, half_day=half_day, status='APPROVED')

    def assert_balanced(self, record, taken):
        record.refresh_from_db()
        self.assertEqual(record.total_taken, taken)
        self.assertEqual(record.leave_balance, record.carryforward + record.total_earned
                         - record.total_taken - record.total_encashed)


class LeaveLedgerTests(LeaveLedgerBase):
    def test_accrual_matches_an_independent_calculation_for_many_joiners(self):
        rng = random.Random(22)
        cases = [None, date(2026, 1, 1), date(2026, 1, 31), date(2026, 2, 28), date(2026, 11, 30),
                 date(2026, 12, 31), date(2025, 12, 31)]
        cases += [date(2026, 1, 1) + timedelta(days=rng.randrange(365)) for _ in range(25)]
        for index, joined in enumerate(cases):
            with self.subTest(joined=joined):
                record = self.ledger(code=f'J{index}', joined=joined)
                self.assertAlmostEqual(record.total_earned, expected_earned(joined, 2026, 11), delta=CENT)

    def test_recompute_keeps_leave_approved_in_radai(self):
        record = self.ledger()
        self.approve(date(2026, 7, 23), date(2026, 7, 24))
        self.assert_balanced(record, 2)
        compute_accrual_for_record(record, 2026)
        self.assert_balanced(record, 2)
        july = record.monthly_breakdown.get(month=7)
        self.assertEqual(july.taken, 0)  # workbook figure stays untouched
        self.assertAlmostEqual(july.balance, expected_earned(None, 2026, 7) - 2, delta=CENT)

    def test_workbook_import_replaces_the_taken_total(self):
        record = self.ledger()
        self.approve(date(2026, 7, 23), date(2026, 7, 24))
        record.monthly_breakdown.filter(month=7).update(taken=2)
        compute_accrual_for_record(record, 2026, resync_totals=True)
        self.assert_balanced(record, 2)

    def test_ledger_created_after_approval_includes_that_leave(self):
        EmployeeMaster.objects.create(
            employee_number='E9', employee_code='E9', emp_code='E9', email='e9@example.test', first_name='New',
            last_name='Joiner', join_date=date(2026, 1, 1), employment_status='active', branch='RAD')
        self.approve(date(2026, 7, 23), date(2026, 7, 24), code='E9')
        ensure_canonical_leave_records(2026)
        self.assert_balanced(EmployeeLeaveRecord.objects.get(employee_code='E9'), 2)

    def test_random_operations_keep_every_balance_consistent(self):
        """Any order of approvals, cancellations, recomputes and encashment balances."""
        for seed in range(12):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                code = f'P{seed}'
                record = self.ledger(code=code, carryforward=Decimal(rng.choice(['0', '3.5', '-2'])))
                approved, next_day, month = [], date(2026, 1, 1), 1
                for _ in range(14):
                    action = rng.choice(['approve', 'approve', 'half', 'sick', 'cancel', 'recompute', 'encash'])
                    start = next_day + timedelta(days=rng.randrange(6))
                    if action == 'approve':
                        end = start + timedelta(days=rng.randrange(9))
                        approved.append((self.approve(start, end, code=code), weekdays(start, end)))
                        next_day = end + timedelta(days=1)
                    elif action == 'half':
                        approved.append((self.approve(start, start, code=code, half_day=True),
                                         Decimal('0.5') * weekdays(start, start)))
                        next_day = start + timedelta(days=1)
                    elif action == 'sick':
                        self.approve(start, start, code=code, leave_type=self.sick)
                        next_day = start + timedelta(days=1)
                    elif action == 'cancel' and approved:
                        request, _ = approved.pop(rng.randrange(len(approved)))
                        request.status = 'CANCELLED'
                        request.save()
                    elif action == 'recompute':
                        compute_accrual_for_record(record, 2026)
                    elif action == 'encash' and month <= 11:
                        run_leave_encashment(2026, month)
                        LeaveEncashmentRun.objects.all().delete()
                        month += 1
                    self.assert_balanced(record, sum((days for _, days in approved), Decimal(0)))

    def test_leave_across_new_year_is_split_between_the_two_ledgers(self):
        old, new = self.ledger(), self.ledger(year=2027)
        start, end = date(2026, 12, 28), date(2027, 1, 8)
        self.approve(start, end)
        self.assert_balanced(old, weekdays(start, end, year=2026))
        self.assert_balanced(new, weekdays(start, end, year=2027))


class LeaveAccrualTaskTests(LeaveLedgerBase):
    def run_at(self, moment):
        with patch('apps.payroll.tasks.timezone.now', return_value=moment):
            return run_monthly_leave_accrual.apply().get()

    def test_runs_once_for_every_month_in_either_celery_time_zone(self):
        # crontab(day_of_month='28-31', hour=20, minute=5) read in UTC and in Asia/Dubai.
        for hour in (20, 16):
            MonthlyLeaveAccrualLog.objects.all().delete()
            done = []
            for year in (2027, 2028):  # common and leap year
                for month in range(1, 13):
                    for day in range(28, monthrange(year, month)[1] + 1):
                        result = self.run_at(datetime(year, month, day, hour, 5, tzinfo=dt_timezone.utc))
                        if result['status'] == 'success':
                            done.append((result['year'], result['month']))
                            self.assertEqual(day, monthrange(year, month)[1])
            expected = [(2027, month) for month in range(2, 13)] + [(2028, month) for month in range(1, 13)] + [(2029, 1)]
            self.assertEqual(done, expected)

    def test_catches_up_missed_months_and_updates_monthly_rows(self):
        self.freeze(date(2026, 8, 20))
        record, joiner = self.ledger(), self.ledger(code='E2', joined=date(2026, 8, 17))
        self.assertEqual(record.total_earned, Decimal('14.6664'))
        self.assertEqual(self.run_at(datetime(2026, 11, 30, 20, 5, tzinfo=dt_timezone.utc))['status'], 'success')
        for item, joined in ((record, None), (joiner, date(2026, 8, 17))):
            item.refresh_from_db()
            self.assertAlmostEqual(item.total_earned, expected_earned(joined, 2026, 12), delta=CENT)
            self.assertEqual(sum(row.earned for row in item.monthly_breakdown.all()), item.total_earned)
        self.assertEqual(self.run_at(datetime(2026, 11, 30, 20, 6, tzinfo=dt_timezone.utc))['reason'], 'already_run')

    def test_failed_run_can_be_retried(self):
        self.ledger()
        moment = datetime(2026, 11, 30, 20, 5, tzinfo=dt_timezone.utc)
        with patch('apps.payroll.services.leave_accrual.compute_accrual_for_record', side_effect=RuntimeError('database')), \
                patch.object(run_monthly_leave_accrual, 'retry', side_effect=Retry()), \
                patch('apps.payroll.tasks.timezone.now', return_value=moment):
            with self.assertRaises(Retry):
                run_monthly_leave_accrual.run()
        self.assertEqual(MonthlyLeaveAccrualLog.objects.get().status, 'failed')
        self.assertEqual(self.run_at(moment)['status'], 'success')
        self.assertEqual(MonthlyLeaveAccrualLog.objects.get().status, 'success')


class LeaveEncashmentTests(LeaveLedgerBase):
    def test_encashes_only_days_not_taken_and_keeps_approved_leave(self):
        record, other = self.ledger(), self.ledger(code='E2')
        self.approve(date(2026, 10, 12), date(2026, 10, 12))
        self.approve(date(2026, 10, 12), date(2026, 10, 14), code='E2')
        rows = {row['employee_code']: row for row in run_leave_encashment(2026, 10)['preview']}
        self.assertAlmostEqual(rows['E1']['days_encashed'], 0.8333, places=4)
        self.assertEqual(rows['E2']['days_encashed'], 0)
        self.assert_balanced(record, 1)
        self.assert_balanced(other, 3)
        self.assertEqual(record.total_encashed, Decimal('0.8333'))

    def test_uses_the_accrual_formula_when_the_monthly_row_is_stale(self):
        self.freeze(date(2026, 8, 31))
        record = self.ledger()
        self.assertEqual(record.monthly_breakdown.get(month=9).earned, 0)
        self.freeze(date(2026, 9, 20))
        self.assertAlmostEqual(run_leave_encashment(2026, 9)['total_days_encashed'], 1.8333, places=4)

    def test_future_period_cannot_be_used_up_and_a_period_runs_once(self):
        self.ledger()
        with self.assertRaises(EncashmentPeriodError):
            run_leave_encashment(2026, 12)
        self.assertFalse(LeaveEncashmentRun.objects.exists())
        run_leave_encashment(2026, 10)
        with self.assertRaises(EncashmentAlreadyRunError):
            run_leave_encashment(2026, 10)

    def test_completed_period_shows_what_was_recorded(self):
        record = self.ledger()
        run_leave_encashment(2026, 10)
        EmployeeLeaveMonthly.objects.filter(record=record, month=10).update(encashed=Decimal('1'), encashment_pay=100)
        row = run_leave_encashment(2026, 10, dry_run=True)['preview'][0]
        self.assertEqual((row['days_encashed'], row['encashment_pay'], row['daily_rate']), (1.0, 100.0, 100.0))


class LeaveLedgerApiTests(LeaveLedgerBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        User = get_user_model()
        self.admin = User.objects.create_superuser(username='admin', email='admin@example.test', password='x')
        self.user = User.objects.create_user(username='person', email='person@example.test', password='x')
        organization = Organization.objects.create(code='T', name='T')
        module, _ = Module.objects.get_or_create(code='payroll', defaults={'name': 'Payroll'})
        for action in ('read', 'create', 'update'):
            Permission.objects.get_or_create(code=f'payroll.{action}', defaults={'module': module, 'name': action, 'action': action})
        for user, code in ((self.admin, 'ADM'), (self.user, 'BIO-7')):
            profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': organization})
            UserProfile.objects.filter(pk=profile.pk).update(employee_id=code, status='active')

    def get(self, user, path, **params):
        self.client.force_authenticate(get_user_model().objects.get(pk=user.pk))
        return self.client.get(f'/api/v1/payroll/{path}', params)

    def test_employee_sees_the_ledger_of_the_linked_master_record_only(self):
        EmployeeMaster.objects.create(
            user=self.user, employee_number='M7', employee_code='M7', emp_code='M7', email=self.user.email,
            first_name='P', last_name='Q', join_date=date(2020, 1, 1))
        self.ledger(code='M7')
        self.ledger(code='OTHER')
        rows = self.get(self.user, 'leave-records/', mine='true', year=2026).data['results']
        self.assertEqual([row['employee_code'] for row in rows], ['M7'])
        rows = self.get(self.user, 'leave-records/', employee_code='OTHER', year=2026).data['results']
        self.assertEqual([row['employee_code'] for row in rows], ['M7'])

    def test_every_screen_source_agrees_with_the_ledger(self):
        record = self.ledger()
        record.monthly_breakdown.filter(month=3).update(taken=4)
        compute_accrual_for_record(record, 2026, resync_totals=True)
        self.approve(date(2026, 10, 29), date(2026, 11, 3))
        self.assert_balanced(record, 8)
        row = self.get(self.admin, 'leave-records/', year=2026).data['results'][0]
        self.assertEqual([row['taken_by_month'][index] for index in (2, 9, 10)], [4, 2, 2])
        detail = self.get(self.admin, f'leave-records/{record.pk}/').data
        self.assertEqual(sum(Decimal(item['taken']) for item in detail['monthly_breakdown']), 8)
        self.assertEqual(Decimal(detail['monthly_breakdown'][-1]['balance']), record.leave_balance)
        summary = self.get(self.admin, 'annual-leave-balance/', year=2026, month=12).data['balances']['E1']
        self.assertEqual(Decimal(str(summary['balance'])), record.leave_balance)
        self.assertEqual(self.get(self.admin, 'annual-leave-balance/', year=2026, month=10).data['balances']['E1']['taken_ytd'], 6)

    def test_year_filter_includes_leave_that_crosses_new_year(self):
        self.approve(date(2025, 12, 29), date(2026, 1, 2))
        self.approve(date(2027, 1, 4), date(2027, 1, 5))
        for year, count in ((2025, 1), (2026, 1), (2027, 1), (2024, 0)):
            self.assertEqual(self.get(self.admin, 'leave-requests/', year=year).data['count'], count, year)

    def test_carry_forward_change_keeps_a_decision_made_meanwhile(self):
        record = self.ledger()
        from apps.payroll.views import EmployeeLeaveRecordViewSet
        original = EmployeeLeaveRecordViewSet.perform_update

        def approve_first(view, serializer):
            self.approve(date(2026, 10, 12), date(2026, 10, 13))
            return original(view, serializer)

        self.client.force_authenticate(self.admin)
        with patch.object(EmployeeLeaveRecordViewSet, 'perform_update', approve_first):
            response = self.client.patch(f'/api/v1/payroll/leave-records/{record.pk}/', {'carryforward': '5'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_balanced(record, 2)
        self.assertEqual(record.carryforward, 5)

    def test_carry_forward_into_2027_is_limited_to_ten_days(self):
        new, old = self.ledger(year=2027), self.ledger(code='OLD')
        self.client.force_authenticate(self.admin)

        def edit(record, days):
            return self.client.patch(f'/api/v1/payroll/leave-records/{record.pk}/', {'carryforward': days}, format='json')

        self.assertEqual(edit(new, '10').status_code, 200)
        response = edit(new, '10.01')
        self.assertEqual(response.status_code, 400)
        self.assertIn('cannot exceed 10 days', str(response.data))
        new.refresh_from_db()
        self.assertEqual(new.carryforward, 10)
        self.assertEqual(edit(old, '12').status_code, 200)  # 2026 is unchanged

    def upload(self, year, *days):
        from io import BytesIO
        import openpyxl
        book = openpyxl.Workbook()
        book.remove(book.active)
        for index, value in enumerate(days):
            sheet = book.create_sheet(f'S{index}')
            sheet['B1'], sheet['B2'], sheet['E10'], sheet['E1'] = f'Person {index}', f'9000{index}', value, datetime(2020, 1, 1)
        data = BytesIO()
        book.save(data)
        data.seek(0)
        data.name = 'leave.xlsx'
        self.client.force_authenticate(self.admin)
        return self.client.post('/api/v1/payroll/sync-leave-data/', {'file': data, 'year': year, 'branch': 'RAD'}, format='multipart')

    def test_workbook_over_the_carry_forward_limit_changes_nothing(self):
        response = self.upload(2027, 4, 10.5)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('S1 (10.50)', response.data['error'])
        self.assertFalse(EmployeeLeaveRecord.objects.filter(year=2027).exists())
        self.assertEqual(self.upload(2027, 4, 10).data['created'], 2)
        self.assertEqual(sorted(EmployeeLeaveRecord.objects.filter(year=2027).values_list('carryforward', flat=True)), [4, 10])
        self.assertEqual(self.upload(2026, 15).data['created'], 1)

    def test_future_encashment_is_refused_by_the_api(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/v1/payroll/leave-encashment/run/', {'year': 2026, 'month': 12}, format='json')
        self.assertEqual(response.status_code, 400, response.data)


class LeaveBalanceBoundaryTests(LeaveLedgerBase):
    def test_full_entitlement_can_be_booked_but_not_half_a_day_more(self):
        from rest_framework.exceptions import ValidationError
        from apps.payroll.services.leave_approval import validate_annual_balance
        self.freeze(date(2026, 12, 14))
        record = self.ledger()
        self.assertEqual(record.leave_balance, Decimal('21.9996'))
        request = LeaveRequest(employee_code='E1', leave_type=self.annual, start_date=date(2026, 3, 2), end_date=date(2026, 3, 31))
        self.assertEqual(weekdays(request.start_date, request.end_date), 22)
        validate_annual_balance(request)
        LeaveRequest.objects.create(employee_code='E1', employee_name='Employee E1', leave_type=self.annual,
                                    start_date=date(2026, 5, 4), end_date=date(2026, 5, 4), half_day=True)
        with self.assertRaises(ValidationError):
            validate_annual_balance(request)
