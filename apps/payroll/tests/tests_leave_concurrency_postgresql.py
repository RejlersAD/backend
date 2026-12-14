"""Two people acting on leave at once. Needs PostgreSQL row locks.

Skipped on SQLite. Run against the disposable container described in
docs/PROCUREMENT_CONCURRENCY_POSTGRESQL.md with settings_procurement_postgresql_test.
"""
import threading
from datetime import date
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster, HRWorkflowDefinition, HRWorkflowStage
from apps.payroll.models import EmployeeLeaveRecord, LeaveEncashmentRun, LeaveRequest, LeaveType
from apps.payroll.services.leave_accrual import compute_accrual_for_record
from apps.procurement.tests.approval_fixtures import grant_approval, set_position


@override_settings(ROOT_URLCONF='config.urls_leave_test')
@skipUnless(connection.vendor == 'postgresql', 'Row locking requires PostgreSQL')
class LeaveConcurrencyTests(TransactionTestCase):
    def setUp(self):
        User = get_user_model()
        for name in ('employee', 'manager', 'hr', 'hr2'):
            setattr(self, name, User.objects.create_user(username=name, email=f'{name}@example.test', password='x'))
        for user, title in ((self.manager, 'Project Manager'), (self.hr, 'HR Manager'), (self.hr2, 'HR Manager')):
            grant_approval(user, 'payroll')
            record = set_position(user, title)
            if user == self.manager:
                manager = record
        self.admin = User.objects.create_superuser(username='admin', email='admin@example.test', password='x')
        EmployeeMaster.objects.create(
            user=self.employee, employee_number='E1', employee_code='E1', emp_code='E1', email=self.employee.email,
            first_name='Test', last_name='Employee', join_date=date(2020, 1, 1), manager=manager)
        self.annual = LeaveType.objects.create(code='AL-T', name='Annual', category='annual')
        definition = HRWorkflowDefinition.objects.create(
            code='leave_request_v1', version=1, name='Leave', subject_type='payroll.leave_request')
        HRWorkflowStage.objects.create(definition=definition, code='manager_review', name='Manager', sequence=1,
                                       approver_type='employee_manager')
        HRWorkflowStage.objects.create(definition=definition, code='hr_review', name='HR', sequence=2,
                                       approver_type='role', approver_value='hr_manager')
        self.record = EmployeeLeaveRecord.objects.create(
            employee_code='E1', employee_name='Test Employee', year=2026, joining_date=date(2020, 1, 1),
            carryforward=Decimal('3'))
        compute_accrual_for_record(self.record, 2026, reference_date=date(2026, 12, 14))
        patcher = patch('apps.notifications.services.NotificationService.create_notification')
        patcher.start()
        self.addCleanup(patcher.stop)

    def together(self, *calls):
        """Run the calls on their own connections, released at the same moment."""
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def run(index, call):
            try:
                barrier.wait(10)
                results[index] = call()
            except Exception as error:  # reported by the assertion
                results[index] = error
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        return results

    def post(self, user, path, data=None):
        client = APIClient()
        client.force_authenticate(get_user_model().objects.get(pk=user.pk))
        return client.post(f'/api/v1/payroll/{path}', data or {}, format='json').status_code

    def submit(self, start='2026-10-05', end='2026-10-09'):
        return self.post(self.employee, 'leave-requests/',
                         {'leave_type': self.annual.pk, 'employee_name': 'x', 'start_date': start, 'end_date': end})

    def awaiting_hr(self):
        self.assertEqual(self.submit(), 201)
        leave = LeaveRequest.objects.get()
        self.assertEqual(self.post(self.manager, f'leave-requests/{leave.pk}/rm-approve/'), 200)
        return leave

    def assert_taken(self, days):
        self.record.refresh_from_db()
        self.assertEqual(self.record.total_taken, days)
        self.assertEqual(self.record.leave_balance, self.record.carryforward + self.record.total_earned
                         - self.record.total_taken - self.record.total_encashed)

    def test_double_submit_creates_one_request(self):
        self.assertEqual(sorted(self.together(self.submit, self.submit)), [201, 400])
        self.assertEqual(LeaveRequest.objects.count(), 1)

    def test_two_requests_cannot_both_use_the_last_days(self):
        EmployeeLeaveRecord.objects.update(leave_balance=5, total_earned=2)
        codes = self.together(self.submit, lambda: self.submit('2026-11-02', '2026-11-06'))
        self.assertEqual(sorted(codes), [201, 400])

    def test_two_hr_approvers_deduct_once(self):
        leave = self.awaiting_hr()
        path = f'leave-requests/{leave.pk}/approve/'
        self.assertEqual(sorted(self.together(lambda: self.post(self.hr, path), lambda: self.post(self.hr2, path))), [200, 400])
        self.assert_taken(5)

    def test_approve_and_cancel_have_one_winner(self):
        leave = self.awaiting_hr()
        codes = self.together(lambda: self.post(self.hr, f'leave-requests/{leave.pk}/approve/'),
                              lambda: self.post(self.employee, f'leave-requests/{leave.pk}/cancel/'))
        self.assertEqual(sorted(codes), [200, 400])
        leave.refresh_from_db()
        self.assert_taken(5 if leave.status == 'APPROVED' else 0)

    def test_approval_is_not_lost_to_a_recompute_or_carry_forward_edit(self):
        def edit():
            client = APIClient()
            client.force_authenticate(self.admin)
            return client.patch(f'/api/v1/payroll/leave-records/{self.record.pk}/', {'carryforward': '4'}, format='json').status_code

        leave = self.awaiting_hr()
        codes = self.together(
            lambda: self.post(self.hr, f'leave-requests/{leave.pk}/approve/'), edit,
            lambda: compute_accrual_for_record(EmployeeLeaveRecord.objects.get(), 2026) and 200)
        self.assertEqual(codes, [200, 200, 200])
        self.assert_taken(5)
        self.assertEqual(self.record.carryforward, 4)

    def test_two_encashment_runs_pay_once(self):
        run = lambda: self.post(self.admin, 'leave-encashment/run/', {'year': 2026, 'month': 9})
        self.assertEqual(sorted(self.together(run, run)), [201, 409])
        self.assertEqual(LeaveEncashmentRun.objects.count(), 1)
        self.record.refresh_from_db()
        self.assertEqual(self.record.total_encashed, Decimal('1.8333'))
        self.assert_taken(0)
