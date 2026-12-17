"""Payment files: one file per person, Finance approvers only, never out of date.

Every person here is made up.
"""
import csv
import io
from datetime import date
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster

from . import catalog
from .models import PayrollPaymentBatch, PayrollRun, Payslip
from .services import excel_export, excel_import
from .services.run_generator import generate_monthly_run
from .test_support import grant_payroll

API = '/api/v1/payroll-engine/'
SNAPSHOT = {'year': 2099, 'month': 12, 'employees': []}


class PaymentFileTests(TestCase):
    def setUp(self):
        self.people = {}
        for index, mode in enumerate(catalog.payment_mode_codes(), start=1):
            self.people[mode] = EmployeeMaster.objects.create(
                employee_number=f'T{index}', employee_code=f'T{index}', emp_code=f'T{index}', first_name='Sample',
                last_name=str(index), email=f't{index}@example.test', employment_status='active', join_date=date(2020, 1, 1),
                payroll_full_name=f'Sample {index}', payroll_enabled=True, payroll_basic='1000', payroll_payment_mode=mode,
                iban='' if mode in ('CASH', 'CHEQUE') else f'AE-SAMPLE-{index}',
                payroll_emirates_id=f'784-{index}', payroll_mol_no=str(index))
        self.run_ = generate_monthly_run(2099, 12, attendance_snapshot=SNAPSHOT)
        self.finance = self.login('finance', 'Finance Manager', 'finance_test')
        self.admin = self.login('admin', 'Systems Analyst', 'super_admin', is_superuser=True, is_staff=True)
        self.approve()

    def login(self, name, title, role, **flags):
        user = get_user_model().objects.create_user(username=name, email=f'{name}@example.test', **flags)
        grant_payroll(user, role, actions=('read', 'create', 'update', 'delete', 'export', 'approve'), level=1)
        EmployeeMaster.objects.create(
            user=user, employee_number=name, employee_code=name, emp_code=name, first_name=name, last_name='Tester',
            email=f'{name}@example.test', employment_status='active', join_date=date(2020, 1, 1), designation=title)
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user)
        return client

    def approve(self, status='finance_approved'):
        PayrollRun.objects.filter(pk=self.run_.pk).update(status=status)
        self.assertEqual(self.admin.post(f'{API}runs/{self.run_.pk}/compliance-check/').status_code, 201)

    def make(self, kind='wps', client=None, **extra):
        return (client or self.finance).post(f'{API}runs/{self.run_.pk}/payment-batch/', {'batch_type': kind, **extra}, format='json')

    def get_file(self, kind='wps', client=None):
        return (client or self.finance).get(f'{API}runs/{self.run_.pk}/payment-file/', {'batch_type': kind})

    def numbers(self, response):
        return [row['employee_no'] for row in csv.DictReader(io.StringIO(response.content.decode('utf-8-sig')))]

    def change_pay(self, mode, **values):
        slip = Payslip.objects.get(employee=self.people[mode])
        Payslip.objects.filter(pk=slip.pk).update(**values)
        run = PayrollRun.objects.get()
        run.total_net = sum(run.payslips.values_list('net_payable', flat=True))
        run.save()

    def test_each_person_is_in_one_file_at_most(self):
        wps, bank = self.make('wps'), self.make('bank')
        self.assertEqual((wps.status_code, bank.status_code), (201, 201), (wps.content, bank.content))
        self.assertEqual(wps.data['coverage'], {'wps': 2, 'bank': 2, 'outside_files': 2, 'nothing_to_pay': 0})
        self.assertEqual(self.numbers(self.get_file('wps')), ['T1', 'T2'])
        self.assertEqual(self.numbers(self.get_file('bank')), ['T3', 'T4'])
        self.assertEqual((D(wps.data['total_amount']), D(bank.data['total_amount'])), (D('2000'), D('2000')))

    def test_every_payment_method_has_a_decided_file(self):
        outside = set(catalog.payment_mode_codes()) - set(catalog.PAYMENT_FILE_BY_MODE)
        self.assertEqual(outside, {'CASH', 'CHEQUE'})
        self.assertEqual(set(catalog.PAYMENT_FILE_BY_MODE.values()), {'wps', 'bank'})

    def test_small_letter_default_from_employee_records_is_paid_by_bank(self):
        self.change_pay('CASH', payment_mode='bank_transfer', snapshot_iban='AE-SAMPLE-6')
        EmployeeMaster.objects.filter(pk=self.people['CASH'].pk).update(iban='AE-SAMPLE-6')
        made = self.make('bank')
        self.assertEqual((made.status_code, made.data.get('record_count')), (201, 3), made.data)
        self.assertEqual(made.data['coverage']['outside_files'], 1)

    def test_unknown_payment_method_stops_the_files(self):
        self.change_pay('CASH', payment_mode='something else')
        self.assertEqual(self.make('wps').status_code, 409)
        check = self.admin.post(f'{API}runs/{self.run_.pk}/compliance-check/').data
        self.assertEqual([f['code'] for f in check['findings']], ['unknown_payment_method'])

    def test_only_finance_approvers_can_make_or_download_files(self):
        self.make()
        hr = self.login('hr', 'HR Manager', 'hr_test')
        for client in (self.admin, hr):
            self.assertEqual(self.make(client=client).status_code, 403)
            refused = self.get_file(client=client)
            self.assertEqual(refused.status_code, 403)
            self.assertIn('Finance', str(refused.data))
            self.assertFalse(client.get(f'{API}runs/{self.run_.pk}/').data['can_prepare_payments'])
        self.assertTrue(self.finance.get(f'{API}runs/{self.run_.pk}/').data['can_prepare_payments'])

    def test_run_must_be_approved(self):
        for status in ('draft', 'hr_approved'):
            self.approve(status)
            self.assertEqual(self.make().status_code, 409)
        self.assertFalse(self.finance.get(f'{API}runs/{self.run_.pk}/').data['can_prepare_payments'])
        self.approve('released')
        self.assertEqual(self.make().status_code, 201)

    def test_old_compliance_check_does_not_cover_later_changes(self):
        EmployeeMaster.objects.filter(pk=self.people['WPS'].pk).update(payroll_emirates_id='')
        refused = self.make()
        self.assertEqual(refused.status_code, 409)
        self.assertIn('compliance check', refused.data['error'])

    def test_file_cannot_be_downloaded_after_payroll_changed(self):
        self.make()
        self.change_pay('WPS', net_payable='900')
        self.assertEqual(self.get_file().status_code, 409)
        self.assertEqual(self.make().status_code, 201)
        self.assertIn('900.00', self.get_file().content.decode('utf-8-sig'))
        PayrollRun.objects.update(status='draft')
        self.assertEqual(self.get_file().status_code, 409)

    def test_making_the_same_file_again_keeps_its_progress(self):
        self.make()
        self.get_file()
        self.assertEqual(self.make().data['status'], 'exported')
        PayrollPaymentBatch.objects.update(status='accepted')
        self.assertEqual(self.make().data['status'], 'accepted')
        self.assertEqual(self.get_file().status_code, 200)
        self.assertEqual(PayrollPaymentBatch.objects.get().status, 'accepted')

    def test_replacing_a_downloaded_file_needs_confirmation(self):
        self.make()
        self.get_file()
        self.change_pay('WPS', net_payable='900')
        self.assertEqual(self.make().data['code'], 'already_downloaded')
        self.assertEqual(self.make(replace_downloaded=True).data['status'], 'validated')

    def test_file_already_sent_to_the_bank_is_never_replaced(self):
        self.make()
        self.change_pay('WPS', net_payable='900')
        for status in ('submitted', 'accepted'):
            PayrollPaymentBatch.objects.update(status=status)
            self.assertEqual(self.make(replace_downloaded=True).status_code, 409)

    def test_changing_the_payment_method_cannot_pay_someone_twice(self):
        self.make('wps')
        self.get_file('wps')
        self.change_pay('WPS', payment_mode='BANK_TRANSFER')
        refused = self.make('bank')
        self.assertEqual(refused.status_code, 409)
        self.assertIn('T1', refused.data['error'])
        self.assertEqual(self.make('wps', replace_downloaded=True).status_code, 201)
        self.assertEqual(self.make('bank').status_code, 201)
        self.assertEqual(self.numbers(self.get_file('wps')) + self.numbers(self.get_file('bank')), ['T2', 'T1', 'T3', 'T4'])

    def test_moving_everyone_out_of_a_downloaded_file_is_possible(self):
        self.make('bank')
        self.get_file('bank')
        for mode in ('BANK_TRANSFER', 'BANK_TRANSFER_RSI'):
            self.change_pay(mode, payment_mode='WPS')
        self.assertEqual(self.make('wps').status_code, 409)
        self.assertEqual(self.make('bank', replace_downloaded=True).data['record_count'], 0)
        self.assertEqual(self.make('wps').data['record_count'], 4)
        self.assertEqual(self.get_file('bank').status_code, 409)

    def test_empty_file_is_explained(self):
        Payslip.objects.filter(payment_mode__startswith='BANK').update(payment_mode='WPS')
        refused = self.make('bank')
        self.assertEqual(refused.status_code, 409)
        self.assertIn('No one', refused.data['error'])
        self.assertFalse(PayrollPaymentBatch.objects.exists())

    def test_changed_iban_is_reported(self):
        EmployeeMaster.objects.filter(pk=self.people['WPS'].pk).update(iban='AE-NEW')
        check = self.admin.post(f'{API}runs/{self.run_.pk}/compliance-check/').data
        self.assertEqual([(f['code'], f['employee_no']) for f in check['findings']], [('iban_changed', 'T1')])

    def test_excel_round_trip_keeps_the_payment_method(self):
        PayrollRun.objects.update(status='draft')
        sheet = io.BytesIO(excel_export.export_master_xlsx(PayrollRun.objects.get()))
        excel_import.import_full_payroll(sheet, 2099, 12)
        for mode, person in self.people.items():
            person.refresh_from_db()
            self.assertEqual(person.payroll_payment_mode, mode)

    def test_wps_export_becomes_a_sif_once_the_company_details_are_set(self):
        from .tests_sif import EMPLOYER, iban
        self.assertEqual(self.make('wps').data['file_format'], 'CSV')
        self.assertIn('.csv', self.get_file('wps')['Content-Disposition'])
        with mock.patch.dict('os.environ', EMPLOYER):
            refused = self.get_file('wps')  # the sample IBANs are not real ones
            self.assertEqual((refused.status_code, refused.data['code']), (409, 'payment_refused'))
            self.assertIn('T1', refused.data['error'])
            for number, person in enumerate(self.people.values(), start=1):
                EmployeeMaster.objects.filter(pk=person.pk).update(iban=iban(number), payroll_routing_code='802420101')
                Payslip.objects.filter(employee=person).update(snapshot_iban=iban(number))
            self.assertEqual(self.make('wps', replace_downloaded=True).data['file_format'], 'SIF')
            response = self.get_file('wps')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertRegex(response['Content-Disposition'], r'filename="0000000965625\d{12}\.SIF"')
            self.assertEqual(response.content.count(b'EDR,'), 2)
            self.assertEqual(self.make('bank').data['file_format'], 'CSV')
