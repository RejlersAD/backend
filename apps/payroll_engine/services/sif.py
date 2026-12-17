"""Salary Information File (SIF) for the UAE Wages Protection System.

Layout: the published WPS guides of Dubai Islamic Bank, Emirates Islamic and Habib Bank Zurich.
One EDR line per person, an EVP line when there is variable pay, and one SCR line at the end.
The company's bank should test a file before the first real payment.
"""
from __future__ import annotations

import calendar
import math
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.utils import timezone

from .. import catalog
from ..config import wps_employer

ZERO, CENT = Decimal('0'), Decimal('0.01')
EVP_OVERTIME, EVP_OTHER, EVP_LEAVE = 4, 5, 6     # positions among the seven EVP amounts


class SifError(Exception):
    pass


def is_configured() -> bool:
    employer, bank = wps_employer()
    return bool(re.fullmatch(r'\d{1,13}', employer) and re.fullmatch(r'\d{9}', bank))


def valid_iban(value) -> bool:
    """A UAE IBAN: AE, 21 digits and a correct check number."""
    if not re.fullmatch(r'AE\d{21}', value):
        return False
    return int(value[4:] + '1014' + value[2:4]) % 97 == 1     # A=10, E=14


def _money(value) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _split(slip):
    """(fixed, [seven EVP amounts]); together exactly the net pay. Deductions reduce fixed pay first."""
    left = slip.net_payable
    parts = [ZERO] * 7
    wanted = {EVP_OVERTIME: ZERO, EVP_LEAVE: ZERO, EVP_OTHER: ZERO}
    for item in slip.line_items.all():
        if item.kind == catalog.LineItemKind.EARNING:
            place = {'overtime': EVP_OVERTIME, 'leave_payout': EVP_LEAVE}.get(item.component_code, EVP_OTHER)
            wanted[place] += item.amount
    for place, amount in wanted.items():
        parts[place] = min(max(amount, ZERO), left)
        left -= parts[place]
    return left, parts


def _period(slip, first, last):
    joined, left = slip.employee.join_date, slip.employee.exit_date
    start = joined if joined and first < joined <= last else first
    end = left if left and first <= left < last else last
    return (start, end) if start <= end else (first, last)


def build_sif(run, reference, *, now=None) -> tuple[str, bytes]:
    """(file name, content) for everyone paid through WPS on this run."""
    if not is_configured():
        raise SifError('The company WPS number and bank code are not set.')
    employer, bank = wps_employer()
    employer = employer.zfill(13)
    now = now or timezone.localtime(timezone=ZoneInfo('Asia/Dubai'))
    first = date(run.year, run.month, 1)
    last = date(run.year, run.month, calendar.monthrange(run.year, run.month)[1])
    slips = [slip for slip in run.payslips.select_related('employee').prefetch_related('line_items').order_by(
        'employee__employee_number') if slip.net_payable > 0 and catalog.payment_file_for(slip.payment_mode) == 'wps']

    problems = {'labour card (MOL) number': [], 'bank routing code': [], 'IBAN': []}
    lines, total, seen = [], ZERO, {}
    for slip in slips:
        employee, number = slip.employee, slip.employee.employee_no
        person = re.sub(r'[\s-]', '', employee.mol_no or '')
        routing = re.sub(r'\s', '', employee.routing_code or '')
        iban = re.sub(r'\s', '', slip.snapshot_iban or employee.iban or '').upper()
        if not re.fullmatch(r'\d{1,14}', person) or not int(person):
            problems['labour card (MOL) number'].append(number)
        elif seen.setdefault(person.zfill(14), number) != number:
            raise SifError(f'{number} and {seen[person.zfill(14)]} have the same labour card (MOL) number.')
        if not re.fullmatch(r'\d{9}', routing):
            problems['bank routing code'].append(number)
        if not valid_iban(iban):
            problems['IBAN'].append(number)
        fixed, variable = _split(slip)
        start, end = _period(slip, first, last)
        days = (end - start).days + 1
        unpaid = min(math.ceil(slip.unpaid_leave_days or 0), days)
        total += slip.net_payable
        lines.append(['EDR', person.zfill(14), routing, iban, start.isoformat(), end.isoformat(), str(days),
                      _money(fixed), _money(sum(variable)), str(unpaid)])
        if sum(variable) > 0:
            lines.append(['EVP', person.zfill(14), routing, *map(_money, variable)])
    wrong = [f"{label}: {', '.join(codes[:10])}{f' and {len(codes) - 10} more' if len(codes) > 10 else ''}"
             for label, codes in problems.items() if codes]
    if wrong:
        raise SifError('Correct these details in Employees first. ' + '. '.join(wrong) + '.')
    if not slips:
        raise SifError('No one on this run is paid through WPS.')
    lines.append(['SCR', employer, bank, now.date().isoformat(), f'{now:%H%M}', f'{run.month:02d}{run.year}',
                  str(len(slips)), _money(total), 'AED', re.sub(r'[^A-Za-z0-9 -]', '', reference)[:35]])
    content = ''.join(','.join(line) + '\r\n' for line in lines)
    return f'{employer}{now:%y%m%d%H%M%S}.SIF', content.encode('ascii')
