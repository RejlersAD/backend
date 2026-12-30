"""Work From Home: people who are paid basic salary only, from a date and optionally until a date.

The saved salary never changes. These functions only decide how much of the allowances belongs to
a month, and payroll uses that instead of the full allowances. Overtime, bonuses, salary
differences and deductions are separate payslip items and are not touched.

A month that is only partly worked from home keeps the allowances for its other working days.
Single approved Work From Home days are leave requests and do not change pay.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.hr_core.organization import payroll_eligible

from .. import catalog
from ..config import COMPENSATION_MAX_AHEAD_MONTHS, CURRENCY
from ..models import PayrollEmployee, PayrollRun, Payslip, WorkFromHomePeriod
from .compensation import _date, _label, _month_end, _month_start, _name, _person, closed_reason
from .pay_options import CENT, ZERO, working_days

ALLOWANCES = ('housing', 'transport', 'home_leave')
FULL = (1, 1)


def _fail(message):
    raise ValidationError({'detail': message})


def _live(**filters):
    return WorkFromHomePeriod.objects.filter(cancelled_at__isnull=True, **filters)


# ── Used wherever payroll needs the salary of a month ────────────────────────

def _share(periods, joined, left, first, last) -> tuple:
    """(working days at home, working days employed) in the month."""
    start, end = max(filter(None, (joined, first))), min(filter(None, (left, last)))
    if start > end or not working_days(start, end):
        start, end = first, last
    home = 0
    for period in periods:
        begins, ends = max(period.start_date, start), min(period.end_date or end, end)
        if begins <= ends:
            home += working_days(begins, ends)
    return home, working_days(start, end)


def month_shares(year, month, employee_id=None) -> dict:
    """{employee id: (days at home, days employed)} for everyone at home during this month."""
    first = date(year, month, 1)
    last = _month_end(first)
    rows = _live(start_date__lte=last).filter(Q(end_date__isnull=True) | Q(end_date__gte=first))
    if employee_id is not None:
        rows = rows.filter(employee_id=employee_id)
    grouped = {}
    for row in rows.select_related('employee'):
        grouped.setdefault(row.employee_id, []).append(row)
    shares = {pk: _share(periods, periods[0].employee.join_date, periods[0].employee.exit_date, first, last)
              for pk, periods in grouped.items()}
    return {pk: share for pk, share in shares.items() if share[0]}


def payable(salary, share) -> dict:
    """The salary with the allowances reduced to the days not worked from home."""
    if not share:
        return dict(salary)
    home, days = share
    return {**salary, **{name: (Decimal(salary[name] or 0) * (days - home) / days).quantize(
        CENT, rounding=ROUND_HALF_UP) for name in ALLOWANCES}}


def _saved(person) -> dict:
    return {name: getattr(person, name) or ZERO for name in ('basic', *ALLOWANCES)}


def month_salaries(salaries, people, year, month) -> dict:
    """Add basic-only pay to the salaries the payroll run uses for this month."""
    shares = month_shares(year, month)
    if not shares:
        return salaries
    return {**salaries, **{person.pk: payable(salaries.get(person.pk) or _saved(person), shares[person.pk])
                           for person in people if person.pk in shares}}


def with_month_pay(people, year, month) -> list:
    """The same people, carrying this month's pay in memory only. Never save these objects."""
    people, shares = list(people), month_shares(year, month)
    for person in people:
        if person.pk in shares:
            for name, value in payable(_saved(person), shares[person.pk]).items():
                setattr(person, name, value)
    return people


def allowances_to_keep(employee_id, salary, given) -> dict:
    """Saved allowances that an imported payroll file must not overwrite.

    A payroll file downloaded from RADAI shows the reduced allowances. Importing it again would
    otherwise save them as the person's normal salary.
    """
    shares = {FULL}
    periods = list(_live(employee_id=employee_id))
    for period in periods:
        for day in filter(None, (period.start_date, period.end_date)):
            shares.add(month_shares(day.year, day.month, employee_id).get(employee_id, FULL))
    kept = {name: Decimal(salary[name] or 0) for name in ALLOWANCES}
    reduced = [payable(salary, share) for share in shares]
    if periods and any(all(Decimal(given[name] or 0) == one[name] for name in ALLOWANCES) for one in reduced):
        return kept
    return {}


# ── Recording ────────────────────────────────────────────────────────────────

def _require_open(start, end, advice) -> None:
    """Refuse a change to months whose payroll is already approved. ``advice`` gets that month's end."""
    approved = [date(run.year, run.month, 1) for run in PayrollRun.objects.select_for_update().exclude(
        status=catalog.Status.DRAFT)]
    touched = [first for first in approved if _month_end(first) >= start and (end is None or first <= end)]
    if touched:
        latest = max(touched)
        _fail(f'The {_label(latest)} payroll is already approved, so its pay cannot change. {advice(_month_end(latest))}')


def _day(value) -> str:
    return f'{value.day} {value:%b %Y}'


def _check(person, user) -> None:
    reason = closed_reason(person, user)
    if reason:
        _fail(reason)


@transaction.atomic
def add_period(data, *, user) -> tuple:
    """(period, created). The same reference sent twice is saved once."""
    try:
        reference = uuid.UUID(str(data.get('reference') or ''))
        employee_id = uuid.UUID(str(data.get('employee_id') or ''))
    except ValueError:
        _fail('Select an employee.' if data.get('reference') else 'Reload the page and try again.')
    person = _person(employee_id, lock=True)
    if person is None:
        _fail('Select a person on payroll.')
    saved = WorkFromHomePeriod.objects.filter(reference=reference).first()
    if saved is not None:
        if saved.employee_id != person.pk:
            _fail('Reload the page and try again.')
        return saved, False
    _check(person, user)
    start = _date(data.get('start_date'), 'start date')
    end = _date(data['end_date'], 'end date') if data.get('end_date') else None
    if end and end < start:
        _fail('The end date is before the start date.')
    if _month_start(start) > _month_start(timezone.localdate(), COMPENSATION_MAX_AHEAD_MONTHS):
        _fail(f'The start date is more than {COMPENSATION_MAX_AHEAD_MONTHS} months ahead.')
    if person.joining_date and start < person.joining_date:
        _fail('The start date is before the joining date.')
    if person.leaving_date and start > person.leaving_date:
        _fail('The start date is after the last working day.')
    if (person.basic or ZERO) <= 0:
        _fail('No basic salary is saved for this person. Add it first, or payroll would pay nothing.')
    clash = _live(employee_id=person.pk).filter(Q(end_date__isnull=True) | Q(end_date__gte=start))
    if end:
        clash = clash.filter(start_date__lte=end)
    if clash.exists():
        _fail('This person is already on Work From Home for some of these dates.')
    _require_open(start, end, lambda last: f'Start on {_day(last + timedelta(days=1))} or later, and correct '
                  'earlier months in Adjustments.')
    return WorkFromHomePeriod.objects.create(
        reference=reference, employee_id=person.pk, start_date=start, end_date=end,
        note=str(data.get('note') or '').strip()[:500], created_by=user), True


def _locked(period_id, user) -> WorkFromHomePeriod:
    employee_id = WorkFromHomePeriod.objects.filter(pk=period_id).values_list('employee_id', flat=True).first()
    if employee_id is None:
        raise LookupError(period_id)
    person = _person(employee_id, lock=True)
    if person.user_id and person.user_id == user.pk:
        _fail('You cannot change your own pay. Ask a colleague in HR to record it.')
    period = WorkFromHomePeriod.objects.get(pk=period_id)
    if period.cancelled_at:
        _fail('This entry was already removed.')
    return period


@transaction.atomic
def end_period(period_id, end, *, user) -> WorkFromHomePeriod:
    """Set the last day at home. Full pay returns the day after."""
    period, end = _locked(period_id, user), _date(end, 'last day')
    if end < period.start_date:
        _fail('The last day is before the start date. Remove the entry instead.')
    if period.end_date and end > period.end_date:
        _fail('This entry already ends earlier. Add a new entry for the extra time.')
    if end != period.end_date:
        _require_open(end + timedelta(days=1), period.end_date,
                      lambda last: f'Choose {_day(last)} or later as the last day.')
        period.end_date, period.ended_by = end, user
        period.save(update_fields=['end_date', 'ended_by', 'updated_at'])
    return period


@transaction.atomic
def remove_period(period_id, *, user) -> WorkFromHomePeriod:
    """Withdraw an entry made by mistake. The record stays for audit."""
    period = _locked(period_id, user)
    _require_open(period.start_date, period.end_date, lambda last: 'Set a last day instead.')
    period.cancelled_at, period.cancelled_by = timezone.now(), user
    period.save(update_fields=['cancelled_at', 'cancelled_by', 'updated_at'])
    return period


# ── What the screen shows ────────────────────────────────────────────────────

def _drafts_to_rebuild() -> dict:
    """{employee id: [(run id, month)]} where a draft payslip does not match Work From Home yet."""
    from .compensation import salary_for_month
    result = {}
    for run in PayrollRun.objects.filter(status=catalog.Status.DRAFT):
        shares = month_shares(run.year, run.month)
        ever = set(WorkFromHomePeriod.objects.values_list('employee_id', flat=True))
        salaries = salary_for_month(run.year, run.month)
        people = {p.pk: p for p in PayrollEmployee.objects.filter(pk__in=ever)}
        for slip in Payslip.objects.filter(run=run, employee_id__in=ever):
            wanted = payable(salaries.get(slip.employee_id) or _saved(people[slip.employee_id]),
                             shares.get(slip.employee_id))
            if any((getattr(slip, name) or ZERO) != Decimal(wanted[name] or 0) for name in ALLOWANCES):
                result.setdefault(slip.employee_id, []).append((run.pk, _label(date(run.year, run.month, 1))))
    return result


def overview(*, user, can_edit) -> dict:
    today = timezone.localdate()
    people = payroll_eligible(PayrollEmployee.objects.filter(
        is_active=True, employee__isnull=False)).order_by('full_name')
    known = {person.pk: person for person in people}
    stale, rebuild, rows = _drafts_to_rebuild(), {}, []
    for period in _live().select_related('employee', 'created_by').order_by('-start_date', '-pk'):
        person = known.get(period.employee_id)
        state = ('ended' if period.end_date and period.end_date < today
                 else 'scheduled' if period.start_date > today else 'active')
        saved = _saved(person) if person else {name: ZERO for name in ('basic', *ALLOWANCES)}
        rows.append({
            'id': period.pk, 'employee_id': str(period.employee_id), 'state': state,
            'employee_no': period.employee.employee_number,
            'employee_name': person.full_name if person else period.employee.payroll_full_name,
            'start_date': period.start_date.isoformat(),
            'end_date': period.end_date.isoformat() if period.end_date else None,
            'basic': str(saved['basic']), 'allowances': str(sum(saved[name] for name in ALLOWANCES)),
            'note': period.note, 'created_by': _name(period.created_by), 'on_payroll': person is not None,
        })
    for drafts in stale.values():
        rebuild.update(dict(drafts))
    return {
        'currency': CURRENCY, 'can_edit': can_edit, 'periods': rows,
        'drafts_to_rebuild': [{'run_id': pk, 'month': label} for pk, label in sorted(rebuild.items())],
        'people': [{'employee_id': str(p.pk), 'employee_no': p.employee_no, 'employee_name': p.full_name,
                    'basic': str(p.basic or ZERO), 'allowances': str(sum(_saved(p)[name] for name in ALLOWANCES))}
                   for p in known.values() if not (p.user_id and p.user_id == user.pk)],
    }
