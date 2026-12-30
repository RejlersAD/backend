"""Pay history for one person: increments, promotions, bonuses and direct changes.

How an increment reaches payroll
  The new salary is used in full from one payroll month on (``payroll_from``). The time between
  the effective date and that month is paid as one salary difference, a PENDING adjustment.
  A back-dated increment and one that starts in the middle of a month are therefore the same case.

  ``salary_for_month`` tells the run generator which salary a month uses. Rebuilding an older
  draft keeps the older salary, so a difference is never paid a second time.
"""
from __future__ import annotations

import calendar
import re
import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.hr_core.models import EmployeeMaster
from apps.hr_core.organization import payroll_eligible
from apps.timesheet.identity import norm_code

from .. import catalog
from ..calculation_config import calculate_unpaid_leave_deduction
from ..config import (
    COMPENSATION_MAX_AHEAD_MONTHS, COMPENSATION_MAX_BACKDATE_MONTHS, COMPENSATION_MAX_INCREASE_PCT, CURRENCY,
)
from ..models import CompensationRecord, PayrollAdjustment, PayrollEmployee, PayrollRun, Payslip, PayslipLineItem
from .calculator import recompute_payslip_totals, recompute_run_totals
from .pay_items import pair_with_lines
from .pay_options import Period, _blocked_reason, _money, _on_unpaid_leave, _positive, working_days

CENT = Decimal('0.01')
ZERO = Decimal('0')
MONEY = ('basic', 'housing', 'transport', 'home_leave')
SALARY_CHANGES = ('increment', 'promotion')
SCHEDULED, APPLIED, CANCELLED = 'scheduled', 'applied', 'cancelled'
BONUS_TYPES = {
    'performance': 'Performance bonus', 'annual': 'Annual bonus', 'project': 'Project bonus',
    'spot': 'Spot award', 'retention': 'Retention bonus', 'joining': 'Joining bonus', 'other': 'Other bonus',
}


def _fail(message):
    raise ValidationError({'detail': message})


def _month_start(value, offset=0) -> date:
    index = value.year * 12 + value.month - 1 + offset
    return date(index // 12, index % 12 + 1, 1)


def _month_end(first) -> date:
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _label(first) -> str:
    return f'{first:%b %Y}'


def _date(value, name) -> date:
    try:
        return date.fromisoformat(str(value or ''))
    except ValueError:
        _fail(f'Enter a valid {name}.')


def _month(value) -> date:
    match = re.fullmatch(r'(2\d{3})-(0[1-9]|1[0-2])', str(value or ''))
    if not match:
        _fail('Select the payroll month.')
    return date(int(match[1]), int(match[2]), 1)


def snapshot(person) -> dict:
    return {**{name: str((getattr(person, name) or ZERO).quantize(CENT)) for name in MONEY},
            'designation': person.designation or '', 'grade': person.grade or ''}


def total(values) -> Decimal:
    return sum((Decimal(values[name]) for name in MONEY), ZERO)


def _same_salary(one, other) -> bool:
    return all(Decimal(one[name]) == Decimal(other[name]) for name in MONEY)


def _salary_changes(**filters):
    return CompensationRecord.objects.filter(kind__in=SALARY_CHANGES, **filters).exclude(status=CANCELLED)


def _run(first):
    return PayrollRun.objects.filter(year=first.year, month=first.month).first()


def _open_month(start) -> date:
    """First month from ``start`` (never a past one) whose payroll is not approved yet."""
    first = max(_month_start(start), _month_start(timezone.localdate()))
    while (run := _run(first)) is not None and not run.is_editable:
        first = _month_start(first, 1)
    return first


# ── Used by the payroll run ──────────────────────────────────────────────────

def salary_for_month(year, month) -> dict:
    """{employee id: salary} for people whose salary in this month is not the one saved today."""
    first, result, settled = date(year, month, 1), {}, set()
    for record in _salary_changes().order_by('payroll_from', 'pk'):
        if record.status == SCHEDULED:
            if record.payroll_from <= first:
                result[record.employee_id] = record.new
        elif record.payroll_from > first and record.employee_id not in settled:
            settled.add(record.employee_id)  # the earliest later change knows what was paid before it
            result[record.employee_id] = record.previous
    return result


# ── Amounts ──────────────────────────────────────────────────────────────────

def salary_difference(employee_id, before, after, effective, payroll_from) -> list:
    """One line per month from the effective date up to the month that uses the new salary.

    Part months count working days, as RADAI does for people who join in the middle of a month.
    Unpaid leave on that month's payslip lowers the difference the same way it lowered the salary.
    """
    from .work_from_home import month_shares, payable
    slips = {(s.run.year, s.run.month): s for s in Payslip.objects.filter(
        employee_id=employee_id, run__year__gte=effective.year).select_related('run')}
    lines, first = [], _month_start(effective)
    while first < payroll_from:
        last = _month_end(first)
        # Work From Home months pay basic salary only, so only that part of the increase is due
        share = month_shares(first.year, first.month, employee_id).get(employee_id)
        old = total(payable(before, share))
        monthly = total(payable(after, share)) - old
        amount, text, notes = monthly, 'Full month', []
        if effective > first:
            worked, days = working_days(effective, last), working_days(first, last)
            amount = monthly * worked / days
            text = f'{worked} of {days} working days'
        slip = slips.get((first.year, first.month))
        if slip is None:
            if first < _month_start(timezone.localdate()):
                notes.append('No payslip in RADAI for this month')
        else:
            if slip.unpaid_leave_days > 0:
                amount = max(amount - calculate_unpaid_leave_deduction(slip.unpaid_leave_days, amount), ZERO)
                text += f', less {slip.unpaid_leave_days.normalize():f} unpaid leave days'
            paid = sum(((getattr(slip, name) or ZERO) for name in MONEY), ZERO)
            if paid != old and first < _month_start(timezone.localdate()):
                notes.append(f'The payslip shows a salary of {_money(paid)}, not {_money(old)}')
        lines.append({'month': f'{first:%Y-%m}', 'text': text, 'notes': notes,
                      'amount': str(amount.quantize(CENT, rounding=ROUND_HALF_UP))})
        first = _month_start(first, 1)
    return lines


def _sum(lines) -> Decimal:
    return sum((Decimal(line['amount']) for line in lines), ZERO)


# ── Checks shared by every entry ─────────────────────────────────────────────

def _person(employee_id, *, lock=False):
    if lock:  # two people saving at once wait here
        EmployeeMaster.objects.select_for_update().filter(pk=employee_id).values_list('pk', flat=True).first()
    return PayrollEmployee.objects.select_related('employee').filter(pk=employee_id).first()


def closed_reason(person, user) -> str:
    """Why nothing can be recorded for this person by this user."""
    if not payroll_eligible(PayrollEmployee.objects.filter(pk=person.pk, is_active=True)).exists():
        return 'This person is not on RAD payroll, so pay changes cannot be recorded here.'
    if person.user_id and person.user_id == user.pk:
        return 'You cannot change your own pay. Ask a colleague in HR to record it.'
    return ''


def _payable_in(person, first):
    """Check that this payroll month can take a payment for this person."""
    period = Period(first.year, first.month, {})
    run = _run(first)
    reason = _blocked_reason(period, run)
    if reason:
        _fail(f'{_label(first)}: {reason}')
    if person.leaving_date and person.leaving_date < first:
        _fail(f'This person leaves before {_label(first)}. Choose an earlier payroll month.')
    if norm_code(person.employee_no) in _on_unpaid_leave(period, run):
        _fail(f'This person has unpaid leave in {_label(first)}, which would reduce this payment too. '
              'Choose another payroll month.')


def _notes_for(first) -> list:
    if _run(first) is not None:
        return [f'A {_label(first)} draft payroll already exists. Rebuild it to include this change.']
    return []


# ── Preparing an entry (also the preview) ────────────────────────────────────

def _new_salary(data, before, kind) -> dict:
    after = dict(before)
    given = data.get('salary')
    if not isinstance(given, dict):
        _fail('Enter the new salary.')
    for name in MONEY:
        try:
            value = Decimal(str(given.get(name, before[name]) or 0))
        except ArithmeticError:
            value = None
        if value is None or not value.is_finite() or not 0 <= value <= 1000000 or value != value.quantize(CENT):
            _fail('Enter valid salary amounts.')
        after[name] = str(value.quantize(CENT))
    old, new = total(before), total(after)
    if old <= 0:
        _fail('No salary is saved for this person yet. Use Edit Profile to enter the starting salary first.')
    if new < old or (kind == 'increment' and new == old):
        _fail('The new total must be higher than the current total.')
    limit = COMPENSATION_MAX_INCREASE_PCT
    basic = Decimal(before['basic'])
    if (new - old) * 100 > old * limit or (basic > 0 and (Decimal(after['basic']) - basic) * 100 > basic * limit):
        _fail(f'The increase is above the {limit.normalize():f}% limit for total or basic salary.')
    if kind == 'promotion':
        for name, size in (('designation', 100), ('grade', 128)):
            value = ' '.join(str(data.get(name) or '').split())
            if len(value) > size:
                _fail(f'The new {name} is too long.')
            after[name] = value or before[name]
        if after['designation'] == before['designation'] and after['grade'] == before['grade']:
            _fail('Enter the new position or grade.')
    return after


def _prepare_salary_change(person, kind, data) -> CompensationRecord:
    today, before = timezone.localdate(), snapshot(person)
    effective = _date(data.get('effective_date'), 'effective date')
    if person.joining_date and effective < person.joining_date:
        _fail('The effective date is before the joining date.')
    if person.leaving_date and effective > person.leaving_date:
        _fail('The effective date is after the last working day.')
    if _month_start(effective) < _month_start(today, -COMPENSATION_MAX_BACKDATE_MONTHS):
        _fail(f'The effective date is more than {COMPENSATION_MAX_BACKDATE_MONTHS} months ago.')
    if _month_start(effective) > _month_start(today, COMPENSATION_MAX_AHEAD_MONTHS):
        _fail(f'The effective date is more than {COMPENSATION_MAX_AHEAD_MONTHS} months ahead.')
    last = _salary_changes(employee_id=person.pk).order_by('-effective_date', '-pk').first()
    if last is not None:
        when = f'{last.effective_date.day} {last.effective_date:%b %Y}'
        if last.status == SCHEDULED:
            _fail(f'A change is already scheduled for {when}. Cancel it before recording another one.')
        if effective <= last.effective_date:
            _fail(f'The last change took effect on {when}. Use a later date, or cancel that change first.')
    after = _new_salary(data, before, kind)

    pay_month = _month(data['payroll_month']) if data.get('payroll_month') else _open_month(effective)
    if pay_month < _month_start(effective):
        _fail('The payroll month is before the effective date.')
    payroll_from = _month_start(pay_month, 1) if effective > pay_month else pay_month
    if last is not None and payroll_from < last.payroll_from:
        _fail(f'The last change is paid from {_label(last.payroll_from)}. Choose that payroll month or a later one.')
    lines = salary_difference(person.pk, before, after, effective, payroll_from)
    outside = bool(data.get('paid_outside')) and _sum(lines) > 0
    if _sum(lines) > 0 and not outside:
        _payable_in(person, pay_month)
    else:
        reason = _blocked_reason(Period(pay_month.year, pay_month.month, {}), _run(pay_month))
        if reason:
            _fail(f'{_label(pay_month)}: {reason}')
    record = CompensationRecord(
        kind=kind, status=SCHEDULED, effective_date=effective, payroll_from=payroll_from, previous=before, new=after,
        amount=_sum(lines), calculation=lines, paid_outside=outside)
    record.pay_month = pay_month
    return record


def _prepare_bonus(person, data) -> CompensationRecord:
    bonus_type = str(data.get('bonus_type') or '')
    if bonus_type not in BONUS_TYPES:
        _fail('Select the type of bonus.')
    if data.get('basis') == 'basic':
        times = _positive(data.get('times'), 'number of basic salaries (up to 24)', 24)
        if times is None:
            _fail('Enter the number of basic salaries.')
        basic = person.basic or ZERO
        if basic <= 0:
            _fail('No basic salary is saved for this person.')
        amount = (times * basic).quantize(CENT, rounding=ROUND_HALF_UP)
        text = f'{times.normalize():f} × basic salary of {_money(basic)}'
    else:
        amount, text = _positive(data.get('amount'), 'amount', 10000000), 'Fixed amount'
        if amount is None or amount != amount.quantize(CENT):
            _fail('Enter a valid amount.')
    outside = bool(data.get('paid_outside'))
    if outside:
        when, pay_month = _date(data.get('paid_on'), 'payment date'), None
        if when > timezone.localdate():
            _fail('A bonus that is already paid cannot have a future date.')
        if person.joining_date and when < person.joining_date:
            _fail('The payment date is before the joining date.')
    else:
        when = pay_month = _month(data.get('payroll_month'))
        _payable_in(person, pay_month)
    record = CompensationRecord(
        kind='bonus', status=APPLIED, effective_date=when, bonus_type=bonus_type, amount=amount,
        calculation=[{'text': text, 'amount': str(amount.quantize(CENT))}], paid_outside=outside)
    record.pay_month = pay_month
    return record


def _prepare(person, data) -> CompensationRecord:
    kind = data.get('kind')
    if kind == 'bonus':
        return _prepare_bonus(person, data)
    if kind in SALARY_CHANGES:
        return _prepare_salary_change(person, kind, data)
    _fail('Choose an increment, a promotion or a bonus.')


def preview(employee_id, data, *, user) -> dict:
    person = _person(employee_id)
    if person is None:
        raise LookupError(employee_id)
    reason = closed_reason(person, user)
    if reason:
        _fail(reason)
    record = _prepare(person, data)
    return {**public(record), 'pay_month': f'{record.pay_month:%Y-%m}' if record.pay_month else None,
            'notes': _notes_for(record.pay_month) if record.pay_month else []}


# ── Saving, starting and cancelling ──────────────────────────────────────────

def _write_salary(record, values, *, position) -> None:
    fields = {f'payroll_{name}': Decimal(values[name]) for name in MONEY}
    if not position:
        EmployeeMaster.objects.filter(pk=record.employee_id).update(**fields, updated_at=timezone.now())
        return
    # Saved through the model, so the new title also reaches User Management and the directory.
    employee = EmployeeMaster.objects.get(pk=record.employee_id)
    fields |= {'designation': values['designation'], 'job_title_uae': values['designation'],
               'payroll_grade': values['grade']}
    for name, value in fields.items():
        setattr(employee, name, value)
    employee.save(update_fields=[*fields, 'updated_at'])


def _start(record) -> None:
    _write_salary(record, record.new, position=record.kind == 'promotion')
    record.status, record.applied_at = APPLIED, timezone.now()
    record.save()


@transaction.atomic
def record_change(employee_id, data, *, user) -> tuple:
    """(record, created). The same reference sent twice is saved once."""
    try:
        reference = uuid.UUID(str(data.get('reference') or ''))
    except ValueError:
        _fail('Reload the page and try again.')
    person = _person(employee_id, lock=True)
    if person is None:
        raise LookupError(employee_id)
    saved = CompensationRecord.objects.filter(reference=reference).first()
    if saved is not None:
        if saved.employee_id != person.pk:
            _fail('Reload the page and try again.')
        return saved, False
    reason = closed_reason(person, user)
    if reason:
        _fail(reason)
    note = str(data.get('reason') or '').strip()
    if not note:
        _fail('Enter the reason.')
    if data.get('payroll_month'):  # a run being approved right now must finish first
        month = _month(data['payroll_month'])
        list(PayrollRun.objects.select_for_update().filter(year=month.year, month=month.month))
    record = _prepare(person, data)
    record.reference, record.employee_id, record.reason, record.created_by = reference, person.pk, note[:2000], user
    record.save()
    if record.amount > 0 and not record.paid_outside:
        bonus = record.kind == 'bonus'
        months = [_month(line['month']) for line in record.calculation] if not bonus else []
        span = '' if bonus else _label(months[0]) if len(months) == 1 else f'{_label(months[0])} to {_label(months[-1])}'
        record.adjustment = PayrollAdjustment.objects.create(
            employee_id=person.pk, target_year=record.pay_month.year, target_month=record.pay_month.month,
            kind=catalog.LineItemKind.EARNING, component_code='bonus' if bonus else 'other_earning',
            label=BONUS_TYPES[record.bonus_type] if bonus else 'Salary difference', amount=record.amount, created_by=user,
            description=f'[Compensation {record.pk}] ' + (
                record.calculation[0]['text'] if bonus else f'Salary increase from {record.effective_date}, {span}'))
        record.save(update_fields=['adjustment'])
    if record.kind != 'bonus' and record.effective_date <= timezone.localdate():
        _start(record)
    return record, True


def start_due(employee_id=None) -> int:
    """Put scheduled salaries into effect when their date arrives. Safe to repeat."""
    due = CompensationRecord.objects.filter(status=SCHEDULED, effective_date__lte=timezone.localdate())
    if employee_id:
        due = due.filter(employee_id=employee_id)
    started = 0
    for pk in list(due.order_by('effective_date', 'pk').values_list('pk', flat=True)):
        with transaction.atomic():
            person = _person(CompensationRecord.objects.values_list('employee_id', flat=True).get(pk=pk), lock=True)
            record = CompensationRecord.objects.select_for_update().get(pk=pk)
            if record.status != SCHEDULED:
                continue
            now = snapshot(person)
            if not _same_salary(now, record.previous):
                # The salary was changed another way after this was scheduled: the difference follows it.
                record.calculation = salary_difference(
                    person.pk, now, record.new, record.effective_date, record.payroll_from)
                record.amount = max(_sum(record.calculation), ZERO)
                waiting = PayrollAdjustment.objects.filter(
                    pk=record.adjustment_id, status=catalog.AdjustmentStatus.PENDING)
                if record.amount > 0:
                    waiting.update(amount=record.amount)
                else:
                    waiting.update(status=catalog.AdjustmentStatus.CANCELLED)
            record.previous = now
            _start(record)
            started += 1
    return started


def _withdraw_payment(record) -> None:
    """Cancel the payment, taking it off a draft payslip. Refuses once payroll is approved."""
    adjustment = record.adjustment
    if adjustment is None or adjustment.status == catalog.AdjustmentStatus.CANCELLED:
        return
    slip = adjustment.applied_to
    if adjustment.status == catalog.AdjustmentStatus.APPLIED and slip is not None:
        run = PayrollRun.objects.select_for_update().get(pk=slip.run_id)
        if not run.is_editable:
            _fail(f'The {_label(date(run.year, run.month, 1))} payroll with this payment is already approved.')
        line = pair_with_lines(slip.applied_adjustments.all(), slip.line_items.all()).get(adjustment.pk)
        if line is not None:
            PayslipLineItem.objects.filter(pk=line.pk).delete()
            recompute_payslip_totals(slip)
            slip.save()
            recompute_run_totals(run)
            run.save()
    adjustment.status = catalog.AdjustmentStatus.CANCELLED
    adjustment.applied_to = adjustment.applied_at = None
    adjustment.save(update_fields=['status', 'applied_to', 'applied_at', 'updated_at'])


@transaction.atomic
def cancel(record_id, reason, *, user) -> CompensationRecord:
    employee_id = CompensationRecord.objects.filter(pk=record_id).values_list('employee_id', flat=True).first()
    if employee_id is None:
        raise LookupError(record_id)
    person = _person(employee_id, lock=True)
    record = CompensationRecord.objects.select_for_update(of=('self',)).select_related('adjustment').get(pk=record_id)
    if person.user_id and person.user_id == user.pk:
        raise PermissionDenied('You cannot change your own pay. Ask a colleague in HR.')
    note = str(reason or '').strip()
    if not note:
        _fail('Enter why this is cancelled.')
    if record.kind == 'correction':
        _fail('A direct change is history only. Edit the salary to change it again.')
    if record.status == CANCELLED:
        _fail('This entry is already cancelled.')
    if record.kind in SALARY_CHANGES:
        paid = PayrollRun.objects.filter(payslips__employee_id=person.pk, year__gte=record.payroll_from.year).exclude(
            status=catalog.Status.DRAFT)
        if any(date(run.year, run.month, 1) >= record.payroll_from for run in paid):
            _fail('A payroll with the new salary is already approved, so this change can no longer be cancelled.')
    if record.kind in SALARY_CHANGES and record.status == APPLIED:
        later = _salary_changes(employee_id=person.pk).exclude(pk=record.pk).filter(
            effective_date__gte=record.effective_date)
        if later.exists():
            _fail('Cancel the later change first.')
        now = snapshot(person)
        checked = MONEY + (('designation', 'grade') if record.kind == 'promotion' else ())
        if any(now[name] != record.new[name] for name in checked):
            _fail('The salary or position was changed again after this entry. Correct it with Edit Profile instead.')
        _write_salary(record, record.previous, position=record.kind == 'promotion')
    _withdraw_payment(record)
    record.status, record.cancelled_at, record.cancelled_by = CANCELLED, timezone.now(), user
    record.cancel_reason = note[:2000]
    record.save()
    return record


def note_direct_change(person, before, *, user=None, reason) -> None:
    """Keep a history entry when the salary or grade is changed without an increment."""
    after = snapshot(person)
    if _same_salary(before, after) and before['grade'] == after['grade']:
        return
    CompensationRecord.objects.create(
        reference=uuid.uuid4(), employee_id=person.pk, kind='correction', status=APPLIED, previous=before, new=after,
        effective_date=timezone.localdate(), applied_at=timezone.now(), created_by=user, reason=reason)


@transaction.atomic
def save_direct_edit(serializer, *, user):
    """Save an edit of the payroll record and keep any salary change in the history."""
    person = serializer.instance
    before = snapshot(person)
    wanted = {**before, **{name: value for name, value in serializer.validated_data.items() if name in MONEY}}
    # Otherwise the edit would silently change what the scheduled increment is based on.
    if not _same_salary(before, wanted) and CompensationRecord.objects.filter(
            employee_id=person.pk, status=SCHEDULED).exists():
        _fail('A salary change is scheduled for this person. Cancel it in Compensation before editing the salary.')
    person = serializer.save()
    note_direct_change(person, before, user=user, reason='Edited directly in the payroll record')
    return person


# ── What the screen shows ────────────────────────────────────────────────────

def _name(user):
    return (user.get_full_name() or user.username) if user else None


def _payment(record) -> dict | None:
    if record.amount <= 0:
        return None
    if record.paid_outside:
        return {'state': 'outside', 'amount': str(record.amount), 'month': None}
    row = record.adjustment
    if row is None:
        return {'state': 'missing', 'amount': str(record.amount), 'month': None} if record.pk else None
    state = row.status
    if state == catalog.AdjustmentStatus.APPLIED and row.applied_to_id:
        state = 'released' if row.applied_to.run.status == catalog.Status.RELEASED else 'on_payslip'
    return {'state': state, 'amount': str(row.amount), 'month': f'{row.target_year}-{row.target_month:02d}'}


def public(record) -> dict:
    salary = bool(record.new)
    return {
        'id': record.pk, 'kind': record.kind, 'kind_label': record.get_kind_display(), 'status': record.status,
        'effective_date': record.effective_date.isoformat(),
        'payroll_from': f'{record.payroll_from:%Y-%m}' if record.payroll_from else None,
        'previous': record.previous or None, 'new': record.new or None,
        'previous_total': str(total(record.previous)) if salary else None,
        'new_total': str(total(record.new)) if salary else None,
        'bonus_label': BONUS_TYPES.get(record.bonus_type, ''), 'amount': str(record.amount.quantize(CENT)),
        'calculation': record.calculation, 'paid_outside': record.paid_outside, 'payment': _payment(record),
        'reason': record.reason, 'created_by': _name(record.created_by),
        'created_at': record.created_at, 'cancelled_by': _name(record.cancelled_by),
        'cancelled_at': record.cancelled_at, 'cancel_reason': record.cancel_reason,
    }


def overview(employee_id, *, user, can_edit) -> dict:
    start_due(employee_id)
    person = _person(employee_id)
    if person is None:
        raise LookupError(employee_id)
    current = snapshot(person)
    records = CompensationRecord.objects.filter(employee_id=person.pk).select_related(
        'created_by', 'cancelled_by', 'adjustment__applied_to__run')
    grades = set(PayrollEmployee.objects.exclude(grade='').values_list('grade', flat=True)) | set(catalog.GRADE_OPTIONS)
    reason = closed_reason(person, user)
    return {
        'currency': CURRENCY, 'current': current, 'current_total': str(total(current)),
        'can_edit': can_edit and not reason, 'closed_reason': reason if can_edit else '',
        'max_increase_pct': str(COMPENSATION_MAX_INCREASE_PCT), 'open_month': f'{_open_month(timezone.localdate()):%Y-%m}',
        'grades': sorted(grades), 'bonus_types': [{'code': k, 'label': v} for k, v in BONUS_TYPES.items()],
        'records': [public(record) for record in records],
    }
