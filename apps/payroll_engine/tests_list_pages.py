"""Long payroll lists: every record is on exactly one page. Every person here is made up."""
from unittest.mock import patch

from rest_framework.pagination import PageNumberPagination

from apps.hr_core.models import EmployeeMaster

from .models import PayrollAdjustment, PayrollRun, Payslip
from .tests_pay_options import API, PayOptionTestCase


class ListPageTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        self.people = [self.person(f'P{number:03}') for number in range(23)]
        EmployeeMaster.objects.update(payroll_full_name='Same Name', payroll_enabled=True)

    def ids(self, path):
        found, page = [], 1
        with patch.object(PageNumberPagination, 'page_size', 5):
            while True:
                response = self.hr.get(f'{API}{path}/', {'page': page})
                self.assertEqual(response.status_code, 200, response.content)
                found += [str(row['id']) for row in response.data['results']]
                if not response.data['next']:
                    return found
                page += 1

    def check(self, path, expected):
        found = self.ids(path)
        self.assertEqual(len(found), len(set(found)))
        self.assertEqual(set(found), {str(pk) for pk in expected})

    def test_employees_with_the_same_name_are_each_listed_once(self):
        self.check('employees', EmployeeMaster.objects.values_list('pk', flat=True))

    def test_payslips_and_adjustments_are_each_listed_once(self):
        run = PayrollRun.objects.create(year=2026, month=1)
        Payslip.objects.bulk_create([
            Payslip(run=run, employee_id=person.pk, snapshot_full_name='Same Name') for person in self.people])
        PayrollAdjustment.objects.bulk_create([
            PayrollAdjustment(employee_id=self.people[0].pk, target_year=2026, target_month=1, kind='earning',
                              component_code='other', label='Sample', amount=1) for _ in range(12)])
        self.check('payslips', Payslip.objects.values_list('pk', flat=True))
        self.check('adjustments', PayrollAdjustment.objects.values_list('pk', flat=True))
