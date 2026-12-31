"""Career Profile > Leave Rejlers, through every offboarding stage to a closed account."""
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path
from rest_framework.test import APIClient

from apps.core.project_models import Project, ProjectMember
from apps.hr_core.assigned_approvals import _exit_hr_rows
from apps.hr_core.models import EmployeeMaster
from apps.notifications.delivery import approval_assignment_issue
from apps.notifications.models import Notification
from apps.onboarding.models import OffboardingRecord
from apps.onboarding.views import OFFBOARDING_CHECKLIST_TEMPLATES
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.module_actions import ensure_module_actions
from apps.rbac.route_guard import secure_module_endpoints

urlpatterns = [path('api/v1/onboarding/', include('apps.onboarding.urls'))]
secure_module_endpoints(urlpatterns)
BASE = '/api/v1/onboarding/'


@override_settings(ROOT_URLCONF=__name__)
class OwnExitFlowTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Own exit', code='own-exit')
        self.module, _ = Module.objects.get_or_create(code='hr_onboarding', defaults={'name': 'Employee Lifecycle'})
        ensure_module_actions(Module, Permission, module_ids=[self.module.pk])
        self.sent = []
        patcher = patch('apps.notifications.services.NotificationService.create_notification',
                        side_effect=lambda **kwargs: self.sent.append(kwargs))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.employee = self.person('leaver', 'employee', grant=False)
        self.other = self.person('other', 'employee', grant=False)
        self.hr = self.person('hr', 'hr_admin')
        self.ict = self.person('ict', 'ict_admin')
        self.sent.clear()

    def person(self, name, role_code, grant=True):
        user = get_user_model().objects.create_user(name, email=f'{name}@example.test')
        profile = UserProfile.objects.create(user=user, organization=self.org, status='active')
        role, _ = Role.objects.get_or_create(code=role_code, defaults={'name': role_code, 'level': 4})
        UserRole.objects.create(user_profile=profile, role=role)
        if grant:
            RoleModule.objects.get_or_create(role=role, module=self.module)
            for permission in self.module.permissions.filter(action__in=('read', 'create', 'update', 'approve')):
                RolePermission.objects.get_or_create(role=role, permission=permission)
        EmployeeMaster.objects.create(
            user=user, first_name=name.title(), last_name='Person', email=user.email, employee_number=name,
            employee_code=name, emp_code=name, designation='Engineer', department='Piping', join_date=date(2021, 1, 1))
        return user

    def call(self, user, method, url, data=None):
        client = APIClient()
        client.force_authenticate(get_user_model().objects.get(pk=user.pk))
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(client, method)(f'{BASE}{url}', data, format='json')

    def submit(self, actor, subject=None, **extra):
        subject = subject or actor
        last_day = date.today() + timedelta(days=30)
        return self.call(actor, 'post', 'offboarding/', {
            'user': subject.pk, 'employee_name': 'Typed Name', 'employee_email': subject.email,
            'employee_id': 'typed', 'position': 'Typed', 'department': 'Typed', 'branch': 'RAD',
            'exit_reason': 'resignation', 'last_working_day': str(last_day),
            'target_completion_date': str(last_day), **extra})

    def run_stages(self, record_id):
        for stage in OFFBOARDING_CHECKLIST_TEMPLATES:
            started = self.call(self.hr, 'post', f'offboarding/{record_id}/start-checklist-stage/', {'stage': stage})
            self.assertEqual(started.status_code, 200, started.data)
            actor = self.ict if stage == 'access_revocation' else self.hr
            for item in started.data['checklist_items']:
                if item['stage'] == stage:
                    done = self.call(actor, 'patch', f"checklist/{item['id']}/", {'completed': True})
                    self.assertEqual(done.status_code, 200, done.data)

    def recipients(self, event):
        return {row['recipient'].username for row in self.sent if row.get('metadata', {}).get('event') == event}

    def test_ordinary_employee_exit_runs_to_a_closed_account(self):
        own = self.call(self.employee, 'get', 'offboarding/my-exit/')
        self.assertEqual(own.status_code, 200, own.data)
        self.assertEqual(own.data['employee']['user_id'], self.employee.pk)
        self.assertIsNone(own.data['active'])

        response = self.submit(self.employee, hr_approver=self.other.pk, hr_approver_note='approved')
        self.assertEqual(response.status_code, 201, response.data)
        record = OffboardingRecord.objects.get(pk=response.data['id'])
        self.assertEqual((record.employee_name, record.position), ('Leaver Person', 'Engineer'))
        self.assertIsNone(record.hr_approver)
        self.assertIsNone(record.hr_approver_note)
        self.assertEqual(self.recipients('employee_exit_submitted'), {'hr'})
        self.assertEqual(self.call(self.employee, 'get', 'offboarding/my-exit/').data['active']['id'], record.pk)
        listed = self.call(self.hr, 'get', 'offboarding/').data
        self.assertIn(record.pk, [row['id'] for row in (listed['results'] if isinstance(listed, dict) else listed)])
        self.assertEqual(self.submit(self.employee).status_code, 400)

        self.run_stages(record.pk)
        record.refresh_from_db()
        self.employee.refresh_from_db()
        master = EmployeeMaster.objects.get(user=self.employee)
        self.assertEqual(record.status, 'completed')
        self.assertFalse(self.employee.is_active)
        self.assertEqual((master.employment_status, master.exit_date), ('exited', record.last_working_day))

    def test_employee_reaches_nothing_but_their_own_exit(self):
        self.assertEqual(self.submit(self.employee, self.other).status_code, 403)
        record = OffboardingRecord.objects.get(pk=self.submit(self.other).data['id'])
        for method, url, data in (
            ('get', 'offboarding/', None), ('get', 'offboarding/active-employees/', None),
            ('get', f'offboarding/{record.pk}/', None), ('patch', f'offboarding/{record.pk}/', {'user': self.employee.pk}),
            ('delete', f'offboarding/{record.pk}/', None), ('get', 'checklist/', None),
            ('post', f'offboarding/{record.pk}/hr-approval-decision/', {'decision': 'approved'}),
        ):
            self.assertEqual(self.call(self.employee, method, url, data).status_code, 403, (method, url))
        # Typing a colleague's address must not reveal that they are leaving.
        self.assertEqual(self.submit(self.employee, employee_email=self.other.email).status_code, 201)

    def test_hr_coordinator_then_approver_release_the_stages(self):
        approver = self.person('approver', 'employee', grant=False)
        response = self.submit(self.hr, self.employee, hr_coordinator=self.other.pk, hr_approver=approver.pk)
        self.assertEqual(response.status_code, 201, response.data)
        record_id = response.data['id']
        self.assertEqual(self.recipients('exit_hr_approval_requested'), {'other'})
        url = f'offboarding/{record_id}/hr-approval-decision/'
        for early in (approver, self.hr, self.employee):
            self.assertEqual(self.call(early, 'post', url, {'decision': 'approved'}).status_code, 403)
        self.assertEqual([row['approval_stage'] for row in _exit_hr_rows(self.other)], ['HR Coordinator'])
        self.assertEqual(list(_exit_hr_rows(approver)), [])
        first = self.call(self.other, 'post', url, {'decision': 'approved'})
        self.assertEqual((first.status_code, first.data['workflow_status']), (200, 'hr_approver_pending'))
        self.assertEqual(self.recipients('exit_hr_approval_requested'), {'other', 'approver'})
        self.assertEqual(self.call(self.other, 'post', url, {'decision': 'approved'}).status_code, 403)
        last = self.call(approver, 'post', url, {'decision': 'approved'})
        self.assertEqual(last.data['workflow_status'], 'approved')
        self.run_stages(record_id)
        self.assertEqual(OffboardingRecord.objects.get(pk=record_id).status, 'completed')

    def test_hr_rejection_closes_the_case_and_keeps_the_account(self):
        record_id = self.submit(self.hr, self.employee, hr_approver=self.other.pk).data['id']
        response = self.call(self.other, 'post', f'offboarding/{record_id}/hr-approval-decision/',
                             {'decision': 'rejected', 'note': 'Withdrawn'})
        self.assertEqual(response.status_code, 200, response.data)
        record = OffboardingRecord.objects.get(pk=record_id)
        self.assertEqual((record.status, record.rejection_reason, record.hr_approver_approval_status),
                         ('rejected', 'Withdrawn', 'rejected'))
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.is_active)

    def test_leaver_cannot_be_their_own_approver(self):
        self.assertEqual(self.submit(self.hr, self.employee, hr_approver=self.employee.pk).status_code, 400)
        self.assertFalse(OffboardingRecord.objects.exists())

    def test_project_manager_decides_before_hr(self):
        manager = self.person('manager', 'project_manager', grant=False)
        project = Project.objects.create(name='Project', code='EXIT-1', status='active', owner=manager)
        ProjectMember.objects.create(project=project, user=self.employee, role='engineer')
        record_id = self.submit(self.hr, self.employee, hr_approver=self.other.pk).data['id']
        hr_url = f'offboarding/{record_id}/hr-approval-decision/'
        self.assertEqual(self.recipients('exit_hr_approval_requested'), set())
        self.assertEqual(self.call(self.other, 'post', hr_url, {'decision': 'approved'}).status_code, 403)
        decided = self.call(manager, 'post', f'offboarding/{record_id}/project-manager-decision/', {'decision': 'approved'})
        self.assertEqual(decided.status_code, 200, decided.data)
        self.assertEqual(OffboardingRecord.objects.get(pk=record_id).approval_workflow_status, 'hr_approver_pending')
        self.assertEqual(self.recipients('exit_hr_approval_requested'), {'other'})
        self.assertEqual(self.call(self.other, 'post', hr_url, {'decision': 'approved'}).status_code, 200)

    def test_request_notice_is_current_only_until_decided(self):
        record_id = self.submit(self.hr, self.employee, hr_approver=self.other.pk).data['id']
        sent = next(row for row in self.sent if row.get('metadata', {}).get('event') == 'exit_hr_approval_requested')
        notice = Notification(recipient=self.other, title=sent['title'], message=sent['message'], metadata=sent['metadata'])
        self.assertEqual(approval_assignment_issue(notice), '')
        self.call(self.other, 'post', f'offboarding/{record_id}/hr-approval-decision/', {'decision': 'approved'})
        self.assertEqual(approval_assignment_issue(notice), 'approval_no_longer_assigned')

    # ── The last working day on the HR record, which Payroll reads ──
    def master(self):
        return EmployeeMaster.objects.get(user=self.employee)

    def test_payroll_sees_the_last_day_when_an_exit_is_recorded_or_changed(self):
        for actor in (self.employee, self.hr):
            record = OffboardingRecord.objects.get(pk=self.submit(actor, self.employee).data['id'])
            self.assertEqual(self.master().exit_date, record.last_working_day)
            new_day = record.last_working_day + timedelta(days=7)
            changed = self.call(self.hr, 'patch', f'offboarding/{record.pk}/', {'last_working_day': str(new_day)})
            self.assertEqual(changed.status_code, 200, changed.data)
            self.assertEqual((self.master().exit_date, self.master().employment_status), (new_day, 'active'))
            record.delete()

    def test_a_withdrawn_exit_takes_its_date_back(self):
        from apps.onboarding.separation import sync_exit_date
        record = OffboardingRecord.objects.get(pk=self.submit(self.employee).data['id'])
        EmployeeMaster.objects.filter(user=self.employee).update(employment_status='notice_period')
        sync_exit_date(record, withdrawn=True)
        self.assertEqual((self.master().exit_date, self.master().employment_status), (None, 'active'))

    def test_rejected_by_the_hr_approver_clears_the_date(self):
        response = self.submit(self.hr, self.employee, hr_approver=self.other.pk)
        with patch('apps.onboarding.views.pending_exit_hr_approval',
                   side_effect=lambda record, user: record.exit_approvals.filter(status='pending').first()):
            decided = self.call(self.hr, 'post', f"offboarding/{response.data['id']}/hr-approval-decision/",
                                {'decision': 'rejected', 'note': 'Staying'})
        self.assertEqual(decided.status_code, 200, decided.data)
        self.assertIsNone(self.master().exit_date)

    def test_deleting_an_open_exit_clears_the_date(self):
        response = self.submit(self.employee)
        role = Role.objects.get(code='hr_admin')
        for permission in self.module.permissions.filter(action='delete'):
            RolePermission.objects.get_or_create(role=role, permission=permission)
        with patch('apps.onboarding.views.lifecycle_case_delete_allowed', return_value=True):
            deleted = self.call(self.hr, 'delete', f"offboarding/{response.data['id']}/")
        self.assertEqual(deleted.status_code, 204, getattr(deleted, 'data', ''))
        self.assertIsNone(self.master().exit_date)

    def test_someone_who_left_or_whose_date_hr_changed_is_not_touched(self):
        from apps.onboarding.separation import sync_exit_date
        record = OffboardingRecord.objects.get(pk=self.submit(self.employee).data['id'])
        EmployeeMaster.objects.filter(user=self.employee).update(employment_status='exited')
        sync_exit_date(record, withdrawn=True)
        self.assertEqual(self.master().exit_date, record.last_working_day)
        other_day = date.today() + timedelta(days=90)
        EmployeeMaster.objects.filter(user=self.employee).update(employment_status='active', exit_date=other_day)
        sync_exit_date(record, withdrawn=True)
        self.assertEqual(self.master().exit_date, other_day)
