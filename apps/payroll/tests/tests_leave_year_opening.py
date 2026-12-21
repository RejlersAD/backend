"""Opening a new leave year changes the carry forward and nothing else."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster
from apps.payroll.models import EmployeeLeaveRecord
from apps.payroll.services import leave_year_opening as opening
from apps.payroll.services.leave_accrual import compute_accrual_for_record
from apps.rbac.models import AuditLog, Module, Organization, Permission, Role, UserProfile, UserRole

from .tests_leave_ledger import LeaveLedgerBase

URL = '/api/v1/payroll/leave-year/'


class LeaveYearOpeningTests(LeaveLedgerBase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.admin = User.objects.create_superuser(username='root', email='root@example.test', password='x')
        self.hr = User.objects.create_user(username='hr', email='hr@example.test', password='x', is_staff=True)
        organization = Organization.objects.create(code='T', name='T')
        module, _ = Module.objects.get_or_create(code='payroll', defaults={'name': 'Payroll'})
        role, _ = Role.objects.get_or_create(code='hr_manager', defaults={'name': 'HR Manager', 'level': 3})
        for action in ('read', 'create', 'update'):
            permission, _ = Permission.objects.get_or_create(
                code=f'payroll.{action}', defaults={'module': module, 'name': action, 'action': action})
            role.permissions.add(permission)
        role.modules.add(module)
        for user in (self.admin, self.hr):
            profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': organization})
            UserProfile.objects.filter(pk=profile.pk).update(employee_id=user.username.upper(), status='active')
        UserRole.objects.create(user_profile=self.hr.rbac_profile, role=role)
        for code in ('HIGH', 'LOW', 'DEBT'):
            EmployeeMaster.objects.create(
                employee_number=code, employee_code=code, emp_code=code, email=f'{code}@example.test', first_name=code,
                last_name='Person', join_date=date(2020, 1, 1), employment_status='active', branch='RAD')
            self.ledger(code=code)
        # Full year is 22 days. Leave the balances at 22, 4 and -3.
        EmployeeLeaveRecord.objects.filter(employee_code='LOW').update(total_taken=18)
        EmployeeLeaveRecord.objects.filter(employee_code='DEBT').update(total_taken=25)
        self.ledger(code='GONE')  # last year's ledger, no active employee
        self.before = self.history()

    def history(self):
        return list(EmployeeLeaveRecord.objects.filter(year=2026).order_by('pk').values())

    def new(self, code):
        return EmployeeLeaveRecord.objects.get(employee_code=code, year=2027)

    def call(self, method='post', user=None, **data):
        client = APIClient()
        client.force_authenticate(get_user_model().objects.get(pk=(user or self.admin).pk))
        return getattr(client, method)(URL, {'year': 2027, **data}, **({'format': 'json'} if method == 'post' else {}))

    def test_preview_writes_nothing_and_opening_waits_for_the_new_year(self):
        self.freeze(date(2026, 12, 18))
        self.assertEqual(opening.default_year(), 2027)
        data = self.call('get').data
        self.assertEqual((data['employees'], data['changes'], data['can_open']), (3, 3, False))
        self.assertEqual(data['left_out'], ['Employee GONE'])
        self.assertEqual(self.call().status_code, 400)
        self.assertFalse(EmployeeLeaveRecord.objects.filter(year=2027).exists())
        self.assertEqual(self.before, self.history())

    def test_carry_caps_unused_days_and_keeps_debt(self):
        self.freeze(date(2027, 1, 2))
        self.approve(date(2027, 1, 4), date(2027, 1, 5), code='HIGH')
        self.assertEqual(self.call().status_code, 200)
        month = Decimal('1.8333')
        for code, carried, taken in (('HIGH', Decimal(10), 2), ('LOW', Decimal('3.9996'), 0), ('DEBT', Decimal('-3.0004'), 0)):
            record = self.new(code)
            self.assertAlmostEqual(record.carryforward, carried, places=3)
            self.assert_balanced(record, taken)
            self.assertEqual(record.leave_balance, record.carryforward + month - taken)
            stored = list(record.monthly_breakdown.order_by('month').values_list('balance', flat=True))
            compute_accrual_for_record(record, 2027)  # the core calculation agrees with every figure
            self.assertEqual(stored, list(record.monthly_breakdown.order_by('month').values_list('balance', flat=True)))
        self.assertEqual(self.before, self.history())
        log = AuditLog.objects.get(resource_type=opening.AUDIT_RESOURCE)
        self.assertEqual((log.user, len(log.changes)), (self.admin, 3))

    def test_repeat_changes_nothing_and_hr_figures_are_kept_unless_replaced(self):
        self.freeze(date(2027, 1, 2))
        self.call()
        self.assertEqual(self.call().data['changes'], 0)
        EmployeeLeaveRecord.objects.filter(employee_code='HIGH', year=2027).update(
            carryforward=7, leave_balance=Decimal('8.8333'))
        self.assertEqual(self.call().data['kept'], 1)
        self.assertEqual(self.new('HIGH').carryforward, 7)
        self.call(replace=True)
        self.assertEqual(self.new('HIGH').carryforward, 10)
        self.assert_balanced(self.new('HIGH'), 0)

    def test_start_from_zero_for_one_employee(self):
        self.freeze(date(2027, 1, 2))
        self.call()
        self.call(mode='zero', replace=True, employee_code='HIGH')
        self.assertEqual(self.new('HIGH').carryforward, 0)
        self.assert_balanced(self.new('HIGH'), 0)
        self.assertNotEqual(self.new('LOW').carryforward, 0)

    def test_only_super_administrators(self):
        self.freeze(date(2027, 1, 2))
        for method in ('get', 'post'):
            response = self.call(method, user=self.hr)
            self.assertEqual(response.status_code, 403)
            self.assertIn('Only a super administrator', str(response.data))  # not an outer module block

    def test_current_and_invalid_years_are_refused(self):
        for data in ({'year': 2026}, {'year': 2028}, {'year': 'x'}, {'mode': 'other'}):
            self.assertEqual(self.call('get', **data).status_code, 400)
