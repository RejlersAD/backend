"""4.7 HR Help Desk report: figures per week and month, privacy and files."""
from datetime import datetime
from io import BytesIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pymupdf
from openpyxl import load_workbook

from apps.core.enquiry_workflow import confirm_resolution, submit_feedback
from apps.core.models import Enquiry
from apps.hr_core.models import HRAuditEvent
from apps.hr_core.tests_help_desk import DESK, GENERAL, HelpDeskTestCase
from apps.rbac.models import Module, Permission, RolePermission

REPORT = f'{DESK}report/'
UAE = ZoneInfo('Asia/Dubai')


class HelpDeskReportTests(HelpDeskTestCase):
    """The story: Monday 2 November 2026 is the start of week 45, Monday 9 November of week 46."""

    def at(self, day, hour=9, month=11):
        return patch('django.utils.timezone.now', return_value=datetime(2026, month, day, hour, tzinfo=UAE))

    def do(self, user, enquiry, action, **data):
        response = self.api(user).post(f'{DESK}{enquiry.pk}/{action}/', data, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def report(self, user=None, **params):
        response = self.api(user or self.hr).get(REPORT, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def figures(self, date, period='week', **expected):
        actual = self.report(period=period, date=date)['figures']
        self.assertEqual({key: actual[key] for key in expected}, expected)
        self.assertEqual(actual['opening'] + actual['received'] + actual['reopened'] - actual['handled'], actual['closing'])
        return actual

    def allow_export(self):
        permission, _ = Permission.objects.get_or_create(code='hr_management.export', defaults={
            'module': Module.objects.get(code='hr_management'), 'name': 'export', 'action': 'export'})
        RolePermission.objects.create(role=self.hr_role, permission=permission)

    def story(self):
        with self.at(2):
            self.done = self.submit(subject='SECRET subject', message='SECRET message')
            self.silent = self.submit(hr_topic='visa')
            self.misfiled = self.submit(hr_topic='other')
        with self.at(2, 15):
            self.do(self.hr, self.done, 'reply', body='Looking at it.')
        with self.at(3):
            self.do(self.hr2, self.done, 'resolve', summary='Corrected.')
            self.do(self.hr, self.misfiled, 'pass', team='it_request', reason='Laptop')
        with self.at(4):
            self.done.refresh_from_db()
            submit_feedback(confirm_resolution(self.done, actor=self.employee), rating=4, actor=self.employee)

    def test_week_counts_work_once_and_the_figures_add_up(self):
        self.story()
        with self.at(9):
            f = self.figures('2026-11-05', opening=0, received=3, resolved=1, passed=1, handled=2, closing=1, confirmed=1,
                             replies=1, replies_due=3, replies_on_time=2, overdue=1, rating=4.0, ratings=1)
            self.assertEqual((f['reply_hours'], f['resolve_hours']), (15.0, 24.0))  # 6 and 24 hours
            data = self.report(period='week', date='2026-11-05')
            self.assertEqual(data['period']['label'], 'Week 45, 2 – 8 Nov 2026')
            self.assertEqual({r['name']: (r['resolved'], r['passed'], r['replies']) for r in data['people']},
                             {'Omar Test': (1, 0, 0), 'Hana Test': (0, 1, 1)})
            self.assertEqual([(r['topic'], r['received']) for r in data['topics']],
                             [('Payroll and salary', 1), ('Visa and residency', 1), ('Other HR matter', 1)])
            self.figures('2026-11-09', opening=1, received=0, handled=0, closing=1, overdue=1)

    def test_a_later_reopening_does_not_rewrite_the_past_week(self):
        with self.at(2):
            enquiry = self.submit()
        with self.at(3):
            self.do(self.hr, enquiry, 'resolve', summary='Done')
        with self.at(10):
            enquiry.refresh_from_db()
            confirm_resolution(enquiry, actor=self.employee, accepted=False, comment='Not yet')
        with self.at(12):
            self.do(self.hr, enquiry, 'reply', body='Sorry, checking again.')
        with self.at(16):
            self.figures('2026-11-02', resolved=1, reopened=0, closing=0)
            self.figures('2026-11-10', opening=0, received=0, reopened=1, resolved=0, closing=1)
            self.do(self.hr2, enquiry, 'resolve', summary='Now done')
            self.figures('2026-11-16', opening=1, resolved=1, closing=0)
            self.figures('2026-11-16', period='month', received=1, resolved=1, reopened=0, closing=0)

    def test_weeks_and_months_start_at_midnight_in_the_uae(self):
        with patch('django.utils.timezone.now', return_value=datetime(2026, 11, 30, 23, 30, tzinfo=UAE)):
            self.submit()
        with patch('django.utils.timezone.now', return_value=datetime(2026, 12, 1, 0, 30, tzinfo=UAE)):
            self.submit()
        with self.at(8, month=12):
            self.figures('2026-11-30', period='month', received=1)
            self.figures('2026-12-01', period='month', received=1, opening=1)
            self.figures('2026-12-01', period='week', received=2)

    def test_enquiries_from_another_team_count_from_the_day_hr_received_them(self):
        with self.at(2):
            enquiry = self.submit(inquiry_type='general', service='general')
        with self.at(10):
            self.assertEqual(self.api(self.manager).post(
                f'{GENERAL}{enquiry.pk}/send-to-hr/', {'reason': 'Salary'}, format='json').status_code, 200)
        with self.at(10, 12):
            self.do(self.hr, enquiry, 'reply', body='Hello')
            self.figures('2026-11-02', received=0, closing=0)
            self.assertEqual(self.figures('2026-11-10', received=1, replies_on_time=1)['reply_hours'], 3.0)

    def test_old_enquiry_without_activity_log_and_spam(self):
        with self.at(2):
            old = self.submit()
            spam = self.submit()
        moment = datetime(2026, 11, 4, 9, tzinfo=UAE)
        old.activities.all().delete()
        Enquiry.objects.filter(pk=old.pk).update(status='closed', resolved_at=moment, closed_at=moment)
        Enquiry.objects.filter(pk=spam.pk).update(status='spam')
        with self.at(9):
            self.figures('2026-11-02', received=1, resolved=1, closing=0)

    def test_future_or_unreadable_dates_show_the_current_period(self):
        with self.at(4):
            for value in ('2030-01-01', 'nonsense', ''):
                data = self.report(period='week', date=value)
                self.assertEqual((data['period']['date'], data['period']['partial'], data['next']), ('2026-11-02', True, None))
            self.assertEqual(self.report(period='week', date='2026-10-28')['next'], '2026-11-02')

    def test_only_hr_staff_open_the_report_and_export_needs_the_export_grant(self):
        for user in (self.head, self.manager, self.employee):
            self.assertEqual(self.api(user).get(REPORT).status_code, 403)
            self.assertEqual(self.api(user).get(f'{REPORT}pdf/').status_code, 403)
        self.assertFalse(self.report()['can_export'])
        self.assertEqual(self.api(self.hr).get(f'{REPORT}pdf/').status_code, 403)
        self.allow_export()
        self.assertTrue(self.report()['can_export'])
        self.assertEqual(self.api(self.head).get(f'{REPORT}xlsx/').status_code, 403)

    def test_files_prove_the_work_without_naming_the_employee(self):
        self.allow_export()
        self.hr2.first_name = '=HYPERLINK("x")'
        self.hr2.save(update_fields=['first_name'])
        self.story()
        with self.at(9):
            client = self.api(self.hr)
            pdf = client.get(f'{REPORT}pdf/', {'period': 'week', 'date': '2026-11-02'})
            xlsx = client.get(f'{REPORT}xlsx/', {'period': 'month', 'date': '2026-11-02'})
        self.assertEqual(pdf['Content-Disposition'], 'attachment; filename="HR-Help-Desk-Report-2026-W45.pdf"')
        self.assertEqual(xlsx['Content-Disposition'], 'attachment; filename="HR-Help-Desk-Report-2026-11.xlsx"')
        text = ''.join(page.get_text() for page in pymupdf.open(stream=pdf.content, filetype='pdf'))
        book = load_workbook(BytesIO(xlsx.content))
        self.assertEqual(book.sheetnames, ['Summary', 'By week', 'By month', 'Tickets'])
        cells = [cell for sheet in book for row in sheet.iter_rows() for cell in row]
        self.assertNotIn('f', {cell.data_type for cell in cells})
        sheet_text = ' '.join(str(cell.value) for cell in cells)
        for content in (text, sheet_text):
            self.assertIn(self.done.reference, content)
            self.assertIn('Payroll and salary', content.replace('\n', ' '))
            for private in ('SECRET', 'Sara', self.employee.email):
                self.assertNotIn(private, content)
        self.assertEqual(HRAuditEvent.objects.filter(action='help_desk_report_exported', actor=self.hr).count(), 2)
