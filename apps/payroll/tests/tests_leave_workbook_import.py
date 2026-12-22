"""The annual leave workbook import: preview first, then save exactly what was shown."""
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.hr_core.models import EmployeeIdentityAlias, EmployeeMaster, HRAuditEvent
from apps.payroll.models import EmployeeLeaveRecord
from apps.payroll.services.leave_accrual import compute_accrual_for_record
from apps.rbac.models import Module, Organization, Permission, UserProfile

from .tests_leave_ledger import LeaveLedgerBase

URL = '/api/v1/payroll/sync-leave-data/'


def sheet(book, title, number, carry, taken=None, encashed=None, year=2026, offset=0, name=None, listed=True):
    """A sheet laid out like the HR workbook; ``offset`` moves the year section down."""
    ws = book.create_sheet(title)
    ws['A1'], ws['B1'], ws['E1'] = 'Name', name or f'Person {title}', datetime(2020, 1, 1)
    ws['A2'], ws['B2'] = 'Employee No. ', number
    top = 8 + offset
    ws.cell(top, 1, f'Year {year}')
    ws.cell(top + 1, 1, 'Month')
    ws.cell(top + 2, 1, 'Carryforward')
    ws.cell(top + 2, 5, carry)
    for month, label in enumerate(['Jan', 'Feb', 'March', 'April', 'May', 'June', 'July', 'August', 'Sep',
                                   'Oct', 'Nov', 'Dec'], start=1):
        row = top + 2 + month
        ws.cell(row, 1, label)
        ws.cell(row, 3, (taken or {}).get(month, 0))
        ws.cell(row, 4, (encashed or {}).get(month, 0))
    return ws


def workbook(*specs):
    book = openpyxl.Workbook()
    book.remove(book.active)
    summary = book.create_sheet('RAD - Summary Final')
    summary.append(['Employee Number', 'Employee', 'Leave Balance'])
    for spec in specs:
        sheet(book, **spec)
        if spec.get('listed', True):
            summary.append([spec['number'], spec['title'], 0])
    data = BytesIO()
    book.save(data)
    return data.getvalue()


class LeaveWorkbookImportTests(LeaveLedgerBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.admin = get_user_model().objects.create_superuser(username='hr', email='hr@example.test', password='x')
        organization = Organization.objects.create(code='T', name='T')
        module, _ = Module.objects.get_or_create(code='payroll', defaults={'name': 'Payroll'})
        for action in ('read', 'create', 'update'):
            Permission.objects.get_or_create(code=f'payroll.{action}',
                                             defaults={'module': module, 'name': action, 'action': action})
        profile, _ = UserProfile.objects.get_or_create(user=self.admin, defaults={'organization': organization})
        UserProfile.objects.filter(pk=profile.pk).update(status='active')
        self.client.force_authenticate(get_user_model().objects.get(pk=self.admin.pk))

    def employee(self, number, code=None, status='active', branch='RAD', joined=date(2020, 1, 1)):
        return EmployeeMaster.objects.create(
            employee_number=number, employee_code=code or number, emp_code=code or number,
            email=f'{number}@example.test', first_name='First', last_name=number,
            join_date=joined, employment_status=status, branch=branch)

    def post(self, data, mode='preview', file_hash=None, year=2026):
        upload = BytesIO(data)
        upload.name = 'leave.xlsx'
        payload = {'file': upload, 'year': year, 'mode': mode}
        if file_hash is not None:
            payload['file_hash'] = file_hash
        return self.client.post(URL, payload, format='multipart')

    def rows(self, response):
        return {row['sheet']: row for row in response.data['rows']}

    def test_preview_changes_nothing_and_apply_saves_the_same_balances(self):
        self.employee('22001')
        existing = self.ledger(code='22001')
        before = existing.leave_balance
        data = workbook(dict(title='A', number=22001, carry=5.5, taken={2: 2, 6: 3}, encashed={7: 1.5}),
                        dict(title='B', number='22002', carry=1))
        self.employee('22002')

        preview = self.post(data)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual((preview.data['update'], preview.data['create'], preview.data['skip']), (1, 1, 0))
        existing.refresh_from_db()
        self.assertEqual(existing.leave_balance, before)
        self.assertFalse(EmployeeLeaveRecord.objects.filter(employee_code='22002').exists())

        saved = self.post(data, mode='apply', file_hash=preview.data['file_hash'])
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['rows'], preview.data['rows'])
        existing.refresh_from_db()
        self.assertEqual(existing.carryforward, Decimal('5.5'))
        self.assert_balanced(existing, 5)
        self.assertEqual(existing.total_encashed, Decimal('1.5'))
        self.assertEqual(existing.monthly_breakdown.get(month=6).taken, 3)
        self.assertEqual(self.rows(saved)['A']['after'], f'{existing.leave_balance.quantize(Decimal("0.01"))}')
        self.assertTrue(HRAuditEvent.objects.filter(action='payroll.leave_workbook_import').exists())

    def test_apply_needs_the_previewed_file(self):
        self.employee('22001')
        data = workbook(dict(title='A', number=22001, carry=2))
        response = self.post(data, mode='apply', file_hash='not-the-hash')
        self.assertEqual(response.status_code, 400)
        self.assertIn('not the file that was previewed', response.data['error'])
        self.assertFalse(EmployeeLeaveRecord.objects.exists())

    def test_leave_approved_in_radai_is_kept_but_not_counted_twice(self):
        self.employee('22001')
        record = self.ledger(code='22001')
        self.approve(date(2026, 11, 23), date(2026, 11, 27), code='22001')   # 5 days, not on the sheet
        self.approve(date(2026, 7, 23), date(2026, 7, 24), code='22001')     # 2 days, already on the sheet
        data = workbook(dict(title='A', number=22001, carry=0, taken={7: 2}))
        preview = self.post(data)
        self.post(data, mode='apply', file_hash=preview.data['file_hash'])
        self.assert_balanced(record, 7)
        self.assertEqual(record.monthly_breakdown.get(month=11).taken, 0)
        self.assertIn('Keeps 5 day(s) approved in RADAI', ' '.join(self.rows(preview)['A']['notes']))
        # A later recompute keeps the same figures.
        compute_accrual_for_record(record, 2026)
        self.assert_balanced(record, 7)

    def test_the_ledger_under_the_radai_code_is_used(self):
        self.employee('22153', code='22153-1')
        canonical = self.ledger(code='22153-1')
        stray = self.ledger(code='22153')
        data = workbook(dict(title='A', number=22153, carry=3))
        preview = self.post(data)
        row = self.rows(preview)['A']
        self.assertEqual((row['action'], row['employee_code']), ('update', '22153-1'))
        self.assertIn('An older leave ledger under 22153 is left unchanged.', row['notes'])
        self.post(data, mode='apply', file_hash=preview.data['file_hash'])
        canonical.refresh_from_db()
        stray.refresh_from_db()
        self.assertEqual((canonical.carryforward, stray.carryforward), (3, 0))
        self.assertEqual(EmployeeLeaveRecord.objects.filter(year=2026).count(), 2)

    def test_joining_date_comes_from_the_sheet(self):
        self.employee('22001', joined=date(2026, 8, 25))
        record = self.ledger(code='22001', joined=date(2026, 8, 25))
        data = workbook(dict(title='A', number=22001, carry=0))
        preview = self.post(data)
        self.assertIn('Joining date set to 01 Jan 2020 (was 25 Aug 2026).', self.rows(preview)['A']['notes'])
        self.post(data, mode='apply', file_hash=preview.data['file_hash'])
        record.refresh_from_db()
        self.assertEqual(record.joining_date, date(2020, 1, 1))
        self.assertGreater(record.total_earned, Decimal('20'))

    def test_earned_days_set_on_the_sheet_are_kept(self):
        """Unpaid leave in March: the sheet earns nothing that month, and a recompute keeps it."""
        self.employee('22001')
        record = self.ledger(code='22001')
        book = openpyxl.Workbook()
        book.remove(book.active)
        book.create_sheet('RAD - Summary Final').append(['Employee Number'])
        book['RAD - Summary Final'].append([22001])
        ws = sheet(book, 'A', 22001, 0)
        for row in range(11, 23):
            ws.cell(row, 2, 0 if row == 13 else 1.8333)
        data = BytesIO()
        book.save(data)
        preview = self.post(data.getvalue())
        self.assertIn('Earned days kept as on the sheet for Mar.', self.rows(preview)['A']['notes'])
        self.post(data.getvalue(), mode='apply', file_hash=preview.data['file_hash'])
        record.refresh_from_db()
        self.assertEqual(record.monthly_breakdown.get(month=3).earned, 0)
        before = record.total_earned
        compute_accrual_for_record(record, 2026)
        record.refresh_from_db()
        self.assertEqual(record.total_earned, before)

    def test_identity_alias_matches_the_employee(self):
        person = self.employee('XAVIER.NADAR')
        EmployeeIdentityAlias.objects.create(employee=person, source='payroll', identifier_type='employee_number',
                                             value='22416')
        preview = self.post(workbook(dict(title='A', number=22416, carry=1)))
        self.assertEqual(self.rows(preview)['A']['employee_code'], 'XAVIER.NADAR')
        self.assertEqual(self.rows(preview)['A']['action'], 'create')

    def test_unsafe_sheets_are_left_out_with_a_reason(self):
        self.employee('22010')
        self.employee('22011', status='suspended')
        self.employee('22012')
        data = workbook(
            dict(title='No number', number='Senior Engineer', carry=1),
            dict(title='Dup 1', number=22010, carry=1), dict(title='Dup 2', number=22010, carry=2),
            dict(title='Unknown', number=29999, carry=1),
            dict(title='Suspended', number=22011, carry=1),
            dict(title='Old year', number=22012, carry=1, year=2025),
        )
        rows = self.rows(self.post(data))
        reasons = {title: row['reason'] for title, row in rows.items()}
        self.assertNotIn('RAD - Summary Final', rows)
        self.assertTrue(all(row['action'] == 'skip' for row in rows.values()))
        self.assertIn('No employee number', reasons['No number'])
        self.assertIn('is on 2 sheets', reasons['Dup 1'])
        self.assertIn('No employee with number 29999', reasons['Unknown'])
        self.assertIn('suspended', reasons['Suspended'])
        self.assertIn('No "Year 2026" section', reasons['Old year'])

    def test_employee_without_branch_gets_the_workbook_branch(self):
        self.employee('22013', branch='')
        data = workbook(dict(title='A', number=22013, carry=1))
        preview = self.post(data)
        self.assertEqual(self.rows(preview)['A']['action'], 'create')
        self.post(data, mode='apply', file_hash=preview.data['file_hash'])
        self.assertEqual(EmployeeLeaveRecord.objects.get(employee_code='22013').branch, 'RAD')

    def test_sheet_missing_from_the_summary_is_left_out(self):
        self.employee('22001')
        self.employee('22002')
        rows = self.rows(self.post(workbook(dict(title='A', number=22001, carry=1),
                                            dict(title='B', number=22002, carry=1, listed=False))))
        self.assertEqual(rows['A']['action'], 'create')
        self.assertIn('Not on the summary sheet', rows['B']['reason'])

    def test_year_section_found_where_it_is(self):
        self.employee('22001')
        rows = self.rows(self.post(workbook(dict(title='A', number=22001, carry=4, offset=3))))
        self.assertEqual((rows['A']['action'], rows['A']['carryforward']), ('create', '4.00'))

    def test_carry_forward_limit_skips_only_that_sheet(self):
        self.employee('22001')
        self.employee('22002')
        data = workbook(dict(title='A', number=22001, carry=10, year=2027),
                        dict(title='B', number=22002, carry=10.5, year=2027))
        rows = self.rows(self.post(data, year=2027))
        self.assertEqual(rows['A']['action'], 'create')
        self.assertIn('above the limit', rows['B']['reason'])

    def test_only_hr_managers_can_import(self):
        person = get_user_model().objects.create_user(username='p', email='p@example.test', password='x')
        self.client.force_authenticate(person)
        self.assertEqual(self.post(workbook(dict(title='A', number=1, carry=0))).status_code, 403)

    def test_not_a_workbook(self):
        response = self.post(b'not excel')
        self.assertEqual(response.status_code, 400)
        self.assertIn('could not be opened', response.data['error'])
