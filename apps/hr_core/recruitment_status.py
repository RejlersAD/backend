"""Recruitment pipeline: the candidate statuses and which moves make sense from each one.

The database column is free text, so the list lives here and not in the model (no migration).
"""
from django.utils import timezone

# Pipeline order. Automatic moves (recruitment.advance_status) only ever go forward.
PIPELINE = ('Invited', 'Applied', 'Shortlisted', 'Interview', 'Selected', 'Management Approval', 'Offer Sent',
            'Offer Accepted', 'Pending docs', 'Hired', 'Onboarding', 'Joined')
# The order HR sees; the two "no" outcomes sit beside the step they belong to.
STATUSES = ('Invited', 'Applied', 'Shortlisted', 'Interview', 'Selected', 'Management Approval', 'Offer Sent',
            'Offer Accepted', 'Offer Declined', 'Pending docs', 'Hired', 'Onboarding', 'Joined', 'Withdrew', 'Did Not Join', 'Left Early',
            'Rejected')
EARLY = ('Invited', 'Applied', 'Shortlisted', 'Interview', 'Selected')
# A new candidate can be registered at any of these; later steps need the ones before them.
NEW_CANDIDATE = (*EARLY, 'Pending docs', 'Rejected')
# Waiting for a decision: nothing moves these on automatically and the person cannot be hired yet.
OFFER_OPEN = ('Management Approval', 'Offer Sent', 'Offer Declined')
# The candidate is an employee; reached only through "Convert to Employee".
HIRED = ('Hired', 'Onboarding', 'Joined')

# The person dropped out after accepting; recorded in Joining watch, which also does what follows from it.
ENDED = ('Withdrew', 'Did Not Join', 'Left Early')

# Where each offer step can be reached from (backwards moves are corrections).
OFFER_FROM = {
    'Management Approval': ('Selected', 'Pending docs', 'Offer Sent', 'Offer Declined'),
    'Offer Sent': ('Management Approval', 'Offer Accepted', 'Offer Declined'),
    'Offer Accepted': ('Offer Sent', 'Offer Declined'),
    'Offer Declined': ('Offer Sent', 'Offer Accepted', 'Pending docs'),
}
OFFER_AFTER = {'Management Approval': 'after Selected', 'Offer Sent': 'after Management Approval',
               'Offer Accepted': 'after Offer Sent', 'Offer Declined': 'after Offer Sent'}


def status_block(candidate, target):
    """(short hint, full message) for why HR cannot choose this status now, or ('', '')."""
    current = candidate.status
    if target == current:
        return '', ''
    if target not in STATUSES:
        return 'unknown', 'Choose a status from the list.'
    if current in ENDED:
        return 'use Undo in Joining watch', f'This candidate is recorded as {current}. Use Undo in Joining watch if that is wrong.'
    if target in ENDED:
        return 'use Joining watch', f'Record {target} in Joining watch, so the position and onboarding are handled too.'
    if candidate.employee_id or current in HIRED:
        if target not in ('Onboarding', 'Joined'):
            return 'already an employee', 'This candidate is already an employee; the status cannot change.'
        joining = candidate.employee.join_date if candidate.employee_id else None
        if target == 'Joined' and joining and joining > timezone.localdate():
            return f'from {joining:%d %b %Y}', f'The joining date is {joining:%d %b %Y}. Set Joined on or after that day.'
        return '', ''
    if target in HIRED:
        return 'use Convert to Employee', ('Use "Convert to Employee" to hire a candidate.' if target == 'Hired' else
                                           f'Use "Convert to Employee" first; {target} follows once the employee exists.')
    if target in OFFER_FROM and current not in OFFER_FROM[target]:
        hint = OFFER_AFTER[target]
        return hint, f'{target} comes {hint}. This candidate is at {current}.'
    if target in ('Management Approval', 'Offer Sent'):
        if candidate.interview_outcome == 'not_proceeding':
            return 'interview: not proceeding', 'The interview outcome is "Not proceeding". Change it before making an offer.'
        if not candidate.position.strip():
            return 'add the position first', 'Add the position (Edit candidate) before asking for approval or making an offer.'
    if target == 'Offer Sent' and not candidate.email.strip():
        return 'add the email first', 'Add the candidate\'s email (Edit candidate) before sending an offer.'
    if target in EARLY and current in ('Offer Sent', 'Offer Accepted', 'Offer Declined'):
        return 'offer already made', f'This candidate is at {current}. Go back to Management Approval first, or set Rejected.'
    if target == 'Pending docs' and current in OFFER_OPEN:
        return 'after Offer Accepted', 'Pending docs comes after Offer Accepted.'
    return '', ''


def status_note(current, target):
    """What HR is asked to write down with this move, or None."""
    if (current, target) == ('Management Approval', 'Offer Sent'):
        return {'label': 'Approved by (name)', 'required': True}
    if target in ('Offer Declined', 'Rejected'):
        return {'label': 'Reason', 'required': False}
    return None


def status_options(candidate, *, can_reject=True):
    """Every status in order, with whether HR can choose it now and, if not, a short hint."""
    options = []
    for value in STATUSES:
        hint = status_block(candidate, value)[0]
        if value == 'Rejected' and not hint and value != candidate.status and not can_reject:
            hint = 'needs approval permission'
        options.append({'value': value, 'allowed': not hint, 'hint': hint, 'note': status_note(candidate.status, value)})
    return options
