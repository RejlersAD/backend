"""Joiners and leavers on one payroll run, reviewed before HR approves it.

Dates come from Onboarding and Offboarding through the HR record. Amounts come from the
'part-month' pay option, so there is one calculation. Nothing changes a payslip until a
person confirms it. Works whether or not the UAE pay screens are switched on.
"""
from __future__ import annotations

from datetime import date

from django.db import transaction

from apps.hr_core.organization import payroll_eligible

from ..models import PayrollEmployee, PayrollRun, PayslipLineItem
from . import pay_options

KEY, MISSED = 'part-month', 'missed-pay'
# state: does it still need someone before approval?
OPEN_STATES = ('unsent', 'waiting', 'check', 'not_on_payroll', 'not_on_draft')
NEW_JOINER_MONTHS = 1   # joined this long before the run's month and still without a salary or a payslip


def _state(line, by_hand):
    status = line['status']
    if status == 'ready':
        return 'by_hand' if by_hand else 'unsent'
    if status == 'cancelled':
        return 'left_out'
    if status == 'applied':
        return 'done' if line['sent_amount'] == line['amount'] else 'check'
    if status == 'sent':
        return 'waiting'
    return 'by_hand' if by_hand and status == 'problem' else 'check'


def _row(number, name, **values):
    return {'kind': KEY, 'employee_no': number, 'employee_name': name, 'reason': '', 'calculation': '', 'notes': [],
            'problem': '', 'amount': '0', 'sent_amount': None, 'preselect': False, **values}


def review(run) -> dict:
    """Everyone on this run who joins or leaves in, before or after its month."""
    slips = set(run.payslips.values_list('employee__employee_number', flat=True))
    deducted = set(PayslipLineItem.objects.filter(
        payslip__run=run, kind=pay_options.DEDUCTION, component_code=pay_options.OPTIONS[KEY].component_code,
    ).values_list('payslip__employee__employee_number', flat=True))
    # Joined, on payroll, but added after this draft was built
    missing = {p.employee_no: p for p in _not_on_draft(run, slips)}
    rows, listed = [], set()
    for key in (KEY, MISSED):
        proposal = pay_options.build_proposal(key, run.year, run.month)
        for line in pay_options.public(proposal)['lines']:
            number = line['employee_no']
            if number not in slips and number not in missing:
                continue
            listed.add(number)
            notes = line['notes'] + (['Not on this draft yet. Adding this also puts them on it.'] if number in missing else [])
            rows.append(_row(number, line['employee_name'], kind=key, notes=notes,
                             state=_state(line, key == KEY and number in deducted),
                             **{name: line[name] for name in ('reason', 'calculation', 'problem', 'amount',
                                                              'sent_amount', 'preselect')}))
    rows += [_row(number, person.full_name, reason=f'Joined on {pay_options._day(person.joining_date)}',
                  preselect=True, state='not_on_draft')
             for number, person in missing.items() if number not in listed]
    rows += _joined_without_pay(run)
    return {'rows': rows, 'open': sum(row['state'] in OPEN_STATES for row in rows),
            'blocked_reason': proposal['blocked_reason'], 'currency': proposal['currency']}


def _new_since(run):
    index = run.year * 12 + run.month - 1 - NEW_JOINER_MONTHS
    return date(index // 12, index % 12 + 1, 1), pay_options.Period(run.year, run.month, {}).last


def _not_on_draft(run, slips) -> list:
    if not run.is_editable:
        return []
    first, last = _new_since(run)
    month_start = date(run.year, run.month, 1)
    people = payroll_eligible(PayrollEmployee.objects.filter(
        is_active=True, employee__isnull=False, joining_date__range=(first, last))).order_by('full_name')
    return [p for p in people if p.employee_no not in slips and not (p.leaving_date and p.leaving_date < month_start)]


def _joined_without_pay(run):
    from .roster_check import build
    first, last = _new_since(run)
    return [_row(row['employee_no'], row['full_name'], reason=f"Joined on {pay_options._day(row['joining_date'])}",
                 state='not_on_payroll')
            for row in build()['groups']['joining'] if row['joining_date'] and first <= row['joining_date'] <= last]


def outstanding(run) -> list:
    return [row for row in review(run)['rows'] if row['state'] in OPEN_STATES]


def warning(rows) -> str:
    names = ', '.join(row['employee_name'] for row in rows[:5])
    more = f' and {len(rows) - 5} more' if len(rows) > 5 else ''
    return (f'{len(rows)} {"person" if len(rows) == 1 else "people"} joining or leaving still '
            f'{"needs" if len(rows) == 1 else "need"} a check: {names}{more}. '
            'They may be paid a full month, or not at all.')


@transaction.atomic
def add_to_payslips(run, chosen, *, user) -> dict:
    """Send the chosen amounts and rebuild the draft, together or not at all.

    ``chosen`` is {kind: [employee numbers]}. Rebuilding also brings in people added to payroll since.
    """
    from .run_generator import generate_monthly_run
    results = {key: pay_options.send_to_payroll(key, run.year, run.month, chosen[key],
                                                inputs=pay_options.clean_inputs({}), user=user)
               for key in (KEY, MISSED) if chosen.get(key)}
    source = PayrollRun.objects.values_list('source_type', flat=True).get(pk=run.pk)
    generate_monthly_run(run.year, run.month, user=user, overwrite=True, note=run.notes, source_type=source)
    return results
