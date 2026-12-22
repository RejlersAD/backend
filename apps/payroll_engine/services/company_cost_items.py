"""Medical insurance, visa and work permit costs the company pays for a person.

Each cost covers a period and is spread over it by days. These costs appear only in the
Company costs report: never on a payslip, and they never change net pay.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.hr_core.organization import payroll_eligible

from ..models import PayrollCompanyCost, PayrollEmployee
from .pay_options import CENT, ZERO, _positive

COLUMNS = {'medical': 'Medical insurance', 'visa': 'Visa', 'permit': 'Work permit'}
MAX_YEARS = 5


def _people():
    return payroll_eligible(
        PayrollEmployee.objects.filter(is_active=True, employee__isnull=False)).order_by('full_name')


def monthly_shares(first, last) -> dict:
    """{employee id: {cost type: amount for this month}}"""
    shares = {}
    for cost in PayrollCompanyCost.objects.filter(start_date__lte=last, end_date__gte=first):
        days = (min(cost.end_date, last) - max(cost.start_date, first)).days + 1
        own = shares.setdefault(cost.employee_id, {})
        own[cost.cost_type] = own.get(cost.cost_type, ZERO) + cost.amount * days / (
            (cost.end_date - cost.start_date).days + 1)
    return shares


def list_costs() -> dict:
    names = {person.employee_id: person for person in _people()}
    return {
        'types': [{'key': key, 'label': label} for key, label in COLUMNS.items()],
        'people': [{'employee_no': p.employee_no, 'employee_name': p.full_name} for p in names.values()],
        'costs': [{
            'id': cost.pk, 'employee_no': cost.employee.employee_number,
            'employee_name': cost.employee.payroll_full_name, 'type': COLUMNS.get(cost.cost_type, cost.cost_type),
            'amount': str(cost.amount), 'start_date': cost.start_date.isoformat(), 'end_date': cost.end_date.isoformat(),
        } for cost in PayrollCompanyCost.objects.select_related('employee')],
    }


def _date(value, name):
    try:
        return date.fromisoformat(str(value or ''))
    except ValueError:
        raise ValidationError({'detail': f'Enter the {name} date.'})


@transaction.atomic
def add_costs(data, *, user) -> dict:
    """Add one cost for one person, or the same cost for everyone on payroll."""
    cost_type = data.get('type')
    if not isinstance(cost_type, str) or cost_type not in COLUMNS:
        raise ValidationError({'detail': 'Select the type of cost.'})
    amount = _positive(data.get('amount'), 'amount', 1000000)
    if amount is None or amount != amount.quantize(CENT):
        raise ValidationError({'detail': 'Enter a valid amount.'})
    start, end = _date(data.get('start_date'), 'start'), _date(data.get('end_date'), 'end')
    if not start <= end or (end - start).days > MAX_YEARS * 366:
        raise ValidationError({'detail': f'The end date must be after the start date, within {MAX_YEARS} years.'})

    everyone = data.get('everyone') is True
    people = _people() if everyone else _people().filter(employee_no=str(data.get('employee_no') or ''))
    # Two people saving at once wait here, so the same cost cannot be added twice.
    ids = list(PayrollEmployee.objects.select_for_update().filter(
        pk__in=[person.pk for person in people]).order_by('pk').values_list('employee_id', flat=True))
    if not ids:
        raise ValidationError({'detail': 'Select a person on payroll.'})
    covered = set(PayrollCompanyCost.objects.filter(
        employee_id__in=ids, cost_type=cost_type, start_date__lte=end, end_date__gte=start,
    ).values_list('employee_id', flat=True))
    if covered and not everyone:
        raise ValidationError({'detail': 'This person already has this cost for some of these dates.'})
    created = PayrollCompanyCost.objects.bulk_create([
        PayrollCompanyCost(employee_id=pk, cost_type=cost_type, amount=amount, start_date=start, end_date=end,
                           created_by=user) for pk in ids if pk not in covered])
    return {'type': cost_type, 'created': len(created), 'skipped': len(covered),
            'start_date': start.isoformat(), 'end_date': end.isoformat()}


def remove_cost(pk) -> bool:
    return PayrollCompanyCost.objects.filter(pk=pk).delete()[0] > 0
