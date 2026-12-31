"""People to check: where payroll and User Management disagree.

Worked out from the current records on every request, so it is never out of date.
Nothing here starts or stops pay by itself: a person confirms each change. A decision
to leave things as they are is kept as one line in the employee's payroll notes, and
only counts while the person's situation stays the same.
"""
from __future__ import annotations

import re

from django.db import transaction
from django.utils import timezone

from apps.hr_core.models import EmployeeMaster
from apps.rbac.organization_entities import RIN, entity_for

from ..models import PayrollAdjustment, PayrollRun

FINAL_STATUSES = ('finance_approved', 'released')
DECISIONS = {'keep': 'keep paying', 'leave_out': 'leave out'}
NOTE = re.compile(r'^\[Payroll check: (keep paying|leave out), (\w+)\] ?(.*)$', re.M)


class RosterCheckError(Exception):
    def __init__(self, message, code='refused'):
        super().__init__(message)
        self.code = code


def _is_india(*values):
    return any(entity_for(value) == RIN for value in values)


def _words(name):
    return frozenset(re.findall(r'[^\W\d_]+', (name or '').lower()))


def _same_name(one, two):
    return len(one & two) >= 2 and (one <= two or two <= one)


def _name(employee):
    return employee.get_full_name() or employee.payroll_full_name or employee.employee_number


def account_status(profile) -> str:
    if profile is None:
        return 'none'
    if profile.is_deleted:
        return 'deleted'
    return 'active' if profile.status == 'active' and profile.user.is_active else 'disabled'


def _situation(employee, account):
    """One word for where this person stands, or '' when both sides agree."""
    if employee.payroll_enabled:
        if employee.employment_status in ('exited', 'notice_period', 'suspended'):
            return {'notice_period': 'notice'}.get(employee.employment_status, employee.employment_status)
        if account == 'none':
            return 'no_account'
        if account == 'active' and employee.exit_date:
            return 'notice'  # an exit is recorded, even while its case still waits for approval
        return '' if account == 'active' else account
    excluded = (employee.is_test_person or (employee.business_unit or '').strip().lower() == 'edc'
                or employee.employment_status in ('exited', 'suspended')
                or _is_india(employee.branch, employee.office, employee.business_unit, employee.department))
    return 'new' if account == 'active' and not excluded else ''


def _decision(employee, situation):
    wanted = DECISIONS['leave_out' if situation == 'new' else 'keep']
    for kind, state, reason in NOTE.findall((employee.payroll_notes or '').replace('\r', '')):
        if kind == wanted and state == situation:
            return reason
    return None


def _finished_months():
    return set(PayrollRun.objects.filter(status__in=FINAL_STATUSES).values_list('year', 'month'))


def _final_pay_open(last_day, finished):
    """The payroll month of the last working day, when RADAI has not finished paying it."""
    return bool(last_day) and (last_day.year, last_day.month) not in finished


def build() -> dict:
    from apps.onboarding.models import OffboardingRecord
    from apps.onboarding.separation import CLOSED_OFFBOARDING_STATUSES
    from apps.rbac.models import UserProfile

    profiles = {p.user_id: p for p in UserProfile.objects.select_related('user')}
    employees = list(EmployeeMaster.objects.order_by('first_name', 'last_name'))
    by_user = {e.user_id: e for e in employees if e.user_id}
    leaving_on = {}
    for user_id, day in OffboardingRecord.objects.exclude(status__in=CLOSED_OFFBOARDING_STATUSES).filter(
            user__isnull=False).order_by('initiated_date').values_list('user_id', 'last_working_day'):
        leaving_on[user_id] = day
    finished = _finished_months()
    accounts = [(_words(p.user.get_full_name()), p) for p in profiles.values() if not p.is_deleted]

    groups = {'leaving': [], 'joining': [], 'no_account': [], 'no_hr_record': []}
    decided, on_payroll, aligned = [], 0, 0
    for employee in employees:
        account = account_status(profiles.get(employee.user_id))
        situation = _situation(employee, account)
        on_payroll += employee.payroll_enabled
        aligned += employee.payroll_enabled and account == 'active' and not situation
        if not situation:
            continue
        last_day = employee.exit_date or leaving_on.get(employee.user_id)
        row = {
            'id': str(employee.pk), 'employee_no': employee.employee_number, 'full_name': _name(employee),
            'department': employee.department or '', 'designation': employee.designation or '',
            'situation': situation, 'account': account,
            'joining_date': employee.join_date, 'last_working_day': last_day,
            'final_pay_open': employee.payroll_enabled and _final_pay_open(last_day, finished),
            'match': None,
        }
        if situation == 'no_account':
            words = _words(employee.payroll_full_name) or _words(_name(employee))
            found = [p for name, p in accounts if _same_name(words, name)]
            if len(found) == 1:
                other = by_user.get(found[0].user_id)
                row['match'] = {'name': found[0].user.get_full_name(), 'employee_no': found[0].employee_id or '',
                                'account': account_status(found[0]),
                                'on_payroll': bool(other and other.payroll_enabled)}
        reason = _decision(employee, situation)
        if reason is not None:
            decided.append({**row, 'reason': reason})
            continue
        groups['joining' if situation == 'new' else 'no_account' if situation == 'no_account' else 'leaving'].append(row)

    for user_id, profile in profiles.items():
        if (user_id not in by_user and account_status(profile) == 'active'
                and not _is_india(profile.location, profile.department)):
            groups['no_hr_record'].append({
                'id': str(profile.pk), 'employee_no': profile.employee_id or '',
                'full_name': profile.user.get_full_name() or profile.user.email,
                'department': profile.department or '', 'designation': profile.job_title or '',
                'situation': 'no_hr_record', 'account': 'active'})
    # Most urgent first: a person who may be paid twice, then the earliest last working day.
    groups['no_account'].sort(key=lambda r: (not (r['match'] or {}).get('on_payroll'), not r['match']))
    groups['leaving'].sort(key=lambda r: (r['last_working_day'] is None, r['last_working_day'] or timezone.localdate()))
    return {'groups': groups, 'decided': decided, 'on_payroll': on_payroll, 'aligned': aligned,
            'checked_at': timezone.now()}


@transaction.atomic
def decide(employee_id, action, *, user, reason='', confirm=False) -> str:
    """Apply one confirmed decision: keep, leave_out, stop or undo. Returns what was done."""
    from apps.rbac.models import UserProfile
    employee = EmployeeMaster.objects.select_for_update(of=('self',)).filter(pk=employee_id).first()
    if employee is None:
        raise LookupError
    profile = UserProfile.objects.select_related('user').filter(user_id=employee.user_id).first() if employee.user_id else None
    situation = _situation(employee, account_status(profile))
    if not situation:
        raise RosterCheckError('This person no longer needs a check. The list is refreshed.', 'changed')
    if action == 'stop':
        return _stop(employee, situation, confirm)
    if action not in ('keep', 'leave_out', 'undo'):
        raise RosterCheckError('Choose a valid action.', 'invalid')
    if action != 'undo' and (action == 'leave_out') != (situation == 'new'):
        raise RosterCheckError('This person has changed. The list is refreshed.', 'changed')

    notes = NOTE.sub('', (employee.payroll_notes or '').replace('\r', ''))
    notes = re.sub(r'\n{3,}', '\n\n', notes).strip()
    if action != 'undo':
        reason = ' '.join(str(reason or '').split())[:200]
        if not reason:
            raise RosterCheckError('Enter a short reason.', 'invalid')
        who = user.get_full_name() or user.get_username()
        line = f'[Payroll check: {DECISIONS[action]}, {situation}] {reason} ({timezone.localdate():%d %b %Y}, {who})'
        notes = f'{notes}\n{line}'.strip()
    EmployeeMaster.objects.filter(pk=employee.pk).update(payroll_notes=notes, updated_at=timezone.now())
    return action


def _stop(employee, situation, confirm):
    if situation == 'new':
        raise RosterCheckError('This person is not on payroll.', 'changed')
    warnings = []
    last_day = employee.exit_date
    if last_day is None and employee.user_id:
        from apps.onboarding.separation import CLOSED_OFFBOARDING_STATUSES
        from apps.onboarding.models import OffboardingRecord
        case = OffboardingRecord.objects.filter(user_id=employee.user_id).exclude(
            status__in=CLOSED_OFFBOARDING_STATUSES).order_by('-initiated_date').first()
        last_day = case.last_working_day if case else None
    if last_day is None:
        warnings.append('No last working day is recorded.')
    elif _final_pay_open(last_day, _finished_months()):
        warnings.append(f'Payroll for {last_day:%B %Y}, the last month worked, is not approved by Finance in RADAI. '
                        'Their last salary and end of service pay would be left out.')
    waiting = PayrollAdjustment.objects.filter(employee_id=employee.pk, status='pending').count()
    if waiting:
        warnings.append(f'{waiting} pay item{"s" if waiting > 1 else ""} still waiting in Adjustments would not be paid.')
    if warnings and not confirm:
        raise RosterCheckError(' '.join(warnings), 'confirm')
    EmployeeMaster.objects.filter(pk=employee.pk).update(payroll_enabled=False, updated_at=timezone.now())
    return 'stop'
