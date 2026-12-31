"""The salary a new joiner starts with, entered in Onboarding and saved where Payroll reads it.

There is one salary: the payroll fields on the HR employee record. Saving it here also puts the
person on payroll. The payroll run leaves people out until the month they join, and
"Joiners and leavers" on the run proposes the part month or the days missed.

Once the person has been paid, or has an increment, Compensation is the place to change pay.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.hr_core.models import EmployeeMaster
from apps.hr_core.organization import payroll_eligible

from .. import catalog
from ..config import COMPENSATION_WRITE_ROLE_CODES, CURRENCY
from ..models import PayrollEmployee, Payslip
from . import compensation

REASON = 'Starting salary entered in Onboarding'
LARGEST = Decimal('1000000')


def can_view(user) -> bool:
    """The same people who can open Payroll, where salaries are shown."""
    from apps.rbac.action_policy import module_action_allowed
    return module_action_allowed(user, 'payroll', 'read')


def can_edit(user) -> bool:
    """Of those, the roles that already record increments and promotions."""
    from apps.rbac.action_policy import module_action_allowed
    from ..views import _user_has_any_role
    return (can_view(user) and module_action_allowed(user, 'payroll', 'create')
            and _user_has_any_role(user, COMPENSATION_WRITE_ROLE_CODES))


def require_edit(user) -> None:
    if not can_edit(user):
        raise PermissionDenied('Only HR with access to Payroll can enter a salary.')


def excluded_reason(*, branch='', office='', business_unit='', department='') -> str:
    from .roster_check import _is_india
    if (business_unit or '').strip().lower() == 'edc':
        return 'EDC employees are not paid through RADAI, so no salary is needed here.'
    if _is_india(branch, office, business_unit, department):
        return 'Rejlers India employees are paid through their own payroll, so no salary is needed here.'
    return ''


def clean(data) -> dict:
    """Validated amounts and payment method. Raises ValidationError with one message per field."""
    if not isinstance(data, dict):
        raise ValidationError({'detail': 'Enter a valid salary.'})
    errors, values = {}, {}
    for name in compensation.MONEY:
        raw = str(data.get(name) if data.get(name) is not None else '').replace(',', '').strip()
        try:
            value = Decimal(raw or 0)
            if not value.is_finite() or not 0 <= value <= LARGEST or value != value.quantize(compensation.CENT):
                raise ArithmeticError
        except ArithmeticError:
            errors[name] = 'Enter a valid amount with at most 2 decimals.'
            continue
        values[name] = value.quantize(compensation.CENT)
    if 'basic' in values and values['basic'] <= 0:
        errors['basic'] = 'Enter the basic salary.'
    mode = catalog.payment_mode_code(data.get('payment_mode') or catalog.DEFAULT_PAYMENT_MODE)
    if not mode:
        errors['payment_mode'] = 'Select a payment method.'
    if errors:
        raise ValidationError(errors)
    return {**values, 'payment_mode': mode}


def _locked_reason(person, user) -> str:
    employee = person.employee
    reason = excluded_reason(branch=employee.branch, office=employee.office, business_unit=employee.business_unit,
                             department=employee.department)
    if not reason and not payroll_eligible(PayrollEmployee.objects.filter(pk=person.pk)).exists():
        reason = 'This person is not paid through RADAI.'
    if reason:
        return reason
    if person.user_id and person.user_id == user.pk:
        return 'You cannot change your own pay. Ask a colleague in HR to record it.'
    if employee.employment_status in ('exited', 'suspended'):
        return 'This person has left or is suspended, so no starting salary can be entered.'
    if (Payslip.objects.filter(employee_id=person.pk).exclude(run__status=catalog.Status.DRAFT).exists()
            or compensation._salary_changes(employee_id=person.pk).exists()):
        return 'This person has already been paid or has a pay change. Change the salary in Compensation instead.'
    return ''


def _person(user_id, *, lock=False):
    pk = EmployeeMaster.objects.filter(user_id=user_id).values_list('pk', flat=True).first()
    person = compensation._person(pk, lock=lock) if pk else None
    if person is None:
        raise LookupError(user_id)
    return person


def form(user) -> dict:
    return {'can_edit': can_edit(user), 'currency': CURRENCY,
            'payment_modes': [{'code': mode['code'], 'label': mode['label']} for mode in catalog.PAYMENT_MODES],
            'default_payment_mode': catalog.DEFAULT_PAYMENT_MODE}


def _pay_month(joined):
    """The joining month, or the next one that is not approved. Last month can still be generated."""
    first = compensation._month_start(joined)
    while (run := compensation._run(first)) is not None and not run.is_editable:
        first = compensation._month_start(first, 1)
    if first < compensation._month_start(timezone.localdate(), -1):
        return compensation._open_month(joined)
    return first


def _first_pay(person) -> dict:
    """The payroll that pays this person first, and whether approved months were missed before it."""
    if not person.joining_date:
        return {'month': None, 'missed': []}
    from .missed_pay import approved_months_without
    first = _pay_month(person.joining_date)
    return {'month': f'{first:%Y-%m}',
            'missed': [f'{month:%Y-%m}' for month in approved_months_without(person.joining_date, first)]}


def describe(user_id, *, user) -> dict:
    person = _person(user_id)
    salary = {name: str((getattr(person, name) or Decimal('0')).quantize(compensation.CENT))
              for name in compensation.MONEY}
    locked = _locked_reason(person, user)
    base = form(user)
    paid = Payslip.objects.filter(employee_id=person.pk).exclude(run__status=catalog.Status.DRAFT).exists()
    return {**base, 'can_edit': base['can_edit'] and not locked, 'locked_reason': locked, 'salary': salary,
            'total': str(compensation.total(salary)), 'on_payroll': person.is_active,
            'needed': not excluded_reason(
                branch=person.employee.branch, office=person.employee.office,
                business_unit=person.employee.business_unit, department=person.employee.department),
            'payment_mode': catalog.payment_mode_code(person.default_payment_mode) or catalog.DEFAULT_PAYMENT_MODE,
            'joining_date': person.joining_date,
            'notes': _draft_note(person) if person.is_active and not paid else [],
            'first_pay': {'month': None, 'missed': []} if paid else _first_pay(person)}


def _draft_note(person) -> list:
    """A draft built before this salary was saved does not know about it."""
    if not person.joining_date:
        return []
    first = _pay_month(person.joining_date)
    slip = Payslip.objects.filter(employee_id=person.pk, run__year=first.year, run__month=first.month).first()
    if compensation._run(first) is None or (slip is not None and compensation._same_salary(
            {name: getattr(slip, name) or 0 for name in compensation.MONEY}, compensation.snapshot(person))):
        return []
    return [f'The {compensation._label(first)} draft payroll was built before this salary. Rebuild it to include it.']


@transaction.atomic
def save(user_id, values, *, user):
    """Save cleaned ``values`` and put the person on payroll."""
    require_edit(user)
    person = _person(user_id, lock=True)
    reason = _locked_reason(person, user)
    if reason:
        raise ValidationError({'detail': reason})
    before = compensation.snapshot(person)
    EmployeeMaster.objects.filter(pk=person.pk).update(
        **{f'payroll_{name}': values[name] for name in compensation.MONEY},
        payroll_payment_mode=values['payment_mode'], payroll_enabled=True,
        payroll_full_name=person.full_name or person.employee.get_full_name(), updated_at=timezone.now())
    person = _person(user_id)
    compensation.note_direct_change(person, before, user=user, reason=REASON)
    return person
