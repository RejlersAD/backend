"""How far each open position is: places filled, time left, how urgent it is, and the one thing to do next.

Candidates belong to a position by its title, as everywhere in Talent Acquisition. Only people hired after the
position was opened fill it, so an earlier hire with the same title is not counted.
"""
from collections import Counter

from django.utils import timezone

from .models import RecruitmentCandidate, RecruitmentOpening
from .recruitment_status import ENDED, HIRED

GROUPS = (('new', ('Invited', 'Applied')), ('shortlisted', ('Shortlisted',)), ('interview', ('Interview',)),
          ('offer', ('Selected', 'Management Approval', 'Offer Sent', 'Offer Accepted', 'Pending docs')),
          ('hired', HIRED))
OUT = (*ENDED, 'Offer Declined', 'Rejected')
CLOSE_DAYS = 30       # this near the target date, everyone needed should at least be at offer stage
QUIET_DAYS = 14       # open this long without a single candidate


def key(title):
    return title.strip().lower()


def people_by_title():
    """One read for the whole list, instead of one per position."""
    people = {}
    for person in RecruitmentCandidate.objects.select_related('employee').order_by('-created_at', '-pk'):
        people.setdefault(key(person.position), []).append(person)
    titles = RecruitmentOpening.objects.filter(is_open=True).exclude(source='rejlers_careers').values_list('title', flat=True)
    return people, Counter(key(title) for title in titles)


def _hired_for(person, opening):
    since = person.employee.created_at if person.employee_id else person.created_at
    return since >= opening.created_at


def _names(people):
    return people[0].name if len(people) == 1 else f'{len(people)} people'


def _next_step(opening, active, remaining):
    """(what to do, which button does it, candidate id when it is about one person). The furthest step first."""
    if remaining <= 0:
        return 'All places are filled. Close the position', 'close', None

    def at(*statuses):
        return [person for person in active if person.status in statuses]
    steps = (
        (at('Selected', 'Offer Accepted'), 'Convert {} to an employee when the offer is agreed', 'candidate'),
        (at('Pending docs'), 'Check the pre-onboarding form of {}', 'candidate'),
        (at('Offer Sent'), 'Get the answer to the offer from {}', 'candidate'),
        (at('Management Approval'), 'Get the management decision on {}', 'candidate'),
        (at('Interview'), 'Record the interview result of {}', 'candidate'),
        (at('Shortlisted'), 'Arrange the interview of {}', 'candidate'),
        (at('Applied'), 'Review {}', 'candidate'),
    )
    for people, text, action in steps:
        if people:
            return text.format(_names(people)), action, people[0].pk
    return 'No active candidates. Send an application link', 'link', None


def opening_progress(opening, people, same_title, today=None):
    today = today or timezone.localdate()
    counts, active, out = {name: 0 for name, _ in GROUPS}, [], 0
    for person in people:
        if person.status in OUT:
            out += 1
        elif person.status in HIRED:
            counts['hired'] += _hired_for(person, opening)
        else:
            active.append(person)
            for name, statuses in GROUPS:
                counts[name] += person.status in statuses
    needed = max(1, opening.positions or 1)
    remaining = max(0, needed - counts['hired'])
    days_open = max(0, (today - timezone.localtime(opening.created_at).date()).days)
    days_left = (opening.target_join_date - today).days if opening.target_join_date else None
    reason = ''
    if not opening.is_open:
        health = 'closed'
    elif not remaining:
        health = 'filled'
    elif days_left is not None and days_left < 0:
        health, reason = 'overdue', f'The target date passed {-days_left} day{"" if days_left == -1 else "s"} ago'
    elif days_left is not None and days_left <= CLOSE_DAYS and counts['offer'] < remaining:
        short = remaining - counts['offer']
        health, reason = 'risk', (f'{days_left} day{"" if days_left == 1 else "s"} left and {short} '
                                  f'place{"" if short == 1 else "s"} without anyone at offer stage')
    elif not active and days_open >= QUIET_DAYS:
        health, reason = 'risk', f'Open for {days_open} days without an active candidate'
    else:
        health = 'on_track'
    text, action, candidate = _next_step(opening, active, remaining) if opening.is_open else ('', '', None)
    return {'needed': needed, 'filled': counts['hired'], 'remaining': remaining if opening.is_open else 0, 'stages': counts,
            'out': out, 'days_open': days_open, 'days_left': days_left, 'health': health, 'reason': reason,
            'next_step': text, 'next_action': action, 'next_candidate': candidate,
            'same_title': opening.is_open and same_title.get(key(opening.title), 0) > 1}
