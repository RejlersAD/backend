from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster
from apps.rbac.models import Module, Organization, Role, RoleModule, UserProfile, UserRole


User = get_user_model()
TEST_MIDDLEWARE = [
    middleware for middleware in settings.MIDDLEWARE
    if middleware not in {
        'apps.activity.tracker.ActivityMiddleware',
        'apps.usage_tracking.middleware.UsageTrackingMiddleware',
        'apps.core.middleware.ApiUsageLoggingMiddleware',
    }
]


@override_settings(MIDDLEWARE=TEST_MIDDLEWARE)
class WorkforceSummaryAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.organization = Organization.objects.create(name='RAD Test', code='RAD-TEST')
        self.employee_user = User.objects.create_user(
            username='employee.summary', email='employee.summary@example.com'
        )
        self.employee = EmployeeMaster.objects.create(
            user=self.employee_user,
            employee_number='EMP-SUMMARY',
            employee_code='SUMMARY',
            emp_code='SUMMARY',
            email=self.employee_user.email,
            first_name='Employee',
            last_name='Summary',
            department='Engineering',
            designation='Engineer',
            join_date=date(2026, 1, 1),
            exit_date=date(2026, 12, 31),
        )

    def test_hr_management_module_can_read_lightweight_summary(self):
        hr_user = User.objects.create_user(username='hr.viewer', email='hr.viewer@example.com')
        profile = UserProfile.objects.create(user=hr_user, organization=self.organization)
        module, _ = Module.objects.get_or_create(
            code='hr_management',
            defaults={'name': 'Human Resources Test'},
        )
        role, _ = Role.objects.get_or_create(
            code='hr_viewer_test',
            defaults={'name': 'HR Viewer Test'},
        )
        RoleModule.objects.create(role=role, module=module, granted_by=hr_user)
        UserRole.objects.create(user_profile=profile, role=role, assigned_by=hr_user)
        self.client.force_authenticate(hr_user)

        response = self.client.get('/api/v1/hr/employees/workforce-summary/')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 1)
        row = response.data['results'][0]
        self.assertEqual(row['employee_number'], 'EMP-SUMMARY')
        self.assertEqual(row['department'], 'Engineering')
        self.assertEqual(row['join_date'], date(2026, 1, 1))
        self.assertEqual(row['exit_date'], date(2026, 12, 31))
        self.assertIs(row['on_payroll'], False)
        self.assertNotIn('payroll_enabled', row)
        self.assertNotIn('bank_account_number', row)
        self.assertNotIn('current_base_salary', row)

    def test_user_without_hr_management_is_denied(self):
        outsider = User.objects.create_user(username='outsider.summary', email='outsider@example.com')
        self.client.force_authenticate(outsider)

        response = self.client.get('/api/v1/hr/employees/workforce-summary/')

        self.assertEqual(response.status_code, 403)

    def test_on_payroll_matches_the_payroll_page_not_the_login(self):
        from apps.payroll_engine.models import PayrollEmployee

        # Has a working login, but payroll is not switched on.
        UserProfile.objects.create(user=self.employee_user, organization=self.organization, status='active')
        # Paid, but has no login.
        EmployeeMaster.objects.create(
            employee_number='EMP-PAID', employee_code='PAID', emp_code='PAID', email='paid@example.com',
            first_name='Paid', last_name='Person', department='Engineering', designation='Engineer',
            join_date=date(2026, 1, 1), payroll_enabled=True,
        )
        admin = User.objects.create_superuser(username='summary.admin', email='summary.admin@example.com', password=None)
        self.client.force_authenticate(admin)

        response = self.client.get('/api/v1/hr/employees/workforce-summary/')

        self.assertEqual(response.status_code, 200, response.data)
        on_payroll = [row['employee_number'] for row in response.data['results'] if row['on_payroll']]
        self.assertEqual(on_payroll, ['EMP-PAID'])
        self.assertEqual(len(on_payroll), PayrollEmployee.objects.filter(is_active=True).count())
