"""Read-only payroll reports: monthly company cost with provisions, and Emiratisation.

Nothing here is saved or shown on a payslip, and net pay never changes.
"""
from __future__ import annotations

import csv
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import StringIO

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.hr_core.models import EmployeeMaster
from apps.hr_core.organization import payroll_eligible
from apps.timesheet.identity import norm_code

from ..config import CURRENCY
from ..models import PayrollEmployee
from .company_cost_items import COLUMNS as COST_TYPES, monthly_shares
from .profile_records import certificate_status
from .pay_options import (
    CENT, DAYS_IN_MONTH_PAY, EOS_DAYS_FIRST_YEARS, ZERO, Period, _approved_leave, _is_gcc, _is_national,
    end_of_service_days, service_years,
)

COST_COLUMNS = (('salary', 'Monthly salary'), ('end_of_service', 'End of service set aside'),
                ('leave', 'Leave set aside'), ('company_insurance', 'Company social insurance'),
                *COST_TYPES.items(), ('total', 'Total company cost'), ('end_of_service_total', 'End of service owed at month end'),
                ('leave_total', 'Leave owed at month end'))


def _employed(period):
    people = payroll_eligible(
        PayrollEmployee.objects.filter(is_active=True, employee__isnull=False)).select_related('employee')
    from .work_from_home import with_month_pay
    return [p for p in with_month_pay(people.order_by('full_name'), period.year, period.month)
            if (not p.joining_date or p.joining_date <= period.last) and (not p.leaving_date or p.leaving_date >= period.first)]


def _end_of_service_owed(person, day, unpaid):
    """Set aside from the first day, although nothing is payable before one year."""
    if not person.joining_date or day < person.joining_date or _is_national(person) or _is_gcc(person):
        return ZERO
    away = sum((v for d, v in unpaid.items() if person.joining_date <= d <= day), ZERO)
    years = service_years(person.joining_date, day, away)
    days = years * EOS_DAYS_FIRST_YEARS if years < 1 else end_of_service_days(years)
    return days * person.basic / DAYS_IN_MONTH_PAY


def _leave_days(record, posted, period):
    """(days at the end of the previous month, days at the end of this month)."""
    from apps.payroll.services.leave_accrual import ANNUAL_LEAVE_DAYS, compute_monthly_earned
    rows = {row.month: row for row in record.monthly_breakdown.all()}
    balance, before = record.carryforward, record.carryforward
    for month in range(1, period.month + 1):
        before = balance
        row = rows.get(month)
        balance += compute_monthly_earned(record.joining_date, period.year, month,
                                          record.annual_entitlement or ANNUAL_LEAVE_DAYS, period.last)
        balance -= posted.get(month, ZERO) + (row.taken + row.encashed if row else ZERO)
    return max(before, ZERO), max(balance, ZERO)


def company_costs(year, month, company_rate=None) -> dict:
    from apps.payroll.models import EmployeeLeaveRecord
    from apps.payroll.services.leave_encashment import ENCASHMENT_WORKING_DAYS
    from apps.payroll.services.leave_sync import posted_leave_by_month
    period = Period(year, month, {})
    people = _employed(period)
    records = {r.employee_code: r for r in EmployeeLeaveRecord.objects.filter(
        year=year, employee_code__in=[norm_code(p.employee_no) for p in people]).prefetch_related('monthly_breakdown')}
    posted = posted_leave_by_month(records.values())
    joined = [p.joining_date for p in people if p.joining_date]
    unpaid = _approved_leave('unpaid', min(joined, default=period.first), period.last)
    shares = monthly_shares(period.first, period.last)
    lines = []
    for person in people:
        code, notes = norm_code(person.employee_no), []
        away = unpaid.get(code, {})
        row = {'salary': person.default_gross}
        row['end_of_service_total'] = _end_of_service_owed(person, period.last, away)
        row['end_of_service'] = row['end_of_service_total'] - _end_of_service_owed(
            person, period.first - timedelta(days=1), away)
        record = records.get(code)
        before, after = _leave_days(record, posted.get(record.pk, {}), period) if record else (ZERO, ZERO)
        daily = person.default_gross / ENCASHMENT_WORKING_DAYS
        row['leave'], row['leave_total'] = (after - before) * daily, after * daily
        row['company_insurance'] = (person.default_gross * company_rate / 100
                                    if company_rate and _is_national(person) else ZERO)
        row.update({key: shares.get(person.employee_id, {}).get(key, ZERO) for key in COST_TYPES})
        if record is None:
            notes.append(f'No {year} leave record')
        if person.default_gross <= 0:
            notes.append('No salary saved')
        if person.joining_date is None:
            notes.append('No joining date')
        if (person.joining_date and person.joining_date > period.first) or person.leaving_date:
            notes.append('Joins or leaves: full monthly salary shown')
        row = {key: value.quantize(CENT, rounding=ROUND_HALF_UP) for key, value in row.items()}
        row['total'] = row['salary'] + row['end_of_service'] + row['leave'] + row['company_insurance'] + sum(
            row[key] for key in COST_TYPES)
        lines.append({'employee_no': person.employee_no, 'employee_name': person.full_name, 'notes': notes, **row})
    totals = {key: sum((line[key] for line in lines), ZERO) for key, _ in COST_COLUMNS}
    return {'year': year, 'month': month, 'currency': CURRENCY, 'lines': lines, 'totals': totals,
            'columns': [{'key': key, 'label': label} for key, label in COST_COLUMNS],
            'explanation': 'Uses today’s salaries. Medical, visa and work permit costs are spread over the days they cover. '
                           'End of service is set aside from the first day of work.'}


def _cell(value):
    """Text a spreadsheet will not run as a formula."""
    text = str(value)
    return f"'{text}" if text[:1] in '=+-@\t\r' else text


def company_costs_csv(report) -> str:
    out = StringIO()
    write = csv.writer(out)
    write.writerow(['Employee no.', 'Employee', *(c['label'] for c in report['columns']), 'Notes'])
    for line in report['lines']:
        write.writerow([_cell(line['employee_no']), _cell(line['employee_name']),
                        *(line[c['key']] for c in report['columns']), '; '.join(line['notes'])])
    write.writerow(['', 'Total', *(report['totals'][c['key']] for c in report['columns']), ''])
    return '﻿' + out.getvalue()  # the mark lets Excel read accented names


# Skilled job (u.ae, professional levels of jobs): level 1 to 5 and a monthly salary of at least AED 4,000.
SKILLED_LEVELS = range(1, 6)
SKILLED_MIN_SALARY = Decimal('4000')


def _percent(part, whole) -> str:
    return str((Decimal(100) * part / whole).quantize(CENT, rounding=ROUND_HALF_UP)) if whole else '0.00'


def set_skill_levels(levels) -> int:
    """Save {employee number: level 1 to 9, or None to clear it}. All of them or none."""
    if not isinstance(levels, dict) or not levels:
        raise ValidationError({'detail': 'Change at least one skill level.'})
    if any(level is not None and (type(level) is not int or not 1 <= level <= 9) for level in levels.values()):
        raise ValidationError({'detail': 'Select a skill level from 1 to 9.'})
    people = payroll_eligible(PayrollEmployee.objects.filter(is_active=True, employee__isnull=False))
    ids = dict(people.filter(employee_no__in=levels).values_list('employee_no', 'employee_id'))
    if len(ids) != len(levels):
        raise ValidationError({'detail': 'Someone in the list is no longer on payroll. Reload the page.'})
    with transaction.atomic():
        for level in set(levels.values()):
            EmployeeMaster.objects.filter(pk__in=[ids[code] for code, value in levels.items() if value == level]).update(
                skill_level=level, updated_at=timezone.now())
    return len(ids)


def emiratisation(year, month) -> dict:
    period = Period(year, month, {})

    def count(people):
        total, nationals = len(people), sum(map(_is_national, people))
        return {'total': total, 'nationals': nationals,
                'unknown': sum(not (p.nationality_group or '').strip() for p in people),
                'percent': _percent(nationals, total)}

    def skilled(people):
        """Uses today's level and salary, so it is shown for the selected month only."""
        rows = [p for p in people if p.employee.skill_level in SKILLED_LEVELS and p.default_gross >= SKILLED_MIN_SALARY]
        nationals = sum(map(_is_national, rows))
        return {'skilled': len(rows), 'skilled_nationals': nationals, 'skilled_percent': _percent(nationals, len(rows)),
                'skilled_unverified': sum(certificates.get(p.employee.user_id) != 'verified' for p in rows),
                'no_level': sum(p.employee.skill_level is None for p in people)}

    people = [p for p in _employed(period) if not p.leaving_date or p.leaving_date >= period.last]
    certificates = certificate_status([p.employee.user_id for p in people])
    units = {}
    for person in people:
        units.setdefault((person.employee.business_unit or '').strip() or 'Not set', []).append(person)
    trend = []
    for back in range(5, -1, -1):
        index = year * 12 + month - 1 - back
        day = Period(index // 12, index % 12 + 1, {})
        trend.append({'month': day.tag, **count([
            p for p in _employed(day) if not p.leaving_date or p.leaving_date >= day.last])})
    return {'year': year, 'month': month, 'company': {**count(people), **skilled(people)}, 'trend': trend,
            'units': [{'name': name, **count(rows), **skilled(rows)} for name, rows in sorted(units.items())],
            'levels': [{'value': value, 'label': f'{value}: {label}'} for value, label in EmployeeMaster.SKILL_LEVEL_CHOICES],
            'people': [{'employee_no': p.employee_no, 'employee_name': p.full_name, 'job_title': (p.designation or '').strip(),
                        'skill_level': p.employee.skill_level, 'certificate': certificates.get(p.employee.user_id, '')}
                       for p in people],
            'explanation': 'People on payroll at the end of the month. A job counts as skilled at level 1 to 5 with a monthly '
                           f'salary of at least {CURRENCY} {SKILLED_MIN_SALARY:,}. Certificates come from each profile. Check the final figure with '
                           'MOHRE. People already taken off payroll are missing from earlier months.'}
