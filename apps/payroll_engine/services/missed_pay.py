"""Pay for the first days of someone who joined in a month whose payroll was already approved.

Only months that RADAI has approved without this person are counted, and only until the
person has a first payslip. HR confirms the amount on the payroll run.
"""
from __future__ import annotations

from ..models import PayrollEmployee, PayrollRun, Payslip

LOOKBACK_MONTHS = 3


def _months(start, end):
    from .compensation import _month_start
    first = _month_start(start)
    while first < end:
        yield first
        first = _month_start(first, 1)


def approved_months_without(joined, before) -> list:
    """Months from ``joined`` up to ``before`` whose payroll can no longer be changed."""
    closed = {(run.year, run.month) for run in PayrollRun.objects.filter(
        year__gte=joined.year, year__lte=before.year) if not run.is_editable}
    return [first for first in _months(joined, before) if (first.year, first.month) in closed]


def calculate(people, period) -> dict:
    from apps.payroll.services.leave_sync import monthly_payroll_leave
    from ..calculation_config import calculate_unpaid_leave_deduction
    from .compensation import _label, _month_end, _month_start, salary_for_month, snapshot, total
    from .pay_options import Item, ZERO, _day, _money, _number, working_days
    from .work_from_home import month_shares, payable

    oldest = _month_start(period.first, -LOOKBACK_MONTHS)
    late = {p.pk for p in people if p.joining_date and oldest <= p.joining_date < period.first
            and not (p.leaving_date and p.leaving_date < p.joining_date)}
    if not late:
        return {}
    late -= {pk for pk, year, month in Payslip.objects.filter(employee_id__in=late).values_list(
        'employee_id', 'run__year', 'run__month') if (year, month) < (period.year, period.month)}

    items = {}
    # Read again: the list given here carries this month's Work From Home pay.
    for person in PayrollEmployee.objects.filter(pk__in=late):
        amount, parts = ZERO, []
        for first in approved_months_without(person.joining_date, period.first):
            last = _month_end(first)
            start, end = max(person.joining_date, first), min(person.leaving_date or last, last)
            worked = working_days(start, end) if start <= end else 0
            if not worked:
                continue
            salary = salary_for_month(first.year, first.month).get(person.pk) or snapshot(person)
            monthly = total(payable(salary, month_shares(first.year, first.month, person.pk).get(person.pk)))
            days = working_days(first, last)
            due = monthly * worked / days
            text = f'{_label(first)}: {worked} of {days} working days × {_money(monthly)}'
            unpaid = (monthly_payroll_leave(first.year, first.month).get(str(person.employee_no).strip()) or {}).get(
                'unpaid_leave_days') or ZERO
            if unpaid:
                due = max(due - calculate_unpaid_leave_deduction(unpaid, monthly), ZERO)
                text += f', less {_number(unpaid)} unpaid leave days'
            amount += due
            parts.append(text)
        if not parts:
            continue
        item = items[person.pk] = Item(
            f'[Missed pay {person.joining_date}]',
            f'Joined on {_day(person.joining_date)}, after that payroll was approved',
            '; '.join(parts), amount, notes=['Check that these days were not already paid another way.'])
        if total(snapshot(person)) <= 0:
            item.problem = 'No salary saved'
    return items
