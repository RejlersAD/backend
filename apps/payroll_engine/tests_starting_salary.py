"""From Add employee to the last payslip: one salary, entered once. Every person is made up."""
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import include, path
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster
from apps.onboarding.models import OnboardingRecord
from apps.rbac.models import AuditLog, Module, Permission, Role, RoleModule, RolePermission
from apps.rbac.module_actions import ensure_module_actions
from apps.rbac.route_guard import secure_module_endpoints

from .models import CompensationRecord, PayrollAdjustment, PayrollRun, Payslip
from .services.run_generator import generate_monthly_run
from .tests_pay_options import API, PayOptionTestCase

urlpatterns = [path('api/v1/payroll-engine/', include('apps.payroll_engine.urls')),
               path('api/v1/onboarding/', include('apps.onboarding.urls'))]
secure_module_endpoints(urlpatterns)
CREATE = '/api/v1/onboarding/onboarding/create_employee/'
SALARY = {'basic': '2300', 'housing': '1000', 'transport': '200', 'home_leave': '100', 'payment_mode': 'WPS'}


@override_settings(ROOT_URLCONF=__name__)
class StartingSalaryTests(PayOptionTestCase):
    """2099: November has 21 working days and 16 Nov is a Monday; December has 23."""

    def setUp(self):
        super().setUp()
        self.recruiter = self.login('recruiter', 'recruiter')
        Role.objects.get(code='recruiter').rolemodule_set.filter(module__code='payroll').delete()
        module, _ = Module.objects.get_or_create(code='hr_onboarding', defaults={'name': 'Onboarding', 'is_active': True})
        ensure_module_actions(Module, Permission, module_ids=[module.pk])
        for code in ('hr_manager', 'recruiter'):
            role = Role.objects.get(code=code)
            RoleModule.objects.get_or_create(role=role, module=module)
            for permission in module.permissions.all():
                RolePermission.objects.get_or_create(role=role, permission=permission)

    def create(self, joining='2099-11-16', client=None, salary=SALARY, **extra):
        return (client or self.hr).post(CREATE, {
            'first_name': 'Sample', 'surname': 'Joiner', 'email': 'sample.joiner@rejlers.ae',
            'mobile_phone': '+971557654321', 'joining_date': joining, 'branch': 'RAD', 'division': 'Engineering',
            'job_title_uae': 'Engineer', **({'starting_salary': salary} if salary else {}), **extra}, format='json')

    def new(self, **kwargs):
        response = self.create(**kwargs)
        self.assertEqual(response.status_code, 201, response.data)
        self.user_id = response.data['user_id']
        return EmployeeMaster.objects.get(user_id=self.user_id)

    def url(self):
        return f'{API}starting-salary/{self.user_id}/'

    def month(self, month, overwrite=False):
        return generate_monthly_run(2099, month, overwrite=overwrite,
                                    attendance_snapshot={'year': 2099, 'month': month, 'employees': []})

    def review(self, run):
        response = self.hr.get(f'{API}runs/{run.pk}/joiners-leavers/')
        self.assertEqual(response.status_code, 200, response.content)
        return response.data['rows']

    def add(self, run, **data):
        response = self.hr.post(f'{API}runs/{run.pk}/joiners-leavers/', data, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.data['rows']

    def close(self, run):
        PayrollRun.objects.filter(pk=run.pk).update(status='released')

    def test_salary_from_onboarding_reaches_every_payslip_until_the_exit(self):
        person = self.new()
        self.assertTrue(person.payroll_enabled)
        self.assertEqual((person.payroll_basic, person.payroll_housing, person.payroll_payment_mode), (D('2300'), D('1000'), 'WPS'))
        self.assertEqual(CompensationRecord.objects.get().reason, 'Starting salary entered in Onboarding')
        number = person.employee_number
        # Before the joining month there is no payslip; in it, only the days worked are paid.
        self.assertFalse(self.month(10).payslips.exists())
        november = self.month(11)
        row, = self.review(november)
        self.assertEqual((row['kind'], row['state'], row['amount']), ('part-month', 'unsent', '1714.29'))  # 10 of 21 days
        self.add(november, employee_nos=[number])
        self.assertEqual(november.payslips.get().net_payable, D('1885.71'))
        self.close(november)
        # The last working day is 15 December: 12 of 23 working days are not worked.
        EmployeeMaster.objects.filter(pk=person.pk).update(exit_date=date(2099, 12, 15))
        december = self.month(12)
        row, = self.review(december)  # and nothing is missed from November
        self.assertEqual((row['kind'], row['amount']), ('part-month', '1878.26'))
        self.add(december, employee_nos=[number])
        self.assertEqual(december.payslips.get().net_payable, D('1721.74'))

    def test_joining_after_approval_pays_the_missed_days_once(self):
        self.person('OLD')
        self.close(self.month(11))
        number = self.new().employee_number
        shown = self.hr.get(self.url()).data['first_pay']
        self.assertEqual(shown, {'month': '2099-12', 'missed': ['2099-11']})
        december = self.month(12)
        row, = self.review(december)
        self.assertEqual((row['kind'], row['state'], row['amount']), ('missed-pay', 'unsent', '1885.71'))  # 11 of 21 days
        self.assertIn('11 of 21 working days', row['calculation'])
        for _ in range(2):  # a second click adds nothing
            row, = self.add(december, missed_pay_nos=[number])
            self.assertEqual(row['state'], 'done')
        self.assertEqual(PayrollAdjustment.objects.get().kind, 'earning')
        self.assertEqual(december.payslips.get(employee__employee_number=number).net_payable, D('5485.71'))
        self.close(december)
        january = generate_monthly_run(2100, 1, attendance_snapshot={'year': 2100, 'month': 1, 'employees': []})
        self.assertEqual(self.review(january), [])

    def test_a_month_that_was_never_run_or_is_still_a_draft_is_not_counted(self):
        self.month(10)
        self.new(joining='2099-10-15')
        self.assertEqual([r['kind'] for r in self.review(self.month(12))], [])

    def test_a_draft_built_before_the_salary_asks_for_a_rebuild(self):
        self.person('OLD')
        run = self.month(11)
        number = self.new(joining='2099-11-02').employee_number
        self.assertIn('Rebuild it', self.hr.get(self.url()).data['notes'][0])
        row, = self.review(run)
        self.assertEqual((row['employee_no'], row['state']), (number, 'not_on_draft'))
        self.assertEqual(self.add(run, rebuild=True), [])
        self.assertEqual(run.payslips.get(employee__employee_number=number).net_payable, D('3600'))
        self.assertEqual(self.hr.get(self.url()).data['notes'], [])

    def test_joiner_without_a_salary_is_still_asked_the_month_after(self):
        self.new(salary=None)
        self.assertEqual([r['state'] for r in self.review(self.month(12))], ['not_on_payroll'])

    def test_salary_can_be_entered_later_and_corrected_until_paid(self):
        person = self.new(salary=None)
        self.assertFalse(person.payroll_enabled)
        empty = self.hr.get(self.url()).data
        self.assertEqual((empty['on_payroll'], empty['total'], empty['can_edit']), (False, '0.00', True))
        self.assertEqual(self.hr.post(self.url(), SALARY, format='json').data['total'], '3600.00')
        self.assertEqual(self.hr.post(self.url(), {**SALARY, 'basic': '2400'}, format='json').data['total'], '3700.00')
        self.close(self.month(11))
        locked = self.hr.post(self.url(), SALARY, format='json')
        self.assertEqual(locked.status_code, 400)
        self.assertIn('Compensation', locked.data['detail'])
        log = AuditLog.objects.filter(resource_repr__startswith='Starting salary')
        self.assertEqual(log.count(), 2)
        self.assertNotIn('2400', str(list(log.values('metadata', 'changes'))))

    def test_only_people_who_can_open_payroll_see_or_enter_it(self):
        self.new()
        finance = self.login('finance', 'finance')
        self.assertEqual(finance.get(self.url()).data['can_edit'], False)
        self.assertEqual(finance.post(self.url(), SALARY, format='json').status_code, 403)
        for path_ in (self.url(), f'{API}starting-salary/'):
            self.assertEqual(self.recruiter.get(path_).status_code, 403)
        self.assertEqual(self.recruiter.post(self.url(), SALARY, format='json').status_code, 403)
        refused = self.create(client=self.recruiter, email='other.person@rejlers.ae')
        self.assertEqual(refused.status_code, 403)
        self.assertFalse(get_user_model().objects.filter(email='other.person@rejlers.ae').exists())
        self.assertEqual(self.create(client=self.recruiter, salary=None, email='other.person@rejlers.ae').status_code, 201)
        case = OnboardingRecord.objects.first()
        self.assertNotIn('2300', str(self.recruiter.get(f'/api/v1/onboarding/onboarding/{case.pk}/').data))

    def test_nobody_enters_their_own_salary(self):
        me = get_user_model().objects.get(username='hr')
        self.person('ME', user=me)
        self.assertEqual(self.hr.post(f'{API}starting-salary/{me.pk}/', SALARY, format='json').status_code, 400)

    def test_wrong_amounts_and_other_payrolls_create_nobody(self):
        before = get_user_model().objects.count()
        for salary in ({'basic': '0'}, {'basic': 'x'}, {'basic': '-5'}, {'basic': '1.234'}, {'basic': 'NaN'},
                       {'basic': '1e999'}, {**SALARY, 'payment_mode': 'gold'}, '[1]', '{bad'):
            self.assertEqual(self.create(salary=salary).status_code, 400, salary)
        self.assertIn('salary_basic', self.create(salary={'basic': '0'}).data['errors'])
        self.assertIn('starting_salary', self.create(branch='RIN').data['errors'])
        self.assertIn('starting_salary', self.create(business_unit='EDC').data['errors'])
        self.assertEqual(get_user_model().objects.count(), before)

    def test_a_person_already_paid_is_not_dropped_by_a_wrong_joining_date(self):
        person = self.person('PAID')
        self.close(self.month(11))
        EmployeeMaster.objects.filter(pk=person.pk).update(join_date=date(2100, 5, 1))
        self.assertTrue(self.month(12).payslips.filter(employee_id=person.pk).exists())
