"""Safe import of the HR annual leave workbook (one sheet per employee).

``build_plan`` reads the workbook and decides, sheet by sheet, what would
happen. ``preview`` runs the whole import inside a transaction that is rolled
back, so the balances it shows are exactly the ones ``apply`` will save.

Rules
-----
* A sheet is matched to a person through the employee master (employee
  number, employee code, legacy code or a recorded identity alias), and the
  leave ledger used is the one under that person's canonical leave code, so
  no second ledger is created for someone whose RADAI code is written
  differently.
* Sheets that cannot be matched safely (no employee number, a number used on
  more than one sheet, no "Year <year>" section, no active employee record)
  are left out and listed with the reason. Nothing is guessed from names.
* When the workbook has a summary sheet (A1 "Employee Number"), it lists the
  current staff: a sheet whose number is not on it is left out.
* The workbook sets the carry forward, the leave taken and encashed per
  month, and the joining date on the leave ledger (E1), which RADAI uses to
  work out earned days. Where a month's earned days on the sheet differ from
  that (unpaid leave, a part month), the sheet's figure is kept for that month.
* Annual leave approved in RADAI that the workbook does not show is kept: per
  month, the larger of the workbook figure and RADAI's approved days counts.
"""
from __future__ import annotations

import hashlib
import warnings
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q

from apps.hr_core.models import EmployeeIdentityAlias, EmployeeMaster
from apps.payroll.models import EmployeeLeaveMonthly, EmployeeLeaveRecord, LeaveRequest
from apps.payroll.services.leave_accrual import (
    ANNUAL_LEAVE_DAYS, carryforward_exceeds_limit, compute_accrual_for_record, compute_monthly_earned,
)
from apps.payroll.services import leave_accrual
from apps.payroll.services.leave_sync import leave_days_by_month
from apps.payroll.services.leave_workforce_sync import (
    ELIGIBLE_EMPLOYMENT_STATUSES, SUPPORTED_BRANCHES, _employee_code, _employee_name,
)

SOURCE_PREFIX = 'workbook:'
HEADER_SEARCH_ROWS = 40          # the "Year <n>" heading is looked for in the first rows
NAME_CELL = (1, 2)               # B1
EMPLOYEE_NUMBER_CELL = (2, 2)    # B2
JOINING_CELL = (1, 5)            # E1
SUMMARY_HEADER = 'employee number'
MONTHS = {'jan': 1, 'january': 1, 'feb': 2, 'february': 2, 'mar': 3, 'march': 3, 'apr': 4, 'april': 4,
          'may': 5, 'jun': 6, 'june': 6, 'jul': 7, 'july': 7, 'aug': 8, 'august': 8, 'sep': 9, 'sept': 9,
          'september': 9, 'oct': 10, 'october': 10, 'nov': 11, 'november': 11, 'dec': 12, 'december': 12}
PLACES = Decimal('0.0001')
ZERO = Decimal('0')
EARNED_TOLERANCE = Decimal('0.05')   # the sheets round a month to 1.83 days


class WorkbookError(ValueError):
    """The file cannot be read as a leave workbook."""


def _dec(value) -> Decimal:
    if value in (None, ''):
        return ZERO
    try:
        return Decimal(str(value)).quantize(PLACES)
    except (InvalidOperation, ValueError):
        return ZERO


def _number(value) -> str | None:
    """The employee number in B2, or None when the cell holds something else (such as a job title)."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    digits = ''.join(ch for ch in text if ch.isdigit())
    if len(digits) >= 4 and len(digits) / max(len(text), 1) >= 0.5:
        return digits
    return None


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_workbook(data: bytes, year: int) -> tuple[list[dict], set[str] | None]:
    """Every sheet that names an employee, with the figures of the ``year`` section,
    and the employee numbers of the summary sheet (None when there is none)."""
    import io
    import openpyxl
    warnings.filterwarnings('ignore', module='openpyxl')
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except Exception as exc:  # noqa: BLE001 - any unreadable upload gets the same answer
        raise WorkbookError('The file could not be opened as an Excel workbook (.xlsx).') from exc
    heading = f'year {year}'
    sheets, summary = [], None
    for ws in workbook.worksheets:
        if str(ws.cell(1, 1).value or '').strip().lower() == SUMMARY_HEADER:
            summary = {number for number in (_number(row[0]) for row in ws.iter_rows(min_row=2, max_col=1, values_only=True))
                       if number}
            continue
        name = str(ws.cell(*NAME_CELL).value or '').strip()
        label = str(ws.cell(1, 1).value or '').strip().lower()
        if not name or label != 'name':
            continue  # summary or helper sheet
        joined = ws.cell(*JOINING_CELL).value
        sheet = {'sheet': ws.title.strip(), 'name': name, 'number': _number(ws.cell(*EMPLOYEE_NUMBER_CELL).value),
                 'joined': joined.date() if isinstance(joined, datetime) else joined if isinstance(joined, date) else None,
                 'found': False, 'carryforward': ZERO, 'months': {}}
        start = next((row for row in range(1, HEADER_SEARCH_ROWS + 1)
                      if str(ws.cell(row, 1).value or '').strip().lower() == heading), None)
        if start is not None:
            # heading, column titles, carry forward, then the twelve months
            carry_row = next((row for row in range(start + 1, start + 4)
                              if str(ws.cell(row, 1).value or '').strip().lower().startswith('carry')), None)
            if carry_row is not None:
                sheet['found'] = True
                sheet['carryforward'] = _dec(ws.cell(carry_row, 5).value)
                for row in range(carry_row + 1, carry_row + 13):
                    month = MONTHS.get(str(ws.cell(row, 1).value or '').strip().lower())
                    if month:
                        sheet['months'][month] = {'earned': _dec(ws.cell(row, 2).value),
                                                  'taken': _dec(ws.cell(row, 3).value),
                                                  'encashed': _dec(ws.cell(row, 4).value)}
        sheets.append(sheet)
    if not sheets:
        raise WorkbookError('No employee sheets were found. Each sheet should have "Name" in A1 and the name in B1.')
    return sheets, summary


def _employees_by_number(numbers):
    """{number: [EmployeeMaster, ...]} through the master's codes and recorded aliases."""
    found = defaultdict(dict)
    numbers = set(numbers)
    if not numbers:
        return {}
    for employee in EmployeeMaster.objects.filter(
            Q(employee_number__in=numbers) | Q(employee_code__in=numbers) | Q(emp_code__in=numbers)):
        for value in (employee.employee_number, employee.employee_code, employee.emp_code):
            if str(value or '').strip() in numbers:
                found[str(value).strip()][employee.pk] = employee
    for alias in EmployeeIdentityAlias.objects.filter(
            identifier_type__in=('employee_number', 'employee_code'), normalized_value__in=numbers,
    ).select_related('employee'):
        found[alias.normalized_value][alias.employee_id] = alias.employee
    return {number: list(people.values()) for number, people in found.items()}


def _approved_by_month(code: str, year: int) -> dict[int, Decimal]:
    requests = LeaveRequest.objects.filter(
        employee_code=code, status='APPROVED', leave_type__category='annual',
        start_date__lte=date(year, 12, 31), end_date__gte=date(year, 1, 1),
    )
    months = defaultdict(lambda: ZERO)
    for _, by_month in leave_days_by_month(requests, year):
        for month, days in by_month.items():
            months[month] += days
    return dict(months)


def build_plan(sheets: list[dict], year: int, summary: set[str] | None = None, branch: str = 'RAD') -> list[dict]:
    counts = defaultdict(int)
    for sheet in sheets:
        if sheet['number']:
            counts[sheet['number']] += 1
    people = _employees_by_number(counts)
    rows = []
    for sheet in sheets:
        row = {'sheet': sheet['sheet'], 'sheet_name': sheet['name'], 'employee_number': sheet['number'],
               'action': 'skip', 'reason': '', 'notes': [], '_sheet': sheet}
        rows.append(row)
        number = sheet['number']
        if not number:
            row['reason'] = 'No employee number on the sheet (cell B2).'
            continue
        if counts[number] > 1:
            row['reason'] = f'Employee number {number} is on {counts[number]} sheets.'
            continue
        if summary is not None and number not in summary:
            row['reason'] = 'Not on the summary sheet (left the company?).'
            continue
        if not sheet['found']:
            row['reason'] = f'No "Year {year}" section with a carry forward row.'
            continue
        matches = people.get(number, [])
        if not matches:
            row['reason'] = f'No employee with number {number} in RADAI.'
            continue
        if len(matches) > 1:
            row['reason'] = f'More than one RADAI employee has number {number}.'
            continue
        employee = matches[0]
        code = _employee_code(employee)
        row.update(employee_code=code, employee_name=_employee_name(employee), _employee=employee)
        if employee.employment_status not in ELIGIBLE_EMPLOYMENT_STATUSES:
            row['reason'] = f'RADAI employee status is "{employee.employment_status}".'
            continue
        if carryforward_exceeds_limit(sheet['carryforward'], year):
            row['reason'] = f'Carry forward of {sheet["carryforward"]:.2f} days is above the limit for {year}.'
            continue
        record = EmployeeLeaveRecord.objects.filter(employee_code=code, year=year).first()
        row['_branch'] = employee.branch if employee.branch in SUPPORTED_BRANCHES else branch
        if record is None and employee.branch not in SUPPORTED_BRANCHES:
            row['notes'].append(f'No branch on the employee record: the leave record is created under {branch}.')
        row['action'] = 'update' if record else 'create'
        row['_record'] = record
        if code != number:
            row['notes'].append(f'RADAI leave code is {code}.')
            if EmployeeLeaveRecord.objects.filter(employee_code=number, year=year).exists():
                row['notes'].append(f'An older leave ledger under {number} is left unchanged.')
        current = record.joining_date if record else employee.join_date
        if sheet['joined'] and sheet['joined'] != current:
            row['notes'].append(f"Joining date set to {sheet['joined']:%d %b %Y}"
                                + (f" (was {current:%d %b %Y})." if current else '.'))
    return rows


def _apply_row(row: dict, year: int) -> None:
    sheet, employee, record = row['_sheet'], row['_employee'], row.get('_record')
    code = row['employee_code']
    if record is None:
        record = EmployeeLeaveRecord.objects.create(
            employee_code=code, year=year, employee_name=_employee_name(employee),
            department=employee.department or None,
            job_title=employee.job_title_uae or employee.designation or employee.job_title_finland or None,
            joining_date=employee.join_date, branch=row['_branch'],
        )
    else:
        record = EmployeeLeaveRecord.objects.select_for_update().get(pk=record.pk)
    row['before'] = None if row['action'] == 'create' else record.leave_balance
    approved = _approved_by_month(code, year)
    if sheet['joined']:
        record.joining_date = sheet['joined']
    today = leave_accrual.accrual_today()
    last_month = 12 if year < today.year else today.month if year == today.year else 0
    entitlement = record.annual_entitlement or ANNUAL_LEAVE_DAYS
    taken_total = encashed_total = extra = ZERO
    set_by_hr = []
    for month in range(1, 13):
        figures = sheet['months'].get(month, {'earned': None, 'taken': ZERO, 'encashed': ZERO})
        override = None
        if month <= last_month and figures.get('earned') is not None:
            usual = compute_monthly_earned(record.joining_date, year, month, entitlement, today)
            if abs(figures['earned'] - usual) > EARNED_TOLERANCE:
                override = figures['earned']
                set_by_hr.append(month)
        EmployeeLeaveMonthly.objects.update_or_create(
            record=record, month=month,
            defaults={'taken': figures['taken'], 'encashed': figures['encashed'], 'earned_override': override},
        )
        taken_total += figures['taken']
        encashed_total += figures['encashed']
        kept = approved.get(month, ZERO) - figures['taken']
        if kept > 0:
            extra += kept
    if extra:
        row['notes'].append(f'Keeps {extra.normalize():f} day(s) approved in RADAI that the sheet does not show.')
    if set_by_hr:
        names = ', '.join(date(year, month, 1).strftime('%b') for month in set_by_hr)
        row['notes'].append(f'Earned days kept as on the sheet for {names}.')
    record.carryforward = sheet['carryforward']
    # Monthly rows hold the workbook; the record also holds leave posted by RADAI approvals.
    record.total_taken = taken_total + extra
    record.total_encashed = encashed_total
    record.source_file = (SOURCE_PREFIX + row['_file_name'])[:500]
    record.save(update_fields=['carryforward', 'joining_date', 'total_taken', 'total_encashed', 'source_file'])
    result = compute_accrual_for_record(record, target_year=year, dry_run=False)
    row['after'] = Decimal(str(result['leave_balance'])).quantize(PLACES)
    row['carryforward'] = sheet['carryforward']
    row['taken'] = record.total_taken


def _run(data: bytes, file_name: str, year: int, branch: str) -> dict:
    sheets, summary = read_workbook(data, year)
    rows = build_plan(sheets, year, summary, branch)
    for row in rows:
        row['_file_name'] = file_name
        if row['action'] != 'skip':
            _apply_row(row, year)
    return _summary(rows, data, year)


def _number_text(value):
    return None if value is None else f'{Decimal(value).quantize(Decimal("0.01")):f}'


def _summary(rows, data, year):
    public = []
    for row in rows:
        public.append({
            'sheet': row['sheet'], 'employee_number': row['employee_number'],
            'employee_code': row.get('employee_code'), 'employee_name': row.get('employee_name') or row['sheet_name'],
            'action': row['action'], 'reason': row['reason'], 'notes': row['notes'],
            'before': _number_text(row.get('before')), 'after': _number_text(row.get('after')),
            'carryforward': _number_text(row.get('carryforward')), 'taken': _number_text(row.get('taken')),
        })
    count = lambda action: sum(1 for row in rows if row['action'] == action)  # noqa: E731
    return {'year': year, 'file_hash': file_hash(data), 'sheets': len(rows), 'update': count('update'),
            'create': count('create'), 'skip': count('skip'), 'rows': public}


def preview(data: bytes, file_name: str, year: int, branch: str = 'RAD') -> dict:
    """What ``apply`` would do, worked out for real and then rolled back."""
    with transaction.atomic():
        result = _run(data, file_name, year, branch)
        transaction.set_rollback(True)
    return result


def apply(data: bytes, file_name: str, year: int, expected_hash: str, branch: str = 'RAD') -> dict:
    """Save the import. Refused unless the file is the one that was previewed."""
    if not expected_hash or expected_hash != file_hash(data):
        raise WorkbookError('This is not the file that was previewed. Preview it again before saving.')
    with transaction.atomic():
        return _run(data, file_name, year, branch)

