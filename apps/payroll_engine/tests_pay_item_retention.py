"""Rebuilding, deleting and importing a payroll month must not lose or double pay items.

Every person here is made up.
"""
import io
import uuid
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

import openpyxl
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeMaster, OvertimeConversion

from .models import PayrollAdjustment, PayrollRun, Payslip, PayslipLineItem, PayslipLineItemChangeLog
from .services import bulk_deduction, excel_export, excel_import
from .services.run_generator import GenerationError, generate_monthly_run
from .test_support import grant_payroll

API = '/api/v1/payroll-engine/'
YEAR, MONTH = 2099, 12


def snapshot(year=YEAR, month=MONTH):
    return {'year': year, 'month': month, 'employees': []}


class PayItemRetentionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='payroll-tester', email='payroll-tester@example.test', is_superuser=True, is_staff=True)
        grant_payroll(self.user, 'super_admin', actions=('read', 'create', 'update', 'delete', 'export', 'approve'), level=1)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        for target in ('apps.payroll_engine.services.attendance.get_attendance_summary',):
            patcher = patch(target, side_effect=lambda year, month, *a, **k: snapshot(year, month))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.person = self.employee('T01')

    def employee(self, number):
        return EmployeeMaster.objects.create(
            employee_number=number, employee_code=number, emp_code=number, first_name='Sample', last_name=number,
            email=f'{number}@example.test'.lower(), employment_status='active', join_date=date(2020, 1, 1),
            payroll_full_name=f'Sample {number}', payroll_enabled=True,
            payroll_basic='6000', payroll_housing='3000', payroll_transport='1000')

    def adjust(self, amount, label='Bonus', kind='earning', code='bonus', person=None, description='', month=MONTH, year=YEAR):
        return PayrollAdjustment.objects.create(
            employee_id=(person or self.person).pk, target_year=year, target_month=month, kind=kind,
            component_code=code, label=label, description=description, amount=D(amount), created_by=self.user)

    def overtime(self, amount='250'):
        adjustment = self.adjust(amount, 'Overtime', code='overtime', description='OT 71: 8 hours x 1.25')
        OvertimeConversion.objects.create(
            employee=self.person, method='cash', hours=D('8'), converted_by=self.user, target_year=YEAR, idempotency_key=uuid.uuid4(),
            target_month=MONTH, basic_salary=D('6000'), multiplier=D('1.25'), hourly_rate=D('25'),
            cash_amount=D(amount), payroll_adjustment=adjustment)
        return adjustment

    def build(self, **options):
        return generate_monthly_run(YEAR, MONTH, user=self.user, overwrite=True, **options)

    def net(self, person=None):
        return Payslip.objects.get(run__year=YEAR, run__month=MONTH, employee_id=(person or self.person).pk).net_payable

    def add_line(self, amount, label='Manual allowance'):
        slip = Payslip.objects.get(employee_id=self.person.pk)
        response = self.client.post(API + 'line-items/', {
            'payslip': slip.pk, 'kind': 'earning', 'component_code': 'other_earning', 'label': label, 'amount': amount,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def sheet(self, run=None, edit=None):
        """The downloaded master sheet, optionally changed the way HR would in Excel."""
        book = openpyxl.load_workbook(io.BytesIO(excel_export.export_master_xlsx(run or PayrollRun.objects.get())))
        if edit:
            edit(book[book.sheetnames[0]])
        out = io.BytesIO()
        book.save(out)
        out.seek(0)
        out.name = 'payroll.xlsx'
        return out

    def upload(self, file, month=MONTH, year=YEAR):
        return self.client.post(API + 'runs/import-full-xlsx/', {'file': file, 'year': year, 'month': month}, format='multipart')

    # ── Rebuild ──
    def test_rebuild_keeps_every_pay_item_and_its_history(self):
        bonus = self.adjust('5000')
        self.adjust('1000', 'Loan', 'deduction', 'loan')
        self.overtime()
        self.build()
        self.add_line('700')
        before = Payslip.objects.get()
        self.assertEqual(self.net(), D('14950.00'))
        for _ in range(2):
            run = self.build()
            self.assertEqual(self.net(), D('14950.00'))
        self.assertEqual(run.total_net, D('14950.00'))
        bonus.refresh_from_db()
        self.assertEqual((bonus.status, bonus.applied_to_id), ('applied', before.pk))
        self.assertEqual(PayslipLineItem.objects.count(), 4)
        self.assertEqual(PayslipLineItemChangeLog.objects.count(), 1)

    def test_rebuild_reads_the_new_salary_and_adds_new_items(self):
        self.adjust('5000')
        self.build()
        EmployeeMaster.objects.filter(pk=self.person.pk).update(payroll_basic='7000')
        self.adjust('300', 'Travel')
        self.build()
        self.assertEqual(self.net(), D('16300.00'))

    def test_rebuild_respects_a_line_hr_changed_or_removed(self):
        self.adjust('5000')
        self.adjust('300', 'Travel', code='other_earning')
        self.build()
        self.client.patch(f"{API}line-items/{PayslipLineItem.objects.get(label='Bonus').pk}/", {'amount': '4000'}, format='json')
        self.client.delete(f"{API}line-items/{PayslipLineItem.objects.get(label='Travel').pk}/")
        self.build()
        self.assertEqual(self.net(), D('14000.00'))

    def test_rebuild_keeps_working_days_and_bulk_deduction(self):
        run = self.build(working_days=21)
        bulk_deduction.apply_bulk_percentage_deduction(run, percentage='10', fields=['housing'])
        run = self.build()
        self.assertEqual(run.working_days_in_month, 21)
        self.assertEqual(self.net(), D('9700.00'))
        response = self.client.post(API + 'runs/', {'year': YEAR, 'month': MONTH, 'overwrite': True}, format='json')
        self.assertEqual((response.status_code, response.data['working_days_in_month']), (201, 21))

    def test_someone_leaving_payroll_keeps_adjustments_waiting(self):
        other = self.employee('T02')
        bonus = self.adjust('5000', person=other)
        self.build()
        EmployeeMaster.objects.filter(pk=other.pk).update(payroll_enabled=False)
        run = self.build()
        bonus.refresh_from_db()
        self.assertEqual((run.employee_count, bonus.status, bonus.applied_to_id), (1, 'pending', None))

    def test_rebuild_stops_before_dropping_a_hand_entered_line(self):
        self.employee('T02')
        self.build()
        self.add_line('700')
        EmployeeMaster.objects.filter(pk=self.person.pk).update(payroll_enabled=False)
        with self.assertRaisesMessage(GenerationError, 'T01'):
            self.build()
        self.assertEqual(self.net(), D('10700.00'))

    # ── Delete ──
    def test_delete_returns_items_to_waiting_and_generate_pays_them(self):
        self.adjust('5000')
        self.overtime()
        run = self.build()
        self.assertEqual(self.client.delete(f'{API}runs/{run.pk}/').status_code, 200)
        self.assertEqual(set(PayrollAdjustment.objects.values_list('status', 'applied_to')), {('pending', None)})
        self.build()
        self.assertEqual(self.net(), D('15250.00'))

    def test_delete_remembers_what_hr_changed_on_the_payslip(self):
        self.adjust('5000')
        travel = self.adjust('300', 'Travel', code='other_earning')
        run = self.build()
        self.client.patch(f"{API}line-items/{PayslipLineItem.objects.get(label='Bonus').pk}/", {'amount': '4000'}, format='json')
        self.client.delete(f"{API}line-items/{PayslipLineItem.objects.get(label='Travel').pk}/")
        self.client.delete(f'{API}runs/{run.pk}/')
        travel.refresh_from_db()
        self.assertEqual(travel.status, 'cancelled')
        self.build()
        self.assertEqual(self.net(), D('14000.00'))

    def test_delete_warns_before_losing_hand_entered_lines(self):
        bonus = self.adjust('5000')
        run = self.build()
        self.add_line('700')
        refused = self.client.delete(f'{API}runs/{run.pk}/')
        self.assertEqual((refused.status_code, refused.data['code'], refused.data['count']), (409, 'manual_items', 1))
        bonus.refresh_from_db()
        self.assertEqual(bonus.status, 'applied')
        self.assertEqual(self.client.delete(f'{API}runs/{run.pk}/?discard_manual=true').status_code, 200)

    def test_deleting_one_payslip_returns_its_items(self):
        bonus = self.adjust('5000')
        self.build()
        self.assertEqual(self.client.delete(f'{API}payslips/{Payslip.objects.get().pk}/').status_code, 200)
        bonus.refresh_from_db()
        self.assertEqual(bonus.status, 'pending')
        self.build()
        self.assertEqual(self.net(), D('15000.00'))

    def test_last_month_can_be_generated_after_it_ended(self):
        self.adjust('500', year=2020, month=1)
        run = generate_monthly_run(2020, 1, user=self.user, attendance_snapshot=snapshot(2020, 1))
        self.assertEqual(run.total_net, D('10500.00'))

    # ── Excel ──
    def test_uploading_the_downloaded_sheet_changes_nothing(self):
        self.adjust('5000', description='Bonus; second half')
        self.adjust('500')
        self.adjust('1000', 'Loan', 'deduction', 'loan')
        self.overtime()
        self.build()
        self.add_line('700')
        for _ in range(2):
            response = self.upload(self.sheet())
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.net(), D('15450.00'))
            self.assertEqual(response.data['import_summary']['adjustments_created'], 0)
        self.assertEqual(PayslipLineItem.objects.count(), 5)

    def test_import_works_while_overtime_is_waiting(self):
        self.build()
        sheet = self.sheet()
        self.overtime()
        self.adjust('5000')
        response = self.upload(sheet)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['import_summary']['items_kept'], 2)
        self.assertEqual(self.net(), D('15250.00'))

    def test_new_amounts_in_excel_are_added_once_and_replaced_next_time(self):
        self.overtime()
        self.build()

        def site(amount):
            def change(ws):
                ws.cell(5, 19, value=250 + amount)
                ws.cell(5, 20, value='OT 71: 8 hours x 1.25; Site allowance - June')
            return change
        original = self.sheet().read()

        def edited(amount):
            book = openpyxl.load_workbook(io.BytesIO(original))
            site(amount)(book[book.sheetnames[0]])
            out = io.BytesIO()
            book.save(out)
            out.seek(0)
            out.name = 'payroll.xlsx'
            return out
        self.assertEqual(self.upload(edited(300)).status_code, 200)
        self.assertEqual(self.net(), D('10550.00'))
        self.assertEqual(PayslipLineItem.objects.get(source='excel').label, 'Site allowance')
        self.assertEqual(self.upload(edited(400)).status_code, 200)
        self.assertEqual(self.net(), D('10650.00'))
        self.assertEqual(self.upload(self.sheet()).status_code, 200)
        self.assertEqual(self.net(), D('10650.00'))
        self.build()
        self.assertEqual(self.net(), D('10650.00'))

    def test_import_leaves_people_missing_from_the_file_alone(self):
        other = self.employee('T02')
        self.build()

        def both(ws):
            ws.cell(5, 19, value=100)
            ws.cell(6, 19, value=200)
        self.assertEqual(self.upload(self.sheet(edit=both)).status_code, 200)
        self.assertEqual(self.upload(self.sheet(edit=lambda ws: ws.delete_rows(6))).status_code, 200)
        self.assertEqual((self.net(), self.net(other)), (D('10100.00'), D('10200.00')))

    def test_one_person_on_two_rows_is_paid_both_amounts(self):
        self.build()

        def twice(ws):
            for column in range(1, 26):
                ws.cell(6, column, value=ws.cell(5, column).value)
            ws.cell(5, 19, value=100)
            ws.cell(6, 19, value=200)
        self.assertEqual(self.upload(self.sheet(edit=twice)).status_code, 200)
        self.assertEqual(self.net(), D('10300.00'))

    def test_contradicting_file_changes_nothing(self):
        self.adjust('5000')
        self.build()

        def lower(ws):
            ws.cell(5, 14, value=1)
            ws.cell(5, 19, value=2000)
        response = self.upload(self.sheet(edit=lower))
        self.assertEqual(response.status_code, 409)
        self.assertIn('T01', response.data['error'])
        self.person.refresh_from_db()
        self.assertEqual((self.net(), self.person.payroll_basic), (D('15000.00'), D('6000.00')))

    def test_import_into_an_approved_month_changes_nothing(self):
        run = self.build()
        sheet = self.sheet(edit=lambda ws: ws.cell(5, 14, value=1))
        PayrollRun.objects.filter(pk=run.pk).update(status='released')
        self.assertEqual(self.upload(sheet).status_code, 409)
        self.person.refresh_from_db()
        self.assertEqual(self.person.payroll_basic, D('6000.00'))

    def test_failed_build_undoes_the_import(self):
        self.build()
        sheet = self.sheet(edit=lambda ws: ws.cell(5, 14, value=1))
        with patch('apps.payroll_engine.views.run_generator.generate_monthly_run', side_effect=GenerationError('stopped')):
            self.assertEqual(self.upload(sheet).status_code, 409)
        self.person.refresh_from_db()
        self.assertEqual(self.person.payroll_basic, D('6000.00'))

    def test_adjustments_only_upload_keeps_radai_items(self):
        self.overtime()
        run = self.build()
        sheet = self.sheet(edit=lambda ws: ws.cell(5, 21, value=50))
        response = self.client.post(f'{API}runs/{run.pk}/upload-adjustments/', {'file': sheet}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.net(), D('10200.00'))

    def test_items_stored_before_this_change_are_recognised(self):
        """Older drafts hold Excel lines marked 'adjustment' rather than 'excel'."""
        self.build()
        self.assertEqual(self.upload(self.sheet(edit=lambda ws: ws.cell(5, 19, value=100))).status_code, 200)
        PayslipLineItem.objects.update(source='adjustment')
        self.assertEqual(self.upload(self.sheet()).status_code, 200)
        self.assertEqual(self.net(), D('10100.00'))
