"""One view of everyone between "chosen" and "joined", shared by Onboarding and the HR Dashboard.

Read-only. It joins the candidate, the employee record and the onboarding case, and says what comes next, so nobody
drops out of sight between Talent Acquisition and Onboarding (for example when the employee form was never finished).
"""
from collections import Counter
from datetime import date, timedelta

from django.db.models import Count, Q
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.response import Response

from .joining_watch import EARLY_LEAVER_DAYS, PLAN, _events, joining_date, reference, reminder_counts
from .models import RecruitmentCandidate
from .recruitment_status import ENDED, HIRED

FOLLOWED = ('Selected', 'Management Approval', 'Offer Sent', 'Offer Accepted', 'Pending docs', *HIRED)
REVIEW = ('Applied', 'Shortlisted', 'Interview')
FORM_STATES = ('submitted', 'correction_requested', 'verified')


def _next_step(person, form, case, joins, today):
    """(stage, what to do next, where it is done, needs attention now)."""
    from .recruitment import conversion_block
    if person.status == 'Joined':
        return 'joined', 'Joined', 'onboarding', False
    if person.status in HIRED:
        if joins and joins <= today:
            return 'onboarding', 'Confirm they arrived', 'joining', True
        if case is None:
            return 'onboarding', 'No onboarding case. Open the employee to start it', 'onboarding', True
        if case.status == 'cancelled':
            return 'onboarding', 'The onboarding case was cancelled', 'onboarding', True
        if case.status == 'completed':
            return 'onboarding', 'Onboarding complete, waiting for the joining day', 'onboarding', False
        return 'onboarding', 'Finish the onboarding tasks', 'onboarding', case.overdue > 0
    if person.status == 'Management Approval':
        return 'offer', 'Record the management decision', 'candidate', False
    if person.status == 'Offer Sent':
        return 'offer', 'Record the answer to the offer', 'candidate', False
    if form == 'submitted':
        return 'offer', 'Review the pre-onboarding form', 'form', True
    if not conversion_block(person):
        return 'ready', 'Create the employee record', 'create', True
    return 'offer', 'Waiting for the pre-onboarding form', 'candidate', False


def hiring_progress(today=None):
    from apps.onboarding.models import OnboardingRecord
    today = today or timezone.localdate()
    since = today - timedelta(days=EARLY_LEAVER_DAYS)
    people = list(RecruitmentCandidate.objects.filter(status__in=FOLLOWED).exclude(
        status='Joined', employee__join_date__lt=since).select_related('employee').prefetch_related('form_invitations'))
    events = _events([person.pk for person in people])
    cases = {}
    for case in OnboardingRecord.objects.filter(
            canonical_employee__in=[person.employee_id for person in people if person.employee_id]).annotate(
            tasks=Count('checklist_items'), done=Count('checklist_items', filter=Q(checklist_items__completed=True)),
            overdue=Count('checklist_items', filter=Q(checklist_items__completed=False, checklist_items__due_date__lt=today)),
            ).order_by('created_at'):
        cases[case.canonical_employee_id] = case
    rows = []
    for person in people:
        plan = events.get(person.pk, {}).get(PLAN)
        joins = joining_date(person, plan.metadata if plan else {})
        states = [item.state for item in person.form_invitations.all()
                  if item.kind == 'pre_onboarding' and item.state in FORM_STATES]
        form = next((state for state in FORM_STATES if state in states), '')
        case = cases.get(person.employee_id) if person.employee_id else None
        stage, text, where, attention = _next_step(person, form, case, joins, today)
        rows.append({
            'id': person.pk, 'reference': reference(person.pk), 'name': person.name, 'position': person.position,
            'status': person.status, 'stage': stage, 'joining_date': joins, 'next_step': text, 'next_action': where,
            'attention': attention,
            # Listed under "Completed pre-onboarding forms" on the Onboarding page already.
            'in_forms': bool(form) and person.status not in HIRED,
            'employee': {'user_id': person.employee.user_id, 'number': person.employee.employee_number}
            if person.employee_id else None,
            'onboarding': {'id': case.pk, 'status': case.status, 'tasks': case.tasks, 'done': case.done,
                           'overdue': case.overdue} if case else None})
    order = {'ready': 0, 'onboarding': 1, 'offer': 2, 'joined': 3}
    rows.sort(key=lambda row: (row['stage'] == 'joined', not row['attention'], order[row['stage']],
                               row['joining_date'] or date.max, row['id']))
    stages = Counter(row['stage'] for row in rows)
    return {'rows': rows, 'counts': {
        'review': RecruitmentCandidate.objects.filter(status__in=REVIEW).count(),
        **{stage: stages[stage] for stage in ('offer', 'ready', 'onboarding', 'joined')},
        'dropped': RecruitmentCandidate.objects.filter(
            status__in=(*ENDED, 'Offer Declined'), updated_at__date__gte=today - timedelta(days=365)).count()},
        'alerts': reminder_counts(today)}


class HiringProgressMixin:
    """On the candidate register, so the register's HR-only permission applies."""

    @action(detail=False, methods=['get'], url_path='hiring-progress')
    def hiring_progress(self, request):
        return Response(hiring_progress())
