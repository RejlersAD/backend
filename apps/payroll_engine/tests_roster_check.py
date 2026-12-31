"""People to check: payroll against User Management. Every person here is made up."""
from datetime import date

from django.contrib.auth import get_user_model

from apps.hr_core.models import EmployeeMaster
from apps.hr_core.services import EmployeeService
from apps.rbac.models import UserProfile

from .models import PayrollAdjustment, PayrollRun
from .test_support import active_profile
from .tests_pay_options import API, PayOptionTestCase

URL = f'{API}roster-check/'


class RosterCheckTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.login('boss', 'super_admin')
        # The two sign-ins above have no HR record; keep them out of the lists below.
        UserProfile.objects.update(location='India')

    def account(self, name, first='Sample', last=None):
        user = get_user_model().objects.create_user(username=name, email=f'{name}@example.test', first_name=first,
                                                    last_name=last or name)
        profile = active_profile(user)
        UserProfile.objects.filter(pk=profile.pk).update(status='active')
        return user

    def staff(self, code, on=True, **extra):
        person = self.person(code, user=self.account(code), **extra)
        EmployeeMaster.objects.filter(pk=person.pk).update(payroll_enabled=on)
        person.refresh_from_db()
        return person

    def view(self, client=None):
        response = (client or self.hr).get(URL)
        self.assertEqual(response.status_code, 200, response.content)
        return response.data

    def codes(self, group):
        return [row['employee_no'] for row in self.view()['groups'][group]]

    def act(self, person, action, client=None, **extra):
        return (client or self.admin).post(f'{URL}{person.pk}/', {'action': action, **extra}, format='json')

    def test_people_on_both_sides_are_not_listed(self):
        self.staff('OK')
        data = self.view()
        self.assertEqual((sum(map(len, data['groups'].values())), data['on_payroll'], data['aligned']), (0, 1, 1))

    def test_new_account_appears_and_goes_once_on_payroll(self):
        person = self.staff('NEW', on=False, employment_status='probation')
        self.staff('RIN', on=False, office='5960 RIN')
        self.staff('EDC', on=False, business_unit='EDC')
        self.assertEqual(self.codes('joining'), ['NEW'])
        EmployeeMaster.objects.filter(pk=person.pk).update(payroll_enabled=True)
        self.assertEqual(self.codes('joining'), [])

    def test_disabling_an_account_shows_at_once_and_pay_is_untouched(self):
        person = self.staff('OUT')
        profile = UserProfile.objects.get(user=person.user)
        profile.user.is_active = False
        profile.user.save()
        profile.status = 'inactive'
        profile.save()
        EmployeeService.sync_from_rbac_profile(profile, {'status'})
        rows = self.view()['groups']['leaving']
        self.assertEqual([(r['employee_no'], r['situation'], r['account']) for r in rows], [('OUT', 'suspended', 'disabled')])
        person.refresh_from_db()
        self.assertTrue(person.payroll_enabled)

    def test_stopping_pay_warns_until_the_last_month_is_approved(self):
        person = self.staff('OUT', employment_status='exited', left=date(2099, 12, 10))
        PayrollAdjustment.objects.create(employee_id=person.pk, target_year=2099, target_month=12, kind='earning',
                                         component_code='bonus', label='x', amount=1)
        self.assertTrue(self.view()['groups']['leaving'][0]['final_pay_open'])
        refused = self.act(person, 'stop')
        self.assertEqual((refused.status_code, refused.data['code']), (409, 'confirm'))
        self.assertIn('December 2099', refused.data['error'])
        self.assertIn('1 pay item', refused.data['error'])
        person.refresh_from_db()
        self.assertTrue(person.payroll_enabled)
        PayrollAdjustment.objects.all().delete()
        self.build()
        PayrollRun.objects.update(status='released')
        self.assertEqual(self.act(person, 'stop').status_code, 200)
        person.refresh_from_db()
        self.assertFalse(person.payroll_enabled)
        self.assertEqual(self.view()['groups']['leaving'], [])

    def test_stop_can_be_confirmed(self):
        person = self.staff('OUT', employment_status='suspended')
        self.assertEqual(self.act(person, 'stop').data['code'], 'confirm')  # no last working day
        self.assertEqual(self.act(person, 'stop', confirm=True).status_code, 200)

    def test_a_decision_lasts_only_while_nothing_changes(self):
        person = self.staff('SUS', employment_status='suspended', payroll_notes='Own note')
        self.assertEqual(self.act(person, 'keep').status_code, 400)  # needs a reason
        self.assertEqual(self.act(person, 'keep', reason='On paid\nleave').status_code, 200)
        data = self.view()
        self.assertEqual((data['groups']['leaving'], len(data['decided'])), ([], 1))
        self.assertIn('On paid leave', data['decided'][0]['reason'])
        EmployeeMaster.objects.filter(pk=person.pk).update(employment_status='exited')
        self.assertEqual(self.codes('leaving'), ['SUS'])
        EmployeeMaster.objects.filter(pk=person.pk).update(employment_status='suspended')
        self.assertEqual(self.act(person, 'undo').status_code, 200)
        person.refresh_from_db()
        self.assertEqual((self.codes('leaving'), person.payroll_notes), (['SUS'], 'Own note'))

    def test_contractor_can_be_left_out(self):
        person = self.staff('CON', on=False)
        self.assertEqual(self.act(person, 'keep', reason='x').status_code, 409)  # wrong action for this person
        self.assertEqual(self.act(person, 'leave_out', reason='Contractor').status_code, 200)
        self.assertEqual((self.codes('joining'), len(self.view()['decided'])), ([], 1))

    def test_possible_double_payment_comes_first(self):
        lone = self.person('LONE')
        twin = self.person('TWIN')
        EmployeeMaster.objects.filter(pk=twin.pk).update(payroll_full_name='Mary Made Up')
        other = self.person('REAL', user=self.account('mary', 'Mary', 'Made'))
        get_user_model().objects.filter(username='mary').update(first_name='Mary', last_name='Made')
        rows = self.view()['groups']['no_account']
        self.assertEqual([r['employee_no'] for r in rows], ['TWIN', 'LONE'])
        self.assertTrue(rows[0]['match']['on_payroll'])
        self.assertIsNone(rows[1]['match'])
        self.assertTrue(lone.payroll_enabled and other.payroll_enabled)

    def test_account_without_hr_record(self):
        self.account('ghost')
        self.assertEqual(len(self.view()['groups']['no_hr_record']), 1)

    def test_rights(self):
        person = self.staff('SUS', employment_status='suspended')
        self.assertEqual(self.login('nobody').get(URL).status_code, 403)
        self.assertFalse(self.view()['can_decide'])
        self.assertTrue(self.view(self.admin)['can_decide'])
        self.assertEqual(self.act(person, 'stop', client=self.hr, confirm=True).status_code, 403)
        self.assertNotIn('basic', str(self.view()['groups']))

    def test_adding_from_the_list_puts_the_person_in_the_next_payroll(self):
        person = self.staff('NEW', on=False, payroll_basic='0')
        saved = self.admin.patch(f'{API}employees/{person.pk}/', {'is_active': True, 'basic': '5000', 'hours': '176'}, format='json')
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(self.codes('joining'), [])
        self.assertEqual(str(self.build().payslips.get().net_payable), '5000.00')

    def test_a_recorded_exit_is_listed_before_its_case_is_completed(self):
        person = self.staff('GOING', left=date(2099, 12, 10))
        rows = self.view()['groups']['leaving']
        self.assertEqual([(r['employee_no'], r['situation'], r['last_working_day']) for r in rows],
                         [('GOING', 'notice', date(2099, 12, 10))])
        EmployeeMaster.objects.filter(pk=person.pk).update(exit_date=None)
        self.assertEqual(self.codes('leaving'), [])
