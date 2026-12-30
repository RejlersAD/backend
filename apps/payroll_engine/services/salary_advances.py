"""Salary advances: pay an amount, then recover it over the next months.

An advance is a set of ordinary PENDING adjustments that share one marker: an optional
payment and one deduction for each recovery month. Payroll runs apply them as usual.
"""
from __future__ import annotations

import re
from decimal import ROUND_DOWN, Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.hr_core.organization import payroll_eligible
from apps.timesheet.identity import norm_code

from .. import catalog
from ..models import PayrollAdjustment, PayrollEmployee, PayrollRun
from .pay_options import CENT, Period, _blocked_reason, _on_unpaid_leave, _positive
from .work_from_home import with_month_pay

PREFIX = '[Salary advance '
MAX_MONTHS = 24
MAX_SHARE = Decimal('0.5')   # most of one month's salary that may be recovered; HR to confirm
EARNING, DEDUCTION = catalog.LineItemKind.EARNING, catalog.LineItemKind.DEDUCTION
APPLIED, CANCELLED = catalog.AdjustmentStatus.APPLIED, catalog.AdjustmentStatus.CANCELLED


def _people():
    return payroll_eligible(
        PayrollEmployee.objects.filter(is_active=True, employee__isnull=False)).order_by('full_name')


def _tag(year, month):
    return f'{year}-{month:02d}'


def list_advances() -> dict:
    """Every advance, rebuilt from its adjustments, and the people who can receive one."""
    today = timezone.localdate()
    people = {person.employee_id: person for person in with_month_pay(_people(), today.year, today.month)}
    groups = {}
    for row in PayrollAdjustment.objects.filter(description__startswith=PREFIX).select_related(
            'employee').order_by('target_year', 'target_month', 'pk'):
        groups.setdefault((row.employee_id, row.description.split(']')[0]), []).append(row)
    advances = []
    for (employee_id, marker), rows in groups.items():
        live = [row for row in rows if row.kind == DEDUCTION and row.status != CANCELLED]
        paid = next((row for row in rows if row.kind == EARNING and row.status != CANCELLED), None)
        # A settled plan is complete when its instalments still add up to the amount advanced.
        original = sum((row.amount for row in rows if row.kind == DEDUCTION), Decimal('0'))
        recovered = sum((row.amount for row in live if row.status == APPLIED), Decimal('0'))
        waiting = [row for row in live if row.status != APPLIED]
        person, notes = people.get(employee_id), []
        left = person.leaving_date if person else rows[0].employee.exit_date
        if waiting and left and any((r.target_year, r.target_month) > (left.year, left.month) for r in waiting):
            notes.append('Leaves before the last recovery. Move the remaining amount to the final month in Adjustments.')
        if len(live) < sum(row.kind == DEDUCTION for row in rows):
            notes.append('Part of the recovery was cancelled.')
        advances.append({
            'reference': marker[len(PREFIX):], 'employee_no': rows[0].employee.employee_number,
            'employee_name': person.full_name if person else rows[0].employee.payroll_full_name,
            'amount': str(original), 'recovered': str(recovered),
            'remaining': str(sum((row.amount for row in waiting), Decimal('0'))),
            'paid_in': _tag(paid.target_year, paid.target_month) if paid else None,
            'last_recovery': _tag(live[-1].target_year, live[-1].target_month) if live else None, 'notes': notes,
        })
    return {'advances': advances[::-1], 'max_months': MAX_MONTHS, 'max_share': str(MAX_SHARE),
            'people': [{'employee_no': p.employee_no, 'employee_name': p.full_name, 'salary': str(p.default_gross)}
                       for p in people.values()]}


def instalments(amount, count) -> list:
    """Equal amounts; the last one takes the rounding, so they always add up to the advance."""
    each = (amount / count).quantize(CENT, rounding=ROUND_DOWN)
    return [each] * (count - 1) + [amount - each * (count - 1)]


def _month(value, name):
    match = re.fullmatch(r'(20\d\d)-(0[1-9]|1[0-2])', str(value or ''))
    if not match:
        raise ValidationError({'detail': f'Select the {name} month.'})
    return int(match[1]), int(match[2])


@transaction.atomic
def create_advance(data, *, user) -> dict:
    reference = str(data.get('reference') or '')
    if not re.fullmatch(r'[0-9a-f]{12}', reference):
        raise ValidationError({'detail': 'Reload the page and try again.'})
    amount = _positive(data.get('amount'), 'amount', 1000000)
    if amount is None or amount != amount.quantize(CENT):
        raise ValidationError({'detail': 'Enter a valid amount.'})
    try:
        count = int(data.get('months'))
    except (TypeError, ValueError):
        count = 0
    if not 1 <= count <= MAX_MONTHS:
        raise ValidationError({'detail': f'Recover over 1 to {MAX_MONTHS} months.'})
    pay_month = _month(data['paid_in'], 'payment') if data.get('paid_in') else None  # None: paid outside payroll
    year, month = _month(data.get('recover_from'), 'first recovery')
    if pay_month and (year, month) <= pay_month:
        raise ValidationError({'detail': 'Recovery must start after the payment month.'})

    person = _people().filter(employee_no=str(data.get('employee_no') or '')).first()
    if person is None:
        raise ValidationError({'detail': 'Select a person on payroll.'})
    # Two clicks or two people saving at once wait here.
    PayrollEmployee.objects.select_for_update().get(pk=person.pk)
    marker = f'{PREFIX}{reference}]'
    if PayrollAdjustment.objects.filter(employee_id=person.employee_id, description__startswith=marker).exists():
        return {'reference': reference, 'created': 0}

    parts = instalments(amount, count)
    recovery = [(year + (month - 1 + i) // 12, (month - 1 + i) % 12 + 1) for i in range(count)]
    # Someone on Work From Home in any recovery month has only basic salary then
    salaries = [with_month_pay([PayrollEmployee.objects.get(pk=person.pk)], *target)[0].default_gross for target in recovery]
    if any(part > salary * MAX_SHARE for part, salary in zip(parts, salaries)):
        raise ValidationError({'detail': 'One recovery would be more than half of the monthly salary. Use more months.'})
    left = person.leaving_date
    if left and recovery[-1] > (left.year, left.month):
        raise ValidationError({'detail': 'This person leaves before the last recovery month.'})
    runs = {(run.year, run.month): run for run in PayrollRun.objects.select_for_update().filter(
        year__in={y for y, _ in recovery} | ({pay_month[0]} if pay_month else set()))}
    for target in ([pay_month] if pay_month else []) + recovery:
        reason = _blocked_reason(Period(*target, {}), runs.get(target))
        if reason:
            raise ValidationError({'detail': f'{_tag(*target)}: {reason}'})
    if pay_month and norm_code(person.employee_no) in _on_unpaid_leave(Period(*pay_month, {}), runs.get(pay_month)):
        raise ValidationError({'detail': 'This person has unpaid leave in the payment month, which would reduce the '
                                         'advance. Choose another month.'})

    common = {'employee_id': person.employee_id, 'created_by': user}
    if pay_month:
        PayrollAdjustment.objects.create(
            target_year=pay_month[0], target_month=pay_month[1], kind=EARNING, component_code='other_earning',
            label='Salary advance paid', amount=amount, description=f'{marker} Salary advance', **common)
    for number, (target, part) in enumerate(zip(recovery, parts), 1):
        PayrollAdjustment.objects.create(
            target_year=target[0], target_month=target[1], kind=DEDUCTION, component_code='salary_advance',
            label='Salary advance recovery', amount=part, description=f'{marker} Recovery {number} of {count}', **common)
    return {'reference': reference, 'created': count + bool(pay_month)}
