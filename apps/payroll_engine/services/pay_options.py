"""UAE pay options: each one calculates amounts that HR reviews before payroll.

An option never changes a payslip. It lists people and amounts; the ones HR selects
become PENDING adjustments, which a payroll run applies like any other adjustment.

To add an option: write a function that returns ``{employee_id: Item}`` and register
it in OPTIONS. The shared code below handles duplicates, approved months and people
whose situation changed. Legal rules are constants here and need HR's confirmation.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable

from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from apps.hr_core.organization import payroll_eligible
from apps.timesheet.identity import norm_code

from .. import catalog
from ..config import CURRENCY, uae_pay_options
from ..models import PayrollAdjustment, PayrollEmployee, PayrollRun, Payslip
from .adjustment_period import require_current_or_future

ZERO = Decimal('0')
CENT = Decimal('0.01')
LEFT_STATUS = 'exited'
NEEDS_RATE = 'Enter the rate'

# End of service (Federal Decree-Law 33 of 2021, article 51)
EOS_DAYS_FIRST_YEARS = 21
EOS_FIRST_YEARS = 5
EOS_DAYS_LATER_YEARS = 30
EOS_MAX_DAYS = 24 * 30        # never more than two years' pay
DAYS_IN_MONTH_PAY = 30        # monthly pay / 30 = one calendar day

# Sick leave in one calendar year (article 31), in calendar days
SICK_FULL_PAY_DAYS = 15
SICK_HALF_PAY_DAYS = 30


@dataclass
class Item:
    marker: str                 # start of the description; identifies this item for good
    reason: str
    calculation: str = ''
    amount: Decimal = ZERO
    problem: str = ''           # shown instead of an amount; the line cannot be sent
    notes: list = field(default_factory=list)
    preselect: bool = True
    units: Decimal | None = None    # days, when HR may type the daily salary
    rate: Decimal | None = None


@dataclass
class Period:
    year: int
    month: int
    inputs: dict

    @property
    def first(self):
        return date(self.year, self.month, 1)

    @property
    def last(self):
        return date(self.year, self.month, calendar.monthrange(self.year, self.month)[1])

    @property
    def tag(self):
        return f'{self.year}-{self.month:02d}'


@dataclass
class Option:
    title: str
    explanation: str
    prefix: str
    kind: str
    component_code: str
    label: str
    calculate: Callable
    inputs: tuple = ()          # typed once for the whole list
    daily_salary: bool = False  # may be typed per person
    one_off: bool = False       # once per person, even if the leaving date is corrected later
    screen: bool = True         # has its own UAE pay screen, behind the switch


def _day(value) -> str:
    return f'{value.day} {value:%b %Y}'


def _money(value) -> str:
    return f'{CURRENCY} {value.quantize(CENT, rounding=ROUND_HALF_UP):,}'


def _number(value) -> str:
    return f'{value.quantize(CENT, rounding=ROUND_HALF_UP).normalize():f}'


def _is_national(person) -> bool:
    return (person.nationality_group or '').strip().casefold() in {'emirati', 'locals', 'local', 'uae nationals', 'uae national'}


def _is_gcc(person) -> bool:
    return 'gcc' in (person.nationality_group or '').casefold()


def _approved_leave(category, start, end) -> dict:
    """{employee code: {day: 1 or 0.5}}: calendar days, so weekends inside the leave count."""
    from apps.payroll.models import LeaveRequest
    days = {}
    for request in LeaveRequest.objects.filter(
        status='APPROVED', leave_type__category=category, start_date__lte=end, end_date__gte=start,
    ):
        if not request.employee_code:
            continue
        own = days.setdefault(norm_code(request.employee_code), {})
        current = max(request.start_date, start)
        while current <= min(request.end_date, end):
            own[current] = max(own.get(current, ZERO), Decimal('0.5') if request.half_day else Decimal('1'))
            current += timedelta(days=1)
    return days


# ── Joiners and leavers ──────────────────────────────────────────────────────

def working_days(start, end) -> int:
    """Monday to Friday days from start to end, both included."""
    return sum((start + timedelta(days=offset)).weekday() < 5 for offset in range((end - start).days + 1))


def days_outside(joined, left, first, last) -> int:
    """Working days of the month before joining or after the last working day (which is paid)."""
    start, end = max(filter(None, (joined, first))), min(filter(None, (left, last)))
    return working_days(first, last) - (working_days(start, end) if start <= end else 0)


def part_month(people, period) -> dict:
    """Monthly salary x working days not employed / working days in the month.

    The actual month is used, not a fixed 26 days, so a whole month out is exactly one salary.
    """
    first, last, total = period.first, period.last, working_days(period.first, period.last)
    items = {}
    for person in people:
        joined, left = person.joining_date, person.leaving_date
        item = Item(f'[Part month {period.tag}]', '')
        if joined and left and left < joined:
            item.reason = f'Last working day {_day(left)} is before the joining date {_day(joined)}'
            item.problem = 'Check dates'
        elif person.employee.employment_status == LEFT_STATUS and not left:
            item.reason = 'Marked as exited, but no last working day is recorded'
            item.problem = 'Check dates'
        else:
            missed = days_outside(joined, left, first, last)
            if not missed:
                continue
            parts = []
            if joined and joined > first:
                parts.append(f'Joins on {_day(joined)}' if joined > last else f'Joined on {_day(joined)}')
            if left and left < last:
                parts.append(f'Last working day {_day(left)}')
            item.reason = ', '.join(parts)
            salary = person.default_gross
            item.amount = salary * missed / total
            item.calculation = f'{missed} of {total} working days × {_money(salary)}'
            if salary <= 0:
                item.problem = 'No salary saved'
            if missed == total:
                item.preselect = False
                item.notes.append(
                    'Left before this month but still on payroll. If nothing more is due, take them off payroll in Employees.'
                    if left and left < first else 'Not employed this month. Sending this sets their salary to zero.')
        items[person.employee_id] = item
    return items


def late_joiner(people, period) -> dict:
    from .missed_pay import calculate
    return calculate(people, period)


# ── End of service and final leave ───────────────────────────────────────────

def _anniversary(start, years):
    try:
        return start.replace(year=start.year + years)
    except ValueError:  # 29 February
        return date(start.year + years, 3, 1)


def service_years(joined, left, unpaid_days=ZERO) -> Decimal:
    """Years of service, last working day included; unpaid leave days do not count."""
    start, end = joined + timedelta(days=int(unpaid_days)), left + timedelta(days=1)
    if start >= end:
        return ZERO
    years = end.year - start.year
    if _anniversary(start, years) > end:
        years -= 1
    return years + Decimal((end - _anniversary(start, years)).days) / 365


def end_of_service_days(years) -> Decimal:
    if years < 1:
        return ZERO
    days = (min(years, Decimal(EOS_FIRST_YEARS)) * EOS_DAYS_FIRST_YEARS
            + max(years - EOS_FIRST_YEARS, ZERO) * EOS_DAYS_LATER_YEARS)
    return min(days, Decimal(EOS_MAX_DAYS))


def _leavers(people, period):
    return [p for p in people if p.leaving_date and p.leaving_date <= period.last
            and p.joining_date and p.joining_date <= p.leaving_date]


def end_of_service(people, period) -> dict:
    leavers = _leavers(people, period)
    if not leavers:
        return {}
    unpaid = _approved_leave('unpaid', min(p.joining_date for p in leavers), period.last)
    items = {}
    for person in leavers:
        joined, left = person.joining_date, person.leaving_date
        item = items[person.employee_id] = Item(f'[End of service {left}]', f'{_day(joined)} to {_day(left)}')
        if _is_national(person) or _is_gcc(person):
            item.problem = 'Pension'
            item.notes.append('UAE and GCC nationals normally have a pension instead. HR to confirm.')
            continue
        away = sum((v for day, v in unpaid.get(norm_code(person.employee_no), {}).items() if joined <= day <= left), ZERO)
        years = service_years(joined, left, away)
        if away:
            item.notes.append(f'{_number(away)} unpaid leave days are not counted as service.')
        if years < 1:
            item.problem = 'Nothing due'
            item.calculation = 'Less than 1 year of service'
            continue
        item.units = end_of_service_days(years)
        item.rate = person.basic / DAYS_IN_MONTH_PAY
        typed = period.inputs['daily_salaries'].get(person.employee_no)
        if typed is not None:
            item.rate = typed
            item.notes.append('Uses the daily salary typed by HR.')
        item.amount = item.units * item.rate
        item.calculation = f'{_number(years)} years = {_number(item.units)} days × {_money(item.rate)} a day'
        if item.rate <= 0:
            item.problem = 'No salary saved'
    return items


def _leave_balance_on(record, joined, left, posted) -> Decimal:
    """Annual leave left on the last working day, using RADAI's own accrual for full months."""
    from apps.payroll.services.leave_accrual import ANNUAL_LEAVE_DAYS, compute_monthly_earned
    yearly = record.annual_entitlement or Decimal(ANNUAL_LEAVE_DAYS)
    joined = record.joining_date or joined
    earned = ZERO
    for month in range(1, left.month):
        earned += compute_monthly_earned(joined, left.year, month, yearly, left)
    if (joined.year, joined.month) == (left.year, left.month):
        earned += yearly * ((left - joined).days + 1) / 365
    else:
        earned += yearly / 12 * left.day / calendar.monthrange(left.year, left.month)[1]
    rows = list(record.monthly_breakdown.all())
    taken = max(sum((row.taken for row in rows), ZERO) + sum(posted.values(), ZERO), record.total_taken)
    encashed = max(sum((row.encashed for row in rows), ZERO), record.total_encashed)
    return record.carryforward + earned - taken - encashed


def final_leave(people, period) -> dict:
    """Unused annual leave x daily pay, with the same daily pay as RADAI's leave encashment."""
    from apps.payroll.models import EmployeeLeaveRecord
    from apps.payroll.services.leave_encashment import ENCASHMENT_WORKING_DAYS
    from apps.payroll.services.leave_sync import posted_leave_by_month
    leavers = _leavers(people, period)
    if not leavers:
        return {}
    records = {(r.employee_code, r.year): r for r in EmployeeLeaveRecord.objects.filter(
        employee_code__in=[norm_code(p.employee_no) for p in leavers],
        year__in={p.leaving_date.year for p in leavers}).prefetch_related('monthly_breakdown')}
    posted = posted_leave_by_month(records.values())
    items = {}
    for person in leavers:
        left = person.leaving_date
        item = items[person.employee_id] = Item(f'[Final leave {left}]', f'Last working day {_day(left)}')
        record = records.get((norm_code(person.employee_no), left.year))
        if record is None:
            item.problem = 'No leave record'
            item.notes.append(f'HR must add the {left.year} annual leave balance first.')
            continue
        days = _leave_balance_on(record, person.joining_date, left, posted.get(record.pk, {})).quantize(
            CENT, rounding=ROUND_HALF_UP)
        if days <= 0:
            item.problem = 'Nothing due'
            item.calculation = (f'{_number(-days)} days taken more than earned. HR to decide.' if days < 0
                                else 'No leave days left')
            continue
        salary = person.default_gross
        item.amount = days * salary / ENCASHMENT_WORKING_DAYS
        item.calculation = f'{_number(days)} days × {_money(salary)} ÷ {ENCASHMENT_WORKING_DAYS}'
        if salary <= 0:
            item.problem = 'No salary saved'
    return items


# ── Sick leave ───────────────────────────────────────────────────────────────

def unpaid_sick_days(days_by_date, first, last):
    """(days to deduct in the month, sick days so far in the year). Earlier days use full pay first."""
    used = deduct = ZERO
    for day in sorted(days_by_date):
        share = days_by_date[day]
        for half in range(int(share * 2)):  # half-day steps, so a limit can fall inside a day
            lost = (ZERO if used < SICK_FULL_PAY_DAYS
                    else Decimal('0.5') if used < SICK_FULL_PAY_DAYS + SICK_HALF_PAY_DAYS else Decimal('1'))
            used += Decimal('0.5')
            if first <= day <= last:
                deduct += lost / 2
    return deduct, used


def sick_leave(people, period) -> dict:
    sick = _approved_leave('sick', date(period.year, 1, 1), period.last)
    items = {}
    for person in people:
        days = sick.get(norm_code(person.employee_no), {})
        this_month = [day for day in days if day >= period.first]
        if not this_month:
            continue
        deduct, used = unpaid_sick_days(days, period.first, period.last)
        ends = person.employee.probation_end_date
        item = Item(f'[Sick leave {period.tag}]', f'{_number(used)} sick days in {period.year} up to {_day(period.last)}')
        if ends and min(this_month) <= ends:
            item.problem = 'On probation'
            item.notes.append('Sick leave during probation is normally unpaid. HR to decide.')
        elif not deduct:
            continue
        else:
            salary = person.default_gross
            item.amount = min(salary * deduct / DAYS_IN_MONTH_PAY, salary)
            item.calculation = f'{_number(deduct)} unpaid days × {_money(salary)} ÷ {DAYS_IN_MONTH_PAY}'
            if salary <= 0:
                item.problem = 'No salary saved'
        items[person.employee_id] = item
    return items


# ── Social insurance ─────────────────────────────────────────────────────────

def social_insurance(people, period) -> dict:
    """Employee share for UAE nationals. HR types the rate: it depends on the fund and first insured date."""
    rate, ceiling = period.inputs['rate'], period.inputs['salary_limit']
    items = {}
    for person in people:
        if not (_is_national(person) or _is_gcc(person)):
            continue
        item = items[person.employee_id] = Item(f'[Social insurance {period.tag}]', 'UAE national', preselect=False)
        salary = person.default_gross
        counted = min(salary, ceiling) if ceiling else salary
        if _is_gcc(person):
            item.reason, item.problem = 'GCC national', 'Other rules'
            item.notes.append("The home country's pension rules apply. HR to enter it by hand.")
        elif salary <= 0:
            item.problem = 'No salary saved'
        elif rate is None:
            item.problem = NEEDS_RATE
        else:
            item.amount = counted * rate / 100
            item.calculation = f'{_number(rate)}% × {_money(counted)}'
        if days_outside(person.joining_date, person.leaving_date, period.first, period.last):
            item.notes.append('Joins or leaves this month. Check whether a contribution is due.')
    return items


EARNING, DEDUCTION = catalog.LineItemKind.EARNING, catalog.LineItemKind.DEDUCTION
OPTIONS = {
    'part-month': Option(
        'Joiners & leavers', 'Monthly salary × working days not employed ÷ working days in the month (Monday to Friday). '
        'Public holidays and the last working day are paid.',
        '[Part month', DEDUCTION, 'absent', 'Days outside employment', part_month),
    'missed-pay': Option(
        'Missed pay', 'Days worked in a month whose payroll was approved before this person was on it.',
        '[Missed pay', EARNING, 'other_earning', 'Pay for days before the first payroll', late_joiner,
        one_off=True, screen=False),
    'end-of-service': Option(
        'End of service', '21 days of basic salary for each of the first 5 years and 30 days for each later year, up to 2 '
        "years' pay. One day is basic salary ÷ 30. Nothing is due before 1 year. Only unpaid leave recorded in RADAI is taken off.",
        '[End of service', EARNING, 'eosb', 'End of Service Benefit', end_of_service, daily_salary=True, one_off=True),
    'final-leave': Option(
        'Final leave', 'Unused annual leave on the last working day × monthly salary ÷ 22, the same daily pay RADAI uses '
        'for leave encashment.',
        '[Final leave', EARNING, 'leave_payout', 'Final leave payment', final_leave, one_off=True),
    'sick-leave': Option(
        'Sick leave', 'Each calendar year: 15 days at full pay, the next 30 at half pay, then no pay. Calendar days are '
        'counted, and one day is monthly salary ÷ 30. Only people with a deduction or a question are listed.',
        '[Sick leave', DEDUCTION, 'sick_leave', 'Sick Leave', sick_leave),
    'social-insurance': Option(
        'Social insurance', "Employee share for UAE nationals. Type the rate that applies, select the people it applies to, "
        'and repeat for other rates. The company share is not deducted from anyone.',
        '[Social insurance', DEDUCTION, 'other_deduction', 'Social insurance (employee share)', social_insurance,
        inputs=('rate', 'salary_limit')),
}


# Screens beside the options, with the same switch. They have their own services.
EXTRA_SCREENS = {'salary-advance': 'Salary advances', 'company-costs': 'Company costs', 'emiratisation': 'Emiratisation',
                 'work-from-home': 'Work From Home'}
TITLES = {**{key: option.title for key, option in OPTIONS.items() if option.screen}, **EXTRA_SCREENS}


# ── Shared by every option ───────────────────────────────────────────────────

def require_switched_on(key) -> None:
    if key not in uae_pay_options(TITLES):
        raise LookupError(key)


def _positive(value, name, most):
    if value in (None, ''):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        number = None
    if number is None or not number.is_finite() or not 0 < number <= most:
        raise ValidationError({'detail': f'Enter a valid {name}.'})
    return number


def clean_inputs(data) -> dict:
    daily = data.get('daily_salaries') or {}
    if not isinstance(daily, dict):
        raise ValidationError({'detail': 'Enter a valid daily salary.'})
    typed = {str(code): _positive(value, 'daily salary', 100000) for code, value in daily.items()}
    return {'rate': _positive(data.get('rate'), 'rate (up to 30%)', 30),
            'salary_limit': _positive(data.get('salary_limit'), 'salary limit', 10000000),
            'daily_salaries': {code: value for code, value in typed.items() if value is not None}}


def _blocked_reason(period, run) -> str:
    if run is not None and not run.is_editable:
        return 'This payroll month is already approved, so nothing can be sent to it.'
    try:
        require_current_or_future(period.year, period.month)
    except ValidationError:
        return 'This month has passed. You can review it, but only the current or a future month can be sent.'
    return ''


def _on_unpaid_leave(period, run) -> set:
    """Codes with unpaid leave this month. Payroll prices those days on the whole payslip, so a
    one-off payment in the same month would be cut as well."""
    from apps.payroll.services.leave_sync import monthly_payroll_leave
    codes = {norm_code(code) for code, row in monthly_payroll_leave(period.year, period.month).items()
             if row.get('unpaid_leave_days')}
    if run is not None:
        codes |= {norm_code(code) for code in Payslip.objects.filter(run=run, unpaid_leave_days__gt=0)
                  .values_list('employee__employee_number', flat=True)}
    return codes


def build_proposal(key, year, month, inputs=None, codes=None) -> dict:
    option = OPTIONS[key]  # the UAE pay screens check their switch before they come here
    period = Period(year, month, inputs or clean_inputs({}))
    run = PayrollRun.objects.filter(year=year, month=month).first()
    people = payroll_eligible(
        PayrollEmployee.objects.filter(is_active=True, employee__isnull=False)
    ).select_related('employee').order_by('full_name')
    people = [p for p in people if codes is None or p.employee_no in codes]
    from .work_from_home import with_month_pay
    items = option.calculate(with_month_pay(people, year, month), period)

    # Items are found in any month by their marker, so a one-off payment is never made twice.
    cancelled = catalog.AdjustmentStatus.CANCELLED
    existing, similar = {}, set()
    for row in PayrollAdjustment.objects.filter(kind=option.kind, component_code=option.component_code).filter(
        Q(description__startswith=option.prefix) | Q(target_year=year, target_month=month),
    ).order_by('pk'):
        if row.description.startswith(option.prefix):
            existing.setdefault(row.employee_id, []).append(row)
        elif row.status != cancelled:
            similar.add(row.employee_id)
    unpaid = _on_unpaid_leave(period, run) if option.kind == EARNING else set()

    lines = []
    for person in people:
        item, mine = items.get(person.employee_id), existing.get(person.employee_id, [])
        live = [row for row in mine if row.status != cancelled]
        if item is None:
            # Sent for this month earlier, but the person no longer qualifies.
            stale = next((row for row in live if (row.target_year, row.target_month) == (year, month)), None)
            if stale is None:
                continue
            item, sent = Item('', 'Dates or leave changed: no longer needed', problem='Remove'), stale
        else:
            match = option.prefix if option.one_off else item.marker
            sent = next((row for row in live if row.description.startswith(match)), None)
        amount = ZERO if item.problem else item.amount.quantize(CENT, rounding=ROUND_HALF_UP)
        notes = list(item.notes)
        reduced = amount > 0 and norm_code(person.employee_no) in unpaid
        if reduced and (sent is None or sent.status == catalog.AdjustmentStatus.PENDING):
            notes.append('Has unpaid leave this month. Payroll would reduce this payment too, so pay it in another month.')
        if sent is None:
            if reduced:
                item.problem = 'Use another month'
            was_cancelled = any(row.description.startswith(item.marker) for row in mine)
            status = 'problem' if item.problem or amount <= 0 else 'cancelled' if was_cancelled else 'ready'
        elif (sent.target_year, sent.target_month) != (year, month):
            status = 'other_month'
            notes.append(f'Already sent to payroll for {sent.target_year}-{sent.target_month:02d}.')
        else:
            status = 'applied' if sent.status == catalog.AdjustmentStatus.APPLIED else 'sent'
        if item.problem == NEEDS_RATE:
            amount = sent.amount if sent else amount  # nothing to compare with until HR types the rate
        elif status in ('applied', 'sent') and sent.amount != amount:
            if item.problem or amount <= 0:
                notes.append(f'{_money(sent.amount)} was sent before. Cancel it in Adjustments or remove it from the payslip.')
                status = 'remove'
            else:
                notes.append(f'{_money(sent.amount)} was sent before. '
                             + ('Correct it on the payslip if needed.' if status == 'applied' else 'Send again to update it.'))
        if person.employee_id in similar:
            notes.append(f'Already has another "{option.label}" type of item this month. Check it is not counted twice.')
        lines.append({
            'employee_no': person.employee_no, 'employee_name': person.full_name,
            'reason': item.reason, 'calculation': item.calculation, 'notes': notes, 'problem': item.problem,
            'amount': str(amount), 'sent_amount': str(sent.amount) if sent else None, 'status': status,
            'units': str(item.units) if item.units is not None else None,
            'rate': str(item.rate.quantize(CENT, rounding=ROUND_HALF_UP)) if item.rate is not None else None,
            'preselect': status == 'ready' and item.preselect and person.employee_id not in similar,
            '_employee_id': person.employee_id, '_sent_id': sent.pk if sent else None, '_marker': item.marker,
        })
    return {'option': key, 'title': option.title, 'explanation': option.explanation, 'kind': option.kind,
            'inputs': list(option.inputs), 'daily_salary': option.daily_salary, 'currency': CURRENCY,
            'year': year, 'month': month, 'lines': lines, 'blocked_reason': _blocked_reason(period, run)}


def public(proposal) -> dict:
    """The proposal without internal keys."""
    return {**proposal, 'lines': [{k: v for k, v in line.items() if not k.startswith('_')} for line in proposal['lines']]}


@transaction.atomic
def send_to_payroll(key, year, month, codes, *, inputs, user) -> dict:
    """Create or refresh the PENDING adjustments for the selected people."""
    option = OPTIONS[key]
    codes = {str(code).strip() for code in codes}
    if not codes:
        raise ValidationError({'detail': 'Select at least one person.'})
    run = PayrollRun.objects.select_for_update().filter(year=year, month=month).first()
    reason = _blocked_reason(Period(year, month, inputs), run)
    if reason:
        raise ValidationError({'detail': reason})
    # Two people sending at once wait here, so the second sees what the first created.
    list(PayrollEmployee.objects.select_for_update().filter(employee_no__in=codes)
         .order_by('pk').values_list('pk', flat=True))
    created = updated = 0
    handled = set()
    for line in build_proposal(key, year, month, inputs, codes=codes)['lines']:
        if line['status'] not in ('ready', 'sent', 'cancelled') or line['problem'] or Decimal(line['amount']) <= 0:
            continue
        handled.add(line['employee_no'])
        values = {'amount': Decimal(line['amount']), 'label': option.label,
                  'description': f"{line['_marker']} {line['reason']}: {line['calculation']}"}
        if line['status'] == 'sent':
            PayrollAdjustment.objects.filter(
                pk=line['_sent_id'], status=catalog.AdjustmentStatus.PENDING).update(**values)
            updated += 1
        else:
            PayrollAdjustment.objects.create(
                employee_id=line['_employee_id'], target_year=year, target_month=month, kind=option.kind,
                component_code=option.component_code, created_by=user, **values)
            created += 1
    return {'option': key, 'year': year, 'month': month, 'created': created, 'updated': updated,
            'skipped': sorted(codes - handled),
            # A draft that already exists only takes new adjustments when it is rebuilt.
            'draft_run_id': run.pk if run is not None else None}
