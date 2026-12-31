"""Joiners and leavers on one payroll run, reviewed before HR approves it.

Dates come from Onboarding and Offboarding through the HR record. Amounts come from the
'part-month' pay option, so there is one calculation. Nothing changes a payslip until a
person confirms it. Works whether or not the UAE pay screens are switched on.
"""
from __future__ import annotations

from datetime import date

from django.db import transaction

from ..models import PayrollRun, PayslipLineItem
from . import pay_options

KEY = 'part-month'
# state: does it still need someone before approval?
OPEN_STATES = ('unsent', 'waiting', 'check', 'not_on_payroll')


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


def review(run) -> dict:
    """Everyone on this run who joins or leaves in, before or after its month."""
    proposal = pay_options.build_proposal(KEY, run.year, run.month)
    slips = dict(run.payslips.values_list('employee__employee_number', 'pk'))
    deducted = set(PayslipLineItem.objects.filter(
        payslip__run=run, kind=pay_options.DEDUCTION, component_code=pay_options.OPTIONS[KEY].component_code,
    ).values_list('payslip__employee__employee_number', flat=True))
    rows = []
    for line in pay_options.public(proposal)['lines']:
        number = line['employee_no']
        if number not in slips:
            continue  # added to payroll after this draft was built: rebuilding brings them in
        rows.append({**{key: line[key] for key in ('employee_no', 'employee_name', 'reason', 'calculation', 'notes',
                                                   'problem', 'amount', 'sent_amount', 'preselect')},
                     'state': _state(line, number in deducted)})
    rows += _joined_without_pay(run)
    return {'rows': rows, 'open': sum(row['state'] in OPEN_STATES for row in rows),
            'blocked_reason': proposal['blocked_reason'], 'currency': proposal['currency']}


def _joined_without_pay(run):
    from .roster_check import build
    first, last = date(run.year, run.month, 1), pay_options.Period(run.year, run.month, {}).last
    return [{'employee_no': row['employee_no'], 'employee_name': row['full_name'],
             'reason': f"Joined on {pay_options._day(row['joining_date'])}", 'calculation': '', 'notes': [],
             'problem': '', 'amount': '0', 'sent_amount': None, 'preselect': False, 'state': 'not_on_payroll'}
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
def add_to_payslips(run, codes, *, user) -> dict:
    """Send the chosen amounts and rebuild the draft, together or not at all."""
    from .run_generator import generate_monthly_run
    result = pay_options.send_to_payroll(KEY, run.year, run.month, codes,
                                         inputs=pay_options.clean_inputs({}), user=user)
    source = PayrollRun.objects.values_list('source_type', flat=True).get(pk=run.pk)
    generate_monthly_run(run.year, run.month, user=user, overwrite=True, note=run.notes, source_type=source)
    return result
