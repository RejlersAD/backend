"""Keep annual leave ledgers aligned with the canonical employee master."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.db import transaction

from apps.hr_core.models import EmployeeIdentityAlias, EmployeeMaster
from apps.payroll.models import EmployeeLeaveRecord, LeaveRequest
from apps.payroll.services.leave_accrual import compute_accrual_for_record
from apps.payroll.services.leave_sync import leave_days_by_month
from apps.timesheet.identity import norm_code


ELIGIBLE_EMPLOYMENT_STATUSES = ('active', 'probation', 'notice_period')
SUPPORTED_BRANCHES = ('RAD', 'RIN')
CANONICAL_SOURCE = 'canonical-workforce'


def _employee_code(employee: EmployeeMaster) -> str:
    """Return the canonical code used by payroll, leave and biometrics."""
    return norm_code(
        employee.employee_code
        or employee.emp_code
        or employee.employee_number
    )


def _employee_name(employee: EmployeeMaster) -> str:
    return ' '.join(
        part.strip()
        for part in (employee.first_name or '', employee.last_name or '')
        if part and part.strip()
    ) or _employee_code(employee)


def former_employee_codes() -> set[str]:
    """Codes that belong only to people who no longer work here (suspended or exited).

    A code also held by a current employee, such as a duplicate record's number,
    is not returned. Codes that match nobody are left for HR to see.
    """
    current, former = set(), set()
    rows = EmployeeMaster.objects.values_list(
        'employment_status', 'employee_code', 'emp_code', 'employee_number')
    for status, *codes in rows.iterator():
        group = current if status in ELIGIBLE_EMPLOYMENT_STATUSES else former
        group.update(norm_code(code) for code in codes if code)
    aliases = EmployeeIdentityAlias.objects.filter(
        identifier_type__in=('employee_number', 'employee_code'),
    ).values_list('employee__employment_status', 'value')
    for status, code in aliases.iterator():
        (current if status in ELIGIBLE_EMPLOYMENT_STATUSES else former).add(norm_code(code))
    return former - current


def own_leave_code(user) -> str | None:
    """Ledger code for a signed-in user: employee master first, then profile.

    Ledgers are created with the employee master's code. An RBAC profile may
    still hold another identifier (such as the biometric number), so the profile
    is used only when the account is not linked to an employee master record.
    """
    employee = EmployeeMaster.objects.filter(user=user).first()
    if employee:
        return _employee_code(employee) or None
    profile = getattr(user, 'rbac_profile', None)
    return norm_code(profile.employee_id) or None if profile else None


def _approved_annual_days(code: str, year: int) -> Decimal:
    requests = LeaveRequest.objects.filter(
        employee_code=code, status='APPROVED', leave_type__category='annual',
        start_date__lte=date(year, 12, 31), end_date__gte=date(year, 1, 1),
    )
    return sum((sum(months.values(), Decimal('0'))
                for _, months in leave_days_by_month(requests, year)), Decimal('0'))


def ensure_canonical_leave_records(year: int, employee_code: str | None = None) -> int:
    """Create missing annual leave ledgers from ``EmployeeMaster``.

    Existing imported ledgers are never updated, so historical balances and
    workbook-sourced transactions remain authoritative. Employees whose legal
    branch is not yet classified as RAD/RIN are intentionally skipped instead
    of guessing the wrong policy/entity.
    """
    employees = EmployeeMaster.objects.filter(
        employment_status__in=ELIGIBLE_EMPLOYMENT_STATUSES,
        branch__in=SUPPORTED_BRANCHES,
    )
    if employee_code:
        code = norm_code(employee_code)
        employees = employees.filter(employee_code=code)

    employee_rows = [
        (employee, _employee_code(employee))
        for employee in employees.iterator()
    ]
    employee_rows = [(employee, code) for employee, code in employee_rows if code]
    existing_codes = set(
        EmployeeLeaveRecord.objects.filter(
            year=year,
            employee_code__in=[code for _, code in employee_rows],
        ).values_list('employee_code', flat=True)
    )

    created_count = 0
    for employee, code in employee_rows:
        if code in existing_codes:
            continue

        with transaction.atomic():
            record, created = EmployeeLeaveRecord.objects.get_or_create(
                employee_code=code,
                year=year,
                defaults={
                    'employee_name': _employee_name(employee),
                    'department': employee.department or None,
                    'job_title': (
                        employee.job_title_uae
                        or employee.designation
                        or employee.job_title_finland
                        or None
                    ),
                    'joining_date': employee.join_date,
                    'branch': employee.branch,
                    'source_file': CANONICAL_SOURCE,
                },
            )
            if created:
                # Leave approved before this ledger existed could not post to it.
                approved = _approved_annual_days(code, year)
                if approved:
                    record.total_taken = approved
                    record.save(update_fields=['total_taken'])
                compute_accrual_for_record(record, target_year=year, dry_run=False)
                created_count += 1
                existing_codes.add(code)

    return created_count
