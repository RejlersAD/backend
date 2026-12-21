"""Open a new annual leave year: settle what each employee brings from the last one.

Every year has its own ``EmployeeLeaveRecord``, so a new year already starts with
nothing taken or encashed. The one open question is the carry forward, which is
all this service changes. The closed year, leave requests and accrual are left
as they are; other leave types hold no balance and are counted per calendar year.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import F

from apps.hr_core.models import EmployeeMaster
from apps.payroll.models import EmployeeLeaveMonthly, EmployeeLeaveRecord
from apps.payroll.services import leave_accrual
from apps.payroll.services.leave_workforce_sync import (
    ELIGIBLE_EMPLOYMENT_STATUSES, SUPPORTED_BRANCHES, _employee_code, _employee_name, ensure_canonical_leave_records,
)
from apps.timesheet.identity import norm_code

CARRY, ZERO = 'carry', 'zero'
AUDIT_RESOURCE = 'LeaveYearOpening'
CHANGE, SAME, KEPT = 'change', 'same', 'kept'


class LeaveYearError(ValueError):
    """The requested opening cannot be previewed or run."""


def default_year():
    """The year to open next: the coming one in December, otherwise the current one."""
    today = leave_accrual.accrual_today()
    year = today.year + 1 if today.month == 12 else today.year
    return max(year, leave_accrual.CARRYFORWARD_LIMIT_FROM_YEAR)


def can_open(year):
    """Only the running year: last year's balance is final once it has ended."""
    return year == leave_accrual.accrual_today().year and year >= leave_accrual.CARRYFORWARD_LIMIT_FROM_YEAR


def _closing_balance(record):
    """Balance on 31 December, even if the stored total has not been refreshed since."""
    from datetime import date
    result = leave_accrual.compute_accrual_for_record(
        record, record.year, dry_run=True, reference_date=date(record.year, 12, 31))
    return leave_accrual._dec(result['leave_balance'])


def _plan(year, mode, replace, employee_code, lock=False):
    records = EmployeeLeaveRecord.objects.filter(year__in=(year - 1, year)).order_by('pk')
    masters = EmployeeMaster.objects.filter(
        employment_status__in=ELIGIBLE_EMPLOYMENT_STATUSES, branch__in=SUPPORTED_BRANCHES)
    if employee_code:
        employee_code = norm_code(employee_code)
        records = records.filter(employee_code=employee_code)
        masters = masters.filter(employee_code=employee_code)
    if lock:
        records = records.select_for_update()
    last, new = {}, {}
    for record in records:
        if record.employee_code:
            (new if record.year == year else last)[record.employee_code] = record
    names = {_employee_code(employee): _employee_name(employee) for employee in masters}
    names.pop('', None)
    names.update({code: record.employee_name for code, record in new.items()})

    rows = []
    for code, name in names.items():
        closing = _closing_balance(last[code]) if code in last else Decimal('0')
        # Days owed by the employee are carried in full; only unused leave is capped.
        target = min(closing, Decimal(leave_accrual.MAX_CARRYFORWARD_DAYS)) if mode == CARRY else Decimal('0')
        target = leave_accrual._dec(target)
        current = new[code].carryforward if code in new else Decimal('0')
        if current == target:
            status = SAME
        elif current and not replace:
            status, target = KEPT, current  # HR already entered a figure for this employee
        else:
            status = CHANGE
        rows.append({
            'record': new.get(code), 'employee_code': code, 'employee_name': name, 'closing': closing,
            'current': current, 'opening': target, 'not_carried': max(closing - target, Decimal('0')), 'status': status,
        })
    rows.sort(key=lambda row: row['employee_name'].casefold())
    left_out = sorted((record.employee_name for code, record in last.items() if code not in names), key=str.casefold)
    return rows, left_out


def _last_opening(year):
    from apps.rbac.models import AuditLog
    entry = AuditLog.objects.filter(
        resource_type=AUDIT_RESOURCE, resource_repr__startswith=str(year), success=True,
    ).select_related('user').order_by('-timestamp').first()
    return entry and {
        'at': entry.timestamp.isoformat(), 'mode': entry.metadata.get('mode'), 'changed': len(entry.changes),
        'by': (entry.user.get_full_name() if entry.user else '') or entry.user_email,
    }


def _summary(year, mode, rows, left_out):
    return {
        'year': year, 'mode': mode, 'limit': leave_accrual.MAX_CARRYFORWARD_DAYS, 'can_open': can_open(year),
        'employees': len(rows),
        'changes': sum(row['status'] == CHANGE for row in rows),
        'kept': sum(row['status'] == KEPT for row in rows),
        'opening_days': float(sum((row['opening'] for row in rows), Decimal('0'))),
        'not_carried_days': float(sum((row['not_carried'] for row in rows), Decimal('0'))),
        'left_out': left_out,
        'rows': [{key: float(value) if isinstance(value, Decimal) else value
                  for key, value in row.items() if key != 'record'} for row in rows],
    }


def _validate(year, mode):
    if mode not in (CARRY, ZERO):
        raise LeaveYearError('Choose whether unused days are carried forward or start from zero.')
    first, upcoming = leave_accrual.CARRYFORWARD_LIMIT_FROM_YEAR, leave_accrual.accrual_today().year + 1
    if not first <= year <= max(first, upcoming):
        raise LeaveYearError(f'The {year} leave year cannot be opened here.')


def preview(year, mode=CARRY, replace=False, employee_code=None):
    """What opening ``year`` would do. Writes nothing."""
    _validate(year, mode)
    return {**_summary(year, mode, *_plan(year, mode, replace, employee_code)), 'last_opening': _last_opening(year)}


def open_year(year, user, mode=CARRY, replace=False, employee_code=None, ip_address=None):
    """Set the carry forward of ``year``; all employees succeed or none do."""
    from apps.rbac.utils import create_audit_log
    _validate(year, mode)
    if not can_open(year):
        raise LeaveYearError(f'The {year} leave year can only be opened during {year}.')
    ensure_canonical_leave_records(year, employee_code)
    with transaction.atomic():
        rows, left_out = _plan(year, mode, replace, employee_code, lock=True)
        if not rows:
            raise LeaveYearError('No matching employee has a leave record for this year.')
        changes = {}
        for row in rows:
            if row['status'] != CHANGE:
                continue
            # Every balance of the year starts from the carry forward, so all move by the same days.
            shift = row['opening'] - row['current']
            EmployeeLeaveRecord.objects.filter(pk=row['record'].pk).update(
                carryforward=row['opening'], leave_balance=F('leave_balance') + shift)
            EmployeeLeaveMonthly.objects.filter(record=row['record']).update(balance=F('balance') + shift)
            changes[row['employee_code']] = {'before': str(row['current']), 'after': str(row['opening'])}
        create_audit_log(
            user=user, action='update', resource_type=AUDIT_RESOURCE, resource_repr=f'{year} annual leave year',
            changes=changes, ip_address=ip_address,
            metadata={'mode': mode, 'replace': replace, 'employee_code': employee_code or '', 'employees': len(rows)})
    return {**_summary(year, mode, rows, left_out), 'last_opening': _last_opening(year)}
