"""Every payroll button must answer with a result or a clear refusal, never a server error.

Every person here is made up.
"""
import io
import time
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

import openpyxl
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster

from .models import PayrollAdjustment, PayrollConsolidationArchive, PayrollRun, Payslip
from .services.run_generator import generate_monthly_run
from .test_support import grant_payroll

API = '/api/v1/payroll-engine/'


def snapshot(year, month, *args, **kwargs):
    return {'year': year, 'month': month, 'employees': []}


class RunButtonTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='payroll-buttons', email='payroll-buttons@example.test', is_superuser=True, is_staff=True)
        grant_payroll(self.user, 'super_admin', actions=('read', 'create', 'update', 'delete', 'export', 'approve'), level=1)
        self.client = APIClient(raise_request_exception=False)
        self.client.force_authenticate(self.user)
        patcher = patch('apps.payroll_engine.services.attendance.get_attendance_summary', side_effect=snapshot)
        patcher.start()
        self.addCleanup(patcher.stop)
        for number in ('T01', 'T02'):
            EmployeeMaster.objects.create(
                employee_number=number, employee_code=number, emp_code=number, first_name='Sample', last_name=number,
                email=f'{number}@example.test'.lower(), employment_status='active', join_date=date(2020, 1, 1),
                payroll_full_name=f'Sample {number}', payroll_enabled=True, payroll_basic='6000', iban='AE-SAMPLE',
                payroll_emirates_id='784-SAMPLE', payroll_mol_no='1')
        self.run_ = generate_monthly_run(2099, 12, user=self.user)
        self.slip = Payslip.objects.get(employee__employee_number='T01')

    def test_compliance_check_reports_findings(self):
        response = self.client.post(f'{API}runs/{self.run_.pk}/compliance-check/')
        self.assertEqual((response.status_code, response.data['status']), (201, 'warning'))
        self.assertEqual([f['code'] for f in response.data['findings']], ['duplicate_iban'])

    def test_run_with_archived_evidence_explains_why_it_cannot_be_deleted(self):
        adjustment = PayrollAdjustment.objects.create(
            employee_id=self.slip.employee_id, target_year=2099, target_month=12, kind='earning',
            component_code='bonus', label='Bonus', amount='500', status='applied', applied_to=self.slip)
        PayrollConsolidationArchive.objects.create(run=self.run_, employee_id=self.slip.employee_id, legacy_payslip_id=1)
        for query in ('', '?force=true', '?discard_manual=true'):
            response = self.client.delete(f'{API}runs/{self.run_.pk}/{query}')
            self.assertEqual((response.status_code, response.data['code']), (409, 'protected_records'))
            self.assertIn('Rebuild', response.data['error'])
        adjustment.refresh_from_db()
        self.assertEqual((adjustment.status, self.run_.payslips.count()), ('applied', 2))

    def test_run_with_accounting_export_is_refused_clearly(self):
        self.client.post(f'{API}runs/{self.run_.pk}/accounting-export/', {'target_system': 'generic'}, format='json')
        PayrollRun.objects.update(status='released')
        response = self.client.delete(f'{API}runs/{self.run_.pk}/?force=true')
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('Rebuild', response.data['error'])

    def test_payslip_employee_details_save_to_both_records(self):
        url = f'{API}payslips/{self.slip.pk}/'
        response = self.client.patch(url, {
            'snapshot_department': 'Piping', 'snapshot_designation': 'Lead', 'snapshot_joining_date': '2021-02-03'}, format='json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        person = EmployeeMaster.objects.get(employee_number='T01')
        self.assertEqual((person.department, person.designation, person.join_date), ('Piping', 'Lead', date(2021, 2, 3)))
        self.assertEqual(self.client.patch(url, {'snapshot_joining_date': None}, format='json').status_code, 200)
        person.refresh_from_db()
        self.assertEqual(person.join_date, date(2021, 2, 3))

    def test_directory_changes_reach_the_draft_when_the_employee_is_saved(self):
        EmployeeMaster.objects.filter(pk=self.slip.employee_id).update(department='Process')
        response = self.client.patch(f'{API}employees/{self.slip.employee_id}/', {'notes': 'checked'}, format='json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.slip.refresh_from_db()
        self.assertEqual(self.slip.snapshot_department, 'Process')

    def external_file(self, rows):
        book = openpyxl.Workbook()
        for row in rows:
            book.active.append(row)
        out = io.BytesIO()
        book.save(out)
        out.seek(0)
        out.name = 'external.xlsx'
        return out

    def import_external(self, file_type, rows):
        with patch('apps.payroll_engine.services.external_import._upload_to_s3', return_value=''):
            return self.client.post(f'{API}runs/{self.run_.pk}/upload-external/',
                                    {'file': self.external_file(rows), 'file_type': file_type}, format='multipart')

    def test_valueframe_file_updates_hours_and_annual_leave_only(self):
        response = self.import_external('valueframe', [
            ['Wage type report'], [],
            ['Employee number', 'Employee name', 'Total Hours', 'Annual vacation', 'Sick leave, medical certificate'],
            ['T01', 'Sample T01', 180, 2, 5], ['T02', 'Sample T02', 160, None, 4], ['X99', 'Nobody', 10, 1, 1]])
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual((response.data['rows_matched'], response.data['unmatched']), (2, ['x99']))
        found = dict(self.run_.payslips.values_list('employee__employee_number', 'annual_leave_days'))
        self.assertEqual(found, {'T01': D('2'), 'T02': D('0')})
        self.slip.refresh_from_db()
        self.assertEqual((self.slip.hours, self.slip.net_payable), (D('180'), D('6000')))

    def test_sympa_file_updates_the_salary(self):
        response = self.import_external('sympa', [
            ['Preferred given name', 'Surname', 'Currently valid monthly base salary', 'Currently valid housing allowance'],
            ['Sample', 'T01', 7000, 500]])
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.slip.refresh_from_db()
        self.run_.refresh_from_db()
        self.assertEqual((self.slip.net_payable, self.run_.total_net), (D('7500'), D('13500')))

    def test_sympa_file_never_guesses_between_two_people_with_one_name(self):
        EmployeeMaster.objects.update(payroll_full_name='Sample Same')
        response = self.import_external('sympa', [
            ['Preferred given name', 'Surname', 'Currently valid monthly base salary'], ['Sample', 'Same', 9999]])
        self.assertEqual((response.data['rows_updated'], response.data['unmatched']), (0, ['sample same']))

    def test_large_external_file_is_read_quickly(self):
        header = ['Employee number', 'Employee name', 'Total Hours'] + [f'Column {n}' for n in range(30)]
        rows = [header] + [[f'N{n}', f'Name {n}', 100] + [1] * 30 for n in range(400)]
        started = time.monotonic()
        self.assertEqual(self.import_external('valueframe', rows).status_code, 201)
        self.assertLess(time.monotonic() - started, 5)

    def test_no_button_causes_a_server_error(self):
        run, slip, person = f'runs/{self.run_.pk}/', f'payslips/{self.slip.pk}/', f'employees/{self.slip.employee_id}/'
        calls = [
            *(('get', path, {}) for path in (
                'catalog/', 'dashboard-summary/', 'attendance-summary/?year=2099&month=12', 'analytics/', 'runs/', run,
                'employees/', person, 'employees/export-xlsx/', f'payslips/?run={self.run_.pk}', slip, slip + 'download-xlsx/',
                slip + 'change-history/', 'payslips/mine/', 'adjustments/', 'adjustments/summary/', 'comparisons/',
                'comparisons/profiles/', run + 'uploads/', run + 'workflow-log/', run + 'download-master-xlsx/',
                run + 'download-payslip-pack/', run + 'payment-file/', run + 'accounting-file/')),
            *(('post', run + path, body) for path, body in (
                ('refresh-hours-from-timesheet/', {}), ('refresh-totals/', {}), ('bulk-deduction/', {'percentage': 5, 'fields': ['housing']}),
                ('bulk-deduction/reverse/', {}), ('compliance-check/', {}), ('payment-batch/', {'batch_type': 'wps'}),
                ('payment-batch/', {'batch_type': 'bank'}), ('accounting-export/', {'target_system': 'generic'}),
                ('upload-external/', {}), ('upload-adjustments/', {}), ('regenerate/', {}), ('revert/', {}),
                ('hr-approve/', {}), ('finance-approve/', {}), ('release/', {}), ('force-revert/', {}))),
            ('get', run + 'accounting-file/', {}),
            ('post', 'runs/', {'year': 2099, 'month': 12, 'overwrite': True}),
            ('post', 'runs/import-full-xlsx/', {}),
            ('post', 'employees/import-xlsx/', {}),
            ('delete', run, {}),
        ]
        failures = []
        for method, path, body in calls:
            status = getattr(self.client, method)(API + path, body, **({} if method == 'get' else {'format': 'json'})).status_code
            if status >= 500 or (status == 404 and path != run + 'accounting-file/'):
                failures.append((method, path, status))
        self.assertEqual(failures, [])
