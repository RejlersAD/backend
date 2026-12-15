"""Approvers outside HR decide assigned items, and nothing else in HR or payroll opens for them."""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.project_models import Project, ProjectMember
from apps.hr_core.models import (EmployeeMaster, EmployeeServiceRequest, HRWorkflowDefinition, HRWorkflowInstance,
                                 HRWorkflowStage, HRWorkflowTask, OvertimeRequest, PerformanceCycle, PerformanceGoal)
from apps.onboarding.models import OffboardingRecord
from apps.payroll.models import DailyWorkLog, LeaveRequest, LeaveType
from apps.payroll.services.leave_approval import active_hr_approvers
from apps.procurement.tests.approval_fixtures import set_position
from apps.rbac.models import (Module, Organization, Permission, Role, RoleModule, RolePermission, UserPermissionOverride,
                              UserProfile, UserRole)
from apps.rbac.module_actions import ensure_module_actions
from apps.site_visits.models import ClientSite, SiteVisitRequest

HR_MODULES = ('hr_management', 'payroll', 'timesheet', 'hr_onboarding', 'user_mgmt')
API = '/api/v1'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AssignedApprovalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organization.objects.create(code='ASSIGNED', name='Assigned approvals')
        cls.default, _ = Role.objects.get_or_create(code='default', defaults={'name': 'Default', 'level': 4})
        cls.hr_role, _ = Role.objects.get_or_create(code='hr_admin', defaults={'name': 'HR & Payroll Administrator', 'level': 2})
        cls.grant(cls.default, 'hr_self_service')
        cls.grant(cls.hr_role, *HR_MODULES)
        roles_module, _ = Module.objects.get_or_create(code='role_access_mgmt', defaults={'name': 'Roles'})
        ensure_module_actions(Module, Permission, module_ids=[roles_module.pk])
        cls.person = {}
        for name, title, department in (
            ('employee', 'Piping Engineer', 'Engineering'), ('manager', 'Project Manager', 'Project Delivery'),
            ('other', 'Lead Engineer', 'Engineering'), ('holder', 'Process Manager', 'Engineering'),
            ('hr', 'HR Assistant', 'Human Resources'), ('boss', 'Director', 'Management'),
        ):
            user = get_user_model().objects.create_user(name, email=f'{name}@example.test', password='x',
                first_name=name.title(), last_name='Person', is_superuser=name == 'boss')
            profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': cls.org})
            UserRole.objects.filter(user_profile=profile).delete()
            UserRole.objects.create(user_profile=profile, role=cls.default, is_primary=True)
            set_position(user, title)
            EmployeeMaster.objects.filter(user=user).update(department=department)
            cls.person[name] = user
        for name in ('holder', 'hr'):
            UserRole.objects.create(user_profile=cls.person[name].rbac_profile, role=cls.hr_role)
        cls.manager = EmployeeMaster.objects.get(user=cls.person['manager'])
        EmployeeMaster.objects.filter(user=cls.person['employee']).update(manager=cls.manager)
        cls.employee = EmployeeMaster.objects.get(user=cls.person['employee'])
        cls.leave_type, _ = LeaveType.objects.get_or_create(code='OTHER', defaults={'name': 'Other', 'category': 'other'})

    @staticmethod
    def grant(role, *codes):
        for code in codes:
            module, _ = Module.objects.get_or_create(code=code, defaults={'name': code})
            ensure_module_actions(Module, Permission, module_ids=[module.pk])
            RoleModule.objects.get_or_create(role=role, module=module)
            for permission in module.permissions.filter(is_active=True):
                RolePermission.objects.get_or_create(role=role, permission=permission)

    def setUp(self):
        self.notify = patch('apps.notifications.services.NotificationService.create_notification', return_value=None).start()
        self.addCleanup(patch.stopall)

    def workflow(self, code, subject, *, hr_role='hr_admin'):
        definition, created = HRWorkflowDefinition.objects.get_or_create(
            code=code, version=1, defaults={'name': code, 'subject_type': subject, 'is_active': True})
        if created or not definition.stages.exists():
            HRWorkflowStage.objects.create(definition=definition, code='manager_review', name='Manager review',
                sequence=1, approver_type='employee_manager')
            HRWorkflowStage.objects.create(definition=definition, code='hr_review', name='HR review',
                sequence=2, approver_type='role', approver_value=hr_role)
        return definition

    def call(self, who, method, path, data=None):
        client = APIClient()
        client.force_authenticate(get_user_model().objects.get(pk=self.person[who].pk))
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(client, method)(f'{API}{path}', data, format='json')

    def queue(self, who):
        response = self.call(who, 'get', '/hr/assigned-approvals/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['results']

    def leave(self, start='2026-10-05'):
        self.workflow('leave_request_v1', 'payroll.leave_request', hr_role='hr_manager')
        response = self.call('employee', 'post', '/payroll/leave-requests/', {
            'leave_type': self.leave_type.pk, 'employee_name': 'x', 'start_date': start, 'end_date': start})
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def started(self, model, code, subject, **fields):
        """A pending record on its manager stage, without the subject's own submission rules."""
        definition = self.workflow(code, subject)
        record = model.objects.create(employee=self.employee, status='pending', **fields)
        stage = definition.stages.get(code='manager_review')
        instance = HRWorkflowInstance.objects.create(definition=definition, subject_type=subject, subject_id=str(record.pk),
            employee=self.employee, requested_by=self.person['employee'], current_stage=stage)
        HRWorkflowTask.objects.create(instance=instance, stage=stage, assigned_to=self.person['manager'])
        model.objects.filter(pk=record.pk).update(workflow_instance=instance)
        return record

    # ── The gap that was reported ────────────────────────────────────────────

    def test_approver_outside_hr_cannot_open_hr_or_payroll_by_direct_address(self):
        self.leave()
        for path in ('/hr/employees/', '/hr/overtime-requests/', '/hr/promotion-cases/', '/hr/goals/',
                     '/hr/recruitment-candidates/', '/hr/audit-events/', '/hr/workflows/', '/hr/help-desk/',
                     '/payroll-engine/employees/', '/payroll-engine/payslips/', '/payroll/daily-logs/', '/payroll/leave-calendar/',
                     '/payroll/salary-structures/', '/onboarding/offboarding/', '/onboarding/onboarding/',
                     '/site-visits/requests/', '/rbac/users/'):
            with self.subTest(path=path):
                self.assertEqual(self.call('manager', 'get', path).status_code, 403)

    # ── Leave ────────────────────────────────────────────────────────────────

    def test_line_manager_without_hr_role_decides_leave_then_hr_completes_it(self):
        pk = self.leave()
        listed = self.call('manager', 'get', '/payroll/leave-requests/pending-for-me/').data
        self.assertEqual([row['id'] for row in listed['results']], [pk])
        for who in ('other', 'holder', 'hr', 'boss', 'employee'):
            with self.subTest(who=who):
                self.assertNotEqual(self.call(who, 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 200)
        self.assertEqual(self.call('manager', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 200)
        self.assertEqual(LeaveRequest.objects.get(pk=pk).status, 'RM_APPROVED')
        # The final step is HR's: neither the manager nor a non-HR holder of the HR role.
        for who in ('manager', 'holder', 'other'):
            with self.subTest(who=who):
                self.assertIn(self.call(who, 'post', f'/payroll/leave-requests/{pk}/approve/', {}).status_code, (403, 404))
        done = self.call('hr', 'post', f'/payroll/leave-requests/{pk}/approve/', {})
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(LeaveRequest.objects.get(pk=pk).status, 'APPROVED')

    def test_line_manager_can_reject_leave(self):
        pk = self.leave()
        self.assertEqual(self.call('manager', 'post', f'/payroll/leave-requests/{pk}/rm-reject/', {'note': 'Peak week'}).status_code, 200)

    def test_referred_person_decides_without_hr_role(self):
        pk = self.leave()
        self.assertEqual(self.call('other', 'post', f'/payroll/leave-requests/{pk}/refer-to/',
                                   {'approver_id': self.person['other'].pk}).status_code, 404)
        sent = self.call('manager', 'post', f'/payroll/leave-requests/{pk}/refer-to/', {'approver_id': self.person['other'].pk})
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertNotEqual(self.call('manager', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 200)
        self.assertEqual(self.call('other', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 200)

    def test_new_manager_takes_over_and_former_manager_loses_the_decision(self):
        pk = self.leave()
        EmployeeMaster.objects.filter(pk=self.employee.pk).update(manager=EmployeeMaster.objects.get(user=self.person['other']))
        self.assertEqual(self.call('manager', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 403)
        self.assertEqual(self.call('other', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 200)

    def test_explicit_denial_still_wins_over_assignment(self):
        pk = self.leave()
        for permission in Permission.objects.filter(module__code='payroll', action='approve', is_active=True):
            UserPermissionOverride.objects.create(user_profile=self.person['manager'].rbac_profile, permission=permission, allowed=False)
        self.assertEqual(self.call('manager', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 403)
        self.assertEqual(LeaveRequest.objects.get(pk=pk).status, 'PENDING')

    def test_final_leave_approvers_are_hr_staff_and_super_administrators(self):
        self.assertEqual(set(active_hr_approvers().values_list('username', flat=True)), {'hr', 'boss'})

    def test_general_admin_role_no_longer_shows_everyones_leave(self):
        self.leave()
        admin, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Admin', 'level': 2})
        UserRole.objects.create(user_profile=self.person['other'].rbac_profile, role=admin)
        def count(who):
            data = self.call(who, 'get', '/payroll/leave-requests/').data
            return len(data['results'] if isinstance(data, dict) else data)
        self.assertEqual(count('other'), 0)
        self.assertEqual(count('hr'), 1)

    # ── Everything else that can be assigned ─────────────────────────────────

    def assert_assigned_only(self, record, kind, *, approve_data=None):
        rows = [row for row in self.queue('manager') if row['kind'] == kind]
        self.assertEqual([row['id'] for row in rows], [str(record.pk)])
        self.assertEqual([row for row in self.queue('other') if row['kind'] == kind], [])
        self.assertEqual([row for row in self.queue('employee') if row['kind'] == kind], [])
        command = rows[0]['decisions']['approve']
        payload = {**command['payload'], 'note': 'Agreed', **(approve_data or {})}
        for who in ('other', 'employee'):
            with self.subTest(kind=kind, who=who):
                self.assertIn(self.call(who, 'post', command['url'], payload).status_code, (403, 404))
        response = self.call('manager', 'post', command['url'], payload)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row for row in self.queue('manager') if row['kind'] == kind], [])
        return response

    def test_overtime(self):
        record = self.started(OvertimeRequest, 'overtime_request_v1', 'hr.overtime_request', work_date=date(2026, 9, 1),
            requested_hours=Decimal('2.00'), reason='Shutdown', requested_by=self.person['employee'])
        with patch('apps.hr_core.overtime_attendance.validate_request_attendance'), \
                patch('apps.hr_core.workflows.position_users') as finals:
            finals.return_value.exists.return_value = True
            self.assert_assigned_only(record, 'overtime')

    def test_service_request(self):
        record = self.started(EmployeeServiceRequest, 'expense_request_v1', 'hr.expense_request', request_type='expense',
            title='Taxi', description='Client visit', amount=Decimal('80'), submitted_at=None)
        with patch('apps.hr_core.workflows.position_users') as finals:
            finals.return_value.exists.return_value = True
            self.assert_assigned_only(record, 'service')

    def test_performance_goal(self):
        cycle = PerformanceCycle.objects.create(name='2026', start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
        self.assert_assigned_only(PerformanceGoal.objects.create(cycle=cycle, employee=self.employee, title='Train', status='pending', weight=10), 'goal')

    def test_work_log(self):
        self.assert_assigned_only(DailyWorkLog.objects.create(user=self.person['employee'], log_date=date(2026, 9, 1),
            task_title='Isometrics', hours_spent=Decimal('8'), submitted_to_role='reporting_manager'), 'worklog')

    def test_site_visit(self):
        site = ClientSite.objects.create(name='Ruwais', latitude=Decimal('24.1'), longitude=Decimal('52.7'))
        self.assert_assigned_only(SiteVisitRequest.objects.create(employee=self.person['employee'], employee_name='Employee Person',
            site=site, start_date=date(2026, 9, 1), end_date=date(2026, 9, 2), purpose='Survey'), 'sitevisit')

    def exit_case(self):
        project = Project.objects.create(name='Pipeline', code='PIPE', status='active', owner=self.person['manager'])
        ProjectMember.objects.create(project=project, user=self.person['employee'], is_active=True)
        return OffboardingRecord.objects.create(user=self.person['employee'], employee_name='Employee Person',
            employee_email='employee@example.test', position='Piping Engineer', department='Engineering', exit_reason='resignation',
            exit_reason_detail='PRIVATE REASON', notes='PRIVATE NOTE', last_working_day=date.today() + timedelta(days=30),
            target_completion_date=date.today() + timedelta(days=30), project_manager_approval_status='pending')

    def test_staff_exit_shows_the_project_manager_only_what_is_needed(self):
        record = self.exit_case()
        review = self.call('manager', 'get', f'/onboarding/offboarding/{record.pk}/exit-review/')
        self.assertEqual(review.status_code, 200, review.data)
        self.assertTrue(review.data['can_project_manager_decide'])
        self.assertNotIn('PRIVATE', str(review.data) + str(self.queue('manager')))
        self.assertEqual(self.call('other', 'get', f'/onboarding/offboarding/{record.pk}/exit-review/').status_code, 403)
        self.assertEqual(self.call('manager', 'get', f'/onboarding/offboarding/{record.pk}/').status_code, 403)
        decided = self.assert_assigned_only(record, 'exit')
        self.assertNotIn('PRIVATE', str(decided.data))

    def test_helpdesk_requests_are_never_decided_by_assignment_alone(self):
        self.started(EmployeeServiceRequest, 'hr_helpdesk_request_v1', 'hr.hr_helpdesk_request', request_type='hr_helpdesk',
                     title='Private matter', description='Confidential')
        self.assertEqual(self.queue('manager'), [])

    def test_hr_staff_keep_the_registers(self):
        for path in ('/hr/employees/', '/payroll-engine/payslips/', '/onboarding/offboarding/', '/payroll/leave-requests/'):
            with self.subTest(path=path):
                self.assertEqual(self.call('hr', 'get', path).status_code, 200)

    # ── Managing the role itself ─────────────────────────────────────────────

    def user_path(self, who):
        return f"/rbac/users/{self.person[who].rbac_profile.pk}/"

    def has_role(self, who, role):
        return UserRole.objects.filter(user_profile=self.person[who].rbac_profile, role=role).exists()

    def test_editing_a_person_cannot_change_roles_or_password(self):
        super_role, _ = Role.objects.get_or_create(code='super_admin', defaults={'name': 'Super Administrator', 'level': 1})
        for data in ({'role_ids': [str(super_role.pk)]}, {'role_ids': [str(self.hr_role.pk)]}, {'password': 'Another-pass-1'}):
            for target in ('holder', 'other'):
                with self.subTest(data=list(data), target=target):
                    self.assertEqual(self.call('holder', 'patch', self.user_path(target), data).status_code, 403)
        self.assertFalse(self.has_role('holder', super_role))
        same = {'role_ids': [str(self.default.pk)], 'phone': '+971500000000'}
        response = self.call('hr', 'patch', self.user_path('other'), same)
        self.assertEqual(response.status_code, 200, response.data)

    def test_giving_the_hr_role_outside_hr_needs_a_super_admin_and_a_confirmation(self):
        admin, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Admin', 'level': 2})
        self.grant(admin, 'user_mgmt')
        UserRole.objects.create(user_profile=self.person['other'].rbac_profile, role=admin)
        path, data = f"{self.user_path('manager')}assign_role/", {'role_id': str(self.hr_role.pk), 'is_primary': False}
        self.assertEqual(self.call('other', 'post', path, data).status_code, 403)
        asked = self.call('boss', 'post', path, data)
        self.assertEqual((asked.status_code, asked.data['code']), (409, 'confirm_sensitive_role'))
        self.assertFalse(self.has_role('manager', self.hr_role))
        self.assertEqual(self.call('boss', 'post', path, {**data, 'confirm_sensitive': True}).status_code, 200)
        self.assertTrue(self.has_role('manager', self.hr_role))

    def test_holder_review_is_for_super_admins_and_names_people_outside_hr(self):
        path = f'/rbac/roles/{self.hr_role.pk}/holder-review/'
        self.assertEqual(self.call('holder', 'get', path).status_code, 403)
        rows = {row['user_id']: row['category'] for row in self.call('boss', 'get', path).data['results']}
        self.assertEqual(rows, {self.person['holder'].pk: 'not_hr', self.person['hr'].pk: 'hr'})

    def test_removal_preview_changes_nothing_and_apply_keeps_waiting_decisions(self):
        EmployeeMaster.objects.filter(pk=self.employee.pk).update(manager=EmployeeMaster.objects.get(user=self.person['holder']))
        pk, holder = self.leave(), self.person['holder'].pk
        out = StringIO()
        call_command('review_hr_role_holders', remove=[holder], stdout=out)
        self.assertIn('keeps 1 waiting decision', out.getvalue())
        self.assertTrue(self.has_role('holder', self.hr_role))
        with self.assertRaises(CommandError):
            call_command('review_hr_role_holders', remove=[self.person['hr'].pk], apply=True, stdout=StringIO())
        self.assertTrue(self.has_role('hr', self.hr_role))
        call_command('review_hr_role_holders', remove=[holder], apply=True, stdout=StringIO())
        self.assertFalse(self.has_role('holder', self.hr_role))
        self.assertEqual(self.call('holder', 'get', '/hr/employees/').status_code, 403)
        self.assertEqual(self.call('holder', 'post', f'/payroll/leave-requests/{pk}/rm-approve/', {}).status_code, 200)
