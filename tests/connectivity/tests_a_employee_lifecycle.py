"""Scenario A: employee lifecycle handoffs (synthetic data only).

``known_gap`` marks a handoff that does not work in V1 today; see support.py.
"""
import inspect
from datetime import date
from decimal import Decimal
from unittest import mock

from celery import current_app
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.hr_core.models import EmployeeMaster
from apps.onboarding.models import Checklist
from apps.onboarding.tests import tests_separation as separation
from apps.onboarding.views import OFFBOARDING_CHECKLIST_TEMPLATES, ChecklistViewSet, OffboardingRecordViewSet
from apps.payroll_engine.models import PayrollAdjustment, PayrollEmployee
from apps.payroll_engine.test_support import active_profile, grant_payroll
from apps.rbac.action_policy import module_action_allowed
from apps.rbac.models import AccessRequest, Module, Organization, Permission, Role, RoleModule, UserProfile, UserRole
from apps.rbac.module_actions import ensure_module_actions
from apps.rbac.views import AccessRequestViewSet
from apps.timesheet.models import BiometricUserMaster, DailyAttendanceSummary, ValueFrameEntry, ValueFrameImport

from .support import known_gap


class EmployeeExitTests(TestCase):
    setUp = separation.SeparationTests.setUp
    separate = separation.SeparationTests.separate

    def _finish_checklist(self, record):
        for stage in OFFBOARDING_CHECKLIST_TEMPLATES:
            Checklist.objects.create(offboarding_record=record, stage=stage, task_name=f'Task {stage}',
                                     completed=True, due_date=self.last_day)

    def test_a1_explicit_completion_closes_the_login(self):
        record, _, _ = self.separate()
        self._finish_checklist(record)
        request = APIRequestFactory().post('/', {}, format='json')
        force_authenticate(request, self.hr)
        # Who may complete the stage is covered by tests_lifecycle_stage_permissions; this checks the effect.
        with mock.patch('apps.onboarding.views.can_manage_offboarding_stage', return_value=True), \
                self.captureOnCommitCallbacks(execute=True):
            response = OffboardingRecordViewSet.as_view({'post': 'mark_completed'})(request, pk=record.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)

    def test_a2_ticking_the_last_checklist_item_closes_the_login(self):
        record, _, _ = self.separate()
        self._finish_checklist(record)
        first, last = Checklist.objects.filter(offboarding_record=record).order_by('pk')[:2]
        Checklist.objects.filter(pk__in=[first.pk, last.pk]).update(completed=False)

        self._tick(first)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.is_active, 'The login must stay open while an item is still open.')

        self._tick(last)
        record.refresh_from_db()
        self.assertEqual(record.status, 'completed')
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active, 'Offboarding is complete but the login is still open.')
        self.assertEqual(EmployeeMaster.objects.get(user=self.employee).employment_status, 'exited')

    def _tick(self, item):
        request = APIRequestFactory().patch('/', {'completed': True}, format='json')
        force_authenticate(request, self.hr)
        with mock.patch('apps.onboarding.views.can_manage_offboarding_stage', return_value=True), \
                self.captureOnCommitCallbacks(execute=True):
            response = ChecklistViewSet.as_view({'patch': 'partial_update'})(request, pk=item.pk)
        self.assertEqual(response.status_code, 200, response.data)


class AttendanceToPayrollTests(TestCase):
    """EmployeeMaster -> attendance gap -> payroll deduction, on the current employee table."""

    def setUp(self):
        matrix = mock.patch('apps.timesheet.valueframe._matrix_office_days', return_value=None)
        matrix.start()
        self.addCleanup(matrix.stop)
        users = get_user_model().objects
        self.payroll = users.create_user(username='conn-payroll', email='conn-payroll@example.test')
        grant_payroll(self.payroll, 'hr_manager', actions=('read', 'create', 'update'))
        staff = users.create_user(username='conn-staff', email='conn-staff@example.test')
        active_profile(staff)
        self.master = EmployeeMaster.objects.create(
            user=staff, first_name='Alpha', last_name='Staff', email=staff.email, employee_number='CN1',
            employee_code='CN1', emp_code='CN1', join_date=date(2021, 1, 1))
        PayrollEmployee.objects.filter(pk=self.master.pk).update(
            basic=Decimal('9000'), housing=Decimal('3000'), transport=Decimal('1000'),
            is_active=True)
        self.item = ValueFrameImport.objects.create(period_start=date(2026, 8, 1), period_end=date(2026, 8, 31),
                                                    file_name='VF.xlsx', file_sha256='x', employee_count=1)
        ValueFrameEntry.objects.create(vf_import=self.item, employee_code='CN1', employee_name='Alpha', normal_hours=45)
        BiometricUserMaster.objects.create(employee_code='CN1', full_name='Alpha')
        DailyAttendanceSummary.objects.create(employee_code='CN1', date=date(2026, 8, 3), effective_hours=9)

    def test_a3_payroll_reads_the_employee_master_and_prices_the_attendance_gap(self):
        self.assertEqual(PayrollEmployee.objects.get(pk=self.master.pk).employee_no, 'CN1')
        client = APIClient()
        client.force_authenticate(user=self.payroll)
        from apps.payroll_engine.tests_valueframe_handoff import BASE
        response = client.get(f'{BASE}{self.item.pk}/proposal/')
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        line = next(row for row in response.data['lines'] if row['employee_code'] == 'CN1')
        self.assertEqual((line['gap_days'], line['amount']), ('4.0', '2000.00'))
        self.assertFalse(PayrollAdjustment.objects.exists(), 'A proposal must not change payroll by itself.')


class AccessLifecycleTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        org = Organization.objects.create(name='Rejlers', code='REJ-CONN')
        self.viewer, _ = Role.objects.get_or_create(code='viewer', defaults={'name': 'Viewer', 'level': 1})
        self.module = Module.objects.create(code='conn_confidential', name='Confidential module')
        ensure_module_actions(Module, Permission, module_ids=[self.module.pk])  # normally added on commit
        self.people = []
        for name in ('requester', 'bystander'):
            user = users.create_user(username=f'conn-{name}', email=f'conn-{name}@example.test')
            profile = UserProfile.objects.create(user=user, organization=org, status='active')
            UserRole.objects.get_or_create(user_profile=profile, role=self.viewer)
            self.people.append(profile)
        self.admin = users.create_superuser(username='conn-admin', email='conn-admin@example.test', password='unused')

    def _decide(self, actor, module):
        item = AccessRequest.objects.create(user_profile=self.people[0], module=module)
        request = APIRequestFactory().post('/', {}, format='json')
        force_authenticate(request, actor)
        with mock.patch('apps.rbac.approval_eligibility.require_approval'), \
                mock.patch.object(AccessRequestViewSet, '_is_manager', return_value=True), \
                self.captureOnCommitCallbacks(execute=True):
            response = AccessRequestViewSet.as_view({'post': 'approve'})(request, pk=item.pk)
        item.refresh_from_db()
        return response, item

    def _approve(self):
        response, _ = self._decide(self.admin, self.module)
        self.assertEqual(response.status_code, 200, response.data)

    def _has_module(self, profile):
        return RoleModule.objects.filter(role__userrole__user_profile=profile, module=self.module).exists()

    def test_a4_approving_one_request_gives_access_only_to_the_requester(self):
        self._approve()
        self.assertFalse(self._has_module(self.people[1]), 'A colleague who asked for nothing gained the module.')

    def test_a5_the_requester_receives_the_module(self):
        self._approve()
        self.assertTrue(self._has_module(self.people[0]))

    def _allowed(self, profile, action):
        user = get_user_model().objects.get(pk=profile.user_id)
        return module_action_allowed(user, self.module.code, action)

    def test_a7_the_server_lets_only_the_requester_view_and_nobody_change(self):
        self.assertFalse(self._allowed(self.people[0], 'read'))
        self._approve()
        self.assertTrue(self._allowed(self.people[0], 'read'))
        for action in ('create', 'update', 'approve', 'delete', 'export'):
            self.assertFalse(self._allowed(self.people[0], action), action)
        self.assertFalse(self._allowed(self.people[1], 'read'))
        self.assertFalse(RoleModule.objects.filter(role=self.viewer, module=self.module).exists())

    def test_a8_a_restricted_hr_module_needs_a_super_administrator(self):
        payroll, _ = Module.objects.get_or_create(code='payroll', defaults={'name': 'Payroll'})
        reviewer = get_user_model().objects.create_user(username='conn-ict', email='conn-ict@example.test')
        response, item = self._decide(reviewer, payroll)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(item.status, AccessRequest.STATUS_PENDING)
        self.assertFalse(UserRole.objects.filter(user_profile=self.people[0], role__modules=payroll).exists())

    def test_a9_a_failed_grant_leaves_the_request_pending(self):
        with mock.patch('apps.rbac.access_grants.RoleModule.objects.get_or_create', side_effect=RuntimeError('synthetic')):
            with self.assertRaises(RuntimeError):
                self._decide(self.admin, self.module)
        self.assertEqual(AccessRequest.objects.get().status, AccessRequest.STATUS_PENDING)


class ScheduledJobContractTests(TestCase):
    def _problems(self):
        current_app.loader.import_default_modules()
        problems = []
        for name, entry in settings.CELERY_BEAT_SCHEDULE.items():
            task = current_app.tasks.get(entry['task'])
            if task is None:
                problems.append(f"{name}: task {entry['task']} is not registered")
                continue
            try:
                inspect.signature(task.run).bind(*entry.get('args', ()), **entry.get('kwargs', {}))
            except TypeError as exc:
                problems.append(f"{name}: {entry['task']} {exc}")
        return problems

    @known_gap('G06', 'some scheduled jobs can never start')
    def test_a6_every_scheduled_job_can_be_started(self):
        problems = self._problems()
        for line in problems:
            print('SCHEDULE PROBLEM:', line)
        self.assertEqual(problems, [])
