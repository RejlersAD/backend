"""Joining watch: people who accepted an offer, how likely they are to drop out, and what to do when they do.

Everything recorded here is appended to the HR audit ledger (HR-only, no table of its own): the joining plan,
each check-in and each withdrawal. The latest event of a kind is the current value. The ledger is permanent, so
only fixed choices, dates and candidate ids are written to it, never free text about a person.

The risk is a short list of rules HR can read, not a prediction. It never uses who the person is
(nationality, age, gender, family).
"""
from collections import Counter
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .governance import audit
from .models import HRAuditEvent, RecruitmentCandidate, RecruitmentOpening
from .recruitment_status import ENDED, PIPELINE

PLAN, CHECK_IN, WITHDRAWN, RESTORED = ('recruitment.joining_plan', 'recruitment.check_in', 'recruitment.withdrawn',
                                       'recruitment.withdrawal_undone')
BEFORE_JOINING = ('Offer Accepted', 'Pending docs', 'Hired', 'Onboarding')
EARLY_LEAVER_DAYS = 90
CONTACT_DAYS = 7
DEFAULT_DAYS = {'search_days': 60, 'backup_days': 30}
ANSWERS = {'confirmed': 'Confirmed', 'unsure': 'Unsure', 'no_reply': 'No reply'}
OUTCOMES = {'withdrew': 'Withdrew', 'did_not_join': 'Did Not Join', 'left_early': 'Left Early'}
REASONS = {'personal': 'Personal or family', 'better_offer': 'Better offer', 'counter_offer': 'Kept by current employer',
           'salary': 'Salary or benefits', 'visa': 'Relocation or visa', 'slow_process': 'Our process took too long',
           'other': 'Another reason', 'not_given': 'No reason given'}
# People who could step in: known to HR, not hired, not turned down.
BACKUP_FROM = ('Applied', 'Shortlisted', 'Interview', 'Selected', 'Management Approval')


def reference(pk):
    return f'CAN-{pk:04d}'


def _events(ids):
    """{candidate id: {action: latest event}} for the ledger entries used here."""
    latest = {}
    rows = HRAuditEvent.objects.filter(
        object_type='recruitment_candidate', object_id__in=[str(pk) for pk in ids],
        action__in=(PLAN, CHECK_IN, WITHDRAWN, 'recruitment.status', 'recruitment.converted')).order_by('created_at')
    for event in rows:
        latest.setdefault(int(event.object_id), {})[event.action] = event
        if event.action == CHECK_IN and event.metadata.get('answer') != 'no_reply':
            latest[int(event.object_id)]['contact'] = event
    return latest


def _parse(value):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def joining_date(candidate, plan):
    return candidate.employee.join_date if candidate.employee_id else _parse(plan.get('joining_date'))


def assess(*, today, joins, answer, contact_days, resignation, form_done, arrived=False):
    """(level, [reasons]) from the facts HR recorded."""
    if arrived:
        return 'joined', []
    points, reasons = 0, []

    def add(weight, text):
        nonlocal points
        points += weight
        reasons.append(text)

    days = (joins - today).days if joins else None
    if days is None:
        add(1, 'Joining date not agreed yet')
    elif days <= 0:
        add(5, 'Joining day is today: confirm they arrived' if days == 0 else
            f'Joining date passed {-days} day{"" if days == -1 else "s"} ago and arrival is not confirmed')
    if answer == 'unsure':
        add(4, 'Said they are unsure at the last check-in')
    elif answer == 'no_reply':
        add(3, 'Did not reply to the last check-in')
    if contact_days >= CONTACT_DAYS:
        add(1, f'Last contact was {contact_days} days ago')
    if not resignation:
        add(2 if days is not None and days <= 30 else 1, 'Resignation from current employer not confirmed')
    if not form_done:
        add(1, 'Pre-onboarding form not submitted')
    return ('high' if points >= 5 else 'medium' if points >= 2 else 'low'), reasons


def _watched(today):
    people = RecruitmentCandidate.objects.select_related('employee').prefetch_related('form_invitations')
    waiting = list(people.filter(status__in=BEFORE_JOINING))
    joined = list(people.filter(status='Joined', employee__join_date__gte=today - timedelta(days=EARLY_LEAVER_DAYS)))
    ended = list(people.filter(status__in=ENDED, updated_at__date__gte=today - timedelta(days=365)))
    return waiting + joined + ended


def watch(today=None):
    """Everything the Joining watch screen shows."""
    today = today or timezone.localdate()
    people = _watched(today)
    events = _events([person.pk for person in people])
    pool = list(RecruitmentCandidate.objects.filter(status__in=BACKUP_FROM, employee__isnull=True).exclude(
        interview_outcome='not_proceeding').only('pk', 'name', 'position', 'department', 'status', 'interview_outcome'))
    available = {person.pk: person for person in pool}
    deadlines = {title.strip().casefold(): target for title, target in RecruitmentOpening.objects.filter(
        target_join_date__isnull=False).order_by('created_at').values_list('title', 'target_join_date')}
    rows, reasons = [], Counter()
    for person in people:
        found = events.get(person.pk, {})
        plan = found[PLAN].metadata if PLAN in found else {}
        joins = joining_date(person, plan)
        row = {'id': person.pk, 'reference': reference(person.pk), 'name': person.name, 'position': person.position,
               'status': person.status, 'joining_date': joins, 'days_to_join': (joins - today).days if joins else None,
               'date_from_employee': bool(person.employee_id)}
        if person.status in ENDED:
            details = found[WITHDRAWN].metadata if WITHDRAWN in found else {}
            reasons[REASONS.get(details.get('reason'), 'No reason given')] += 1
            row.update(level='closed', reasons=[], outcome={
                'reason': REASONS.get(details.get('reason'), 'No reason given'),
                'date': found[WITHDRAWN].created_at if WITHDRAWN in found else person.updated_at,
                'position_result': details.get('position_result', ''), 'onboarding_stopped': bool(details.get('onboarding')),
                'account_closed': bool(details.get('account_closed')),
                'account_open': bool(person.employee_id and not details.get('account_closed')),
                'can_undo': not details.get('account_closed')})
        else:
            started = found.get('recruitment.converted') or found.get('recruitment.status')
            contact = found.get('contact')
            since = max(filter(None, [contact and contact.created_at, started and started.created_at]),
                        default=person.updated_at)
            contact_days = max(0, (today - timezone.localtime(since).date()).days)
            answer = found[CHECK_IN].metadata.get('answer') if CHECK_IN in found else ''
            form_done = any(form.kind == 'pre_onboarding' and form.state in ('submitted', 'verified')
                            for form in person.form_invitations.all())
            level, why = assess(today=today, joins=joins, answer=answer, contact_days=contact_days,
                                resignation=bool(plan.get('resignation_confirmed')), form_done=form_done,
                                arrived=person.status == 'Joined')
            row.update(level=level, reasons=why, check_in_due=level != 'joined' and contact_days >= CONTACT_DAYS,
                       arrival_due=level != 'joined' and bool(joins and joins <= today),
                       last_check_in=found[CHECK_IN].created_at if CHECK_IN in found else None,
                       last_answer=ANSWERS.get(answer, ''))
        backup = available.get(plan.get('backup'))
        days = {key: plan.get(key) or default for key, default in DEFAULT_DAYS.items()}
        target = deadlines.get(person.position.strip().casefold()) or joins
        late = {key: max(0, (today + timedelta(days=value) - target).days) if target else None for key, value in days.items()}
        row.update(
            plan={'joining_date': plan.get('joining_date') or '', 'resignation_confirmed': bool(plan.get('resignation_confirmed')),
                  'backup': backup.pk if backup else None, **days},
            backup={'id': backup.pk, 'name': backup.name, 'status': backup.status} if backup else None,
            backup_lost=bool(plan.get('backup') and not backup),
            forecast={'deadline': target, 'with_backup': late['backup_days'], 'new_search': late['search_days']},
            suggestions=suggest(person, pool))
        rows.append(row)
    order = {'high': 0, 'medium': 1, 'low': 2, 'joined': 3, 'closed': 4}
    rows.sort(key=lambda row: (order[row['level']], row['joining_date'] or date.max, row['id']))
    return {'rows': rows, 'withdrawal_reasons': [{'reason': reason, 'count': count} for reason, count in reasons.most_common()]}


def suggest(person, pool):
    """Possible backups: same position first, then same department, the furthest along first. HR decides."""
    position, department = person.position.strip().casefold(), person.department.strip().casefold()
    fits = []
    for other in pool:
        same_position = bool(position) and other.position.strip().casefold() == position
        if other.pk != person.pk and (same_position or (department and other.department.strip().casefold() == department)):
            fits.append((not same_position, other.interview_outcome != 'suitable', -PIPELINE.index(other.status), other.pk, other))
    return [{'id': other.pk, 'name': other.name, 'position': other.position, 'status': other.status,
             'same_position': not different} for different, _, _, _, other in sorted(fits, key=lambda fit: fit[:4])[:20]]


def reminder_counts(today=None):
    rows = watch(today)['rows']
    return {'high': sum(row['level'] == 'high' for row in rows),
            'check_in': sum(bool(row.get('check_in_due')) for row in rows),
            'arrival': sum(bool(row.get('arrival_due')) for row in rows)}


def send_daily_reminder():
    """One in-app reminder a day to HR: numbers only, no names."""
    from django.contrib.auth import get_user_model
    from apps.notifications.services import NotificationService
    counts = reminder_counts()
    parts = [text for key, text in (
        ('arrival', f"{counts['arrival']} joining today or overdue: confirm they arrived"),
        ('check_in', f"{counts['check_in']} due a check-in"), ('high', f"{counts['high']} at high risk")) if counts[key]]
    if not parts:
        return {**counts, 'sent': 0}
    people = get_user_model().objects.filter(
        is_active=True, rbac_profile__is_deleted=False, rbac_profile__roles__is_active=True,
        rbac_profile__roles__code__in=('hr_manager', 'hr_admin')).distinct()
    for person in people:
        NotificationService.create_notification(
            recipient=person, title='Joining watch', message='. '.join(parts) + '.', category='INFO',
            priority='HIGH' if counts['arrival'] or counts['high'] else 'NORMAL', force_in_app=True, send_email=False,
            action_url='/hr/talent-acquisition?view=joining', action_label='Open Joining watch', metadata=counts)
    return {**counts, 'sent': len(people)}


def _reopen_position(title):
    """(sentence for HR, opening or None)."""
    matches = RecruitmentOpening.objects.select_for_update().filter(
        title__iexact=title.strip()).order_by('-created_at') if title.strip() else RecruitmentOpening.objects.none()
    opening = next((item for item in matches if item.is_open), None)
    if opening:
        return 'The position is still open', opening
    opening = next((item for item in matches if item.source != 'rejlers_careers'), None)
    if opening is None and matches:
        return 'The position is closed on the careers website. Reopen it there', None
    if opening is None:
        return 'No matching position was found. Add it under Open positions', None
    opening.is_open = True
    opening.save(update_fields=['is_open', 'updated_at'])
    return 'The position was reopened', opening


def _stop_onboarding(candidate):
    from apps.onboarding.models import OnboardingRecord
    record = OnboardingRecord.objects.select_for_update().filter(canonical_employee=candidate.employee).exclude(
        status__in=('completed', 'cancelled')).first() if candidate.employee_id else None
    if record is None:
        return None
    before = record.status
    record.status = 'cancelled'
    record.save(update_fields=['status', 'updated_at'])
    return {'id': record.pk, 'status': before}


class JoiningWatchMixin:
    """Actions on the candidate register; the register's HR-only permission applies to all of them."""

    def _locked(self, statuses, message):
        candidate = RecruitmentCandidate.objects.select_for_update().get(pk=self.get_object().pk)
        if candidate.status not in statuses:
            raise ValidationError({'detail': f'{message} This candidate is at {candidate.status}.'})
        return candidate

    def _record(self, candidate, action_name, label, **metadata):
        audit(actor=self.request.user, action=action_name, object_type='recruitment_candidate', object_id=candidate.pk,
              request=self.request, metadata={'label': label, **metadata})

    @action(detail=False, methods=['get'], url_path='joining-watch')
    def joining_watch(self, request):
        return Response({**watch(), 'choices': {
            'reasons': [{'value': key, 'label': label} for key, label in REASONS.items()]}})

    @action(detail=True, methods=['post'], url_path='joining-plan')
    @transaction.atomic
    def save_joining_plan(self, request, pk=None):
        candidate = self._locked(BEFORE_JOINING, 'A joining plan is for people who accepted an offer.')
        data = request.data
        joins = _parse(data.get('joining_date')) if data.get('joining_date') else None
        if data.get('joining_date') and (joins is None or abs((joins - timezone.localdate()).days) > 730):
            raise ValidationError({'detail': 'Enter a valid joining date.'})
        plan = {'joining_date': str(joins) if joins else '', 'resignation_confirmed': data.get('resignation_confirmed') is True,
                'backup': None}
        if data.get('backup'):
            allowed = RecruitmentCandidate.objects.filter(status__in=BACKUP_FROM, employee__isnull=True).exclude(
                pk=candidate.pk).exclude(interview_outcome='not_proceeding')
            backup = allowed.filter(pk=data['backup']).first() if str(data['backup']).isdigit() else None
            if backup is None:
                raise ValidationError({'detail': 'This backup candidate is no longer available. Choose another one.'})
            plan['backup'] = backup.pk
        for key, label in (('search_days', 'a new search'), ('backup_days', 'the backup')):
            value = str(data.get(key) or DEFAULT_DAYS[key])
            if not value.isdigit() or not 1 <= int(value) <= 365:
                raise ValidationError({'detail': f'Enter between 1 and 365 days for {label}.'})
            plan[key] = int(value)
        backup_text = f", backup {reference(plan['backup'])}" if plan['backup'] else ''
        self._record(candidate, PLAN, f"Joining plan updated{backup_text}", **plan)
        return Response({'saved': True})

    @action(detail=True, methods=['post'], url_path='check-in')
    @transaction.atomic
    def mark_check_in(self, request, pk=None):
        candidate = self._locked(BEFORE_JOINING, 'Check-ins are for people who accepted an offer.')
        answer = request.data.get('answer')
        if answer not in ANSWERS:
            raise ValidationError({'detail': 'Choose Confirmed, Unsure or No reply.'})
        self._record(candidate, CHECK_IN, f'Check-in: {ANSWERS[answer]}', answer=answer)
        return Response({'saved': True})

    @action(detail=True, methods=['post'], url_path='withdrawal')
    @transaction.atomic
    def mark_withdrawal(self, request, pk=None):
        """The person will not join, did not arrive, or left early: do everything that follows, once."""
        outcome, reason = request.data.get('outcome'), request.data.get('reason')
        if outcome not in OUTCOMES:
            raise ValidationError({'detail': 'Choose what happened.'})
        if reason not in REASONS:
            raise ValidationError({'detail': 'Choose a reason.'})
        candidate = self._locked(('Joined',) if outcome == 'left_early' else BEFORE_JOINING,
                                 'Left soon after joining is for people who have joined.' if outcome == 'left_early' else
                                 'This outcome is for people who have not joined yet.')
        close = request.data.get('close_account') is True
        if close and not candidate.employee_id:
            raise ValidationError({'detail': 'This person has no employee account to close.'})
        previous = candidate.status
        position_result, opening = _reopen_position(candidate.position)
        onboarding = _stop_onboarding(candidate)
        closed = False
        if close:
            from apps.onboarding.rbac import can_manage_offboarding
            from apps.onboarding.separation import separate_employee
            if not can_manage_offboarding(request.user):
                raise PermissionDenied('Only HR may close employee accounts.')
            if not candidate.employee.user_id:
                raise ValidationError({'detail': 'This employee has no RADAI account to close.'})
            separate_employee(actor=request.user, user=candidate.employee.user, separation_type='resignation',
                              last_working_day=timezone.localdate(), deactivate_now=True, request=request,
                              reason=f'{OUTCOMES[outcome]} (recorded in Joining watch)')
            closed = True
        candidate.status = OUTCOMES[outcome]
        candidate.save(update_fields=['status', 'updated_at'])
        self._record(candidate, WITHDRAWN, f'{OUTCOMES[outcome]}: {REASONS[reason]}', outcome=outcome, reason=reason,
                     previous_status=previous, position_result=position_result, account_closed=closed,
                     onboarding=onboarding)
        self._tell_requester(opening)
        return Response({'saved': True})

    def _tell_requester(self, opening):
        """The manager who asked for the position learns it is open again: no name and no reason."""
        requester = opening.requisition.requester if opening and opening.requisition_id else None
        if not requester or not requester.is_active:
            return
        from apps.notifications.services import NotificationService
        title = opening.title
        transaction.on_commit(lambda: NotificationService.create_notification(
            recipient=requester, title='Position open again', category='INFO', priority='HIGH', force_in_app=True, send_email=False,
            message=f'The selected candidate for {title} will not continue. HR is finding a replacement.',
            action_url=f'/requisition-approvals/{opening.requisition_id}', action_label='Open the request',
            metadata={'opening_id': opening.pk}), robust=True)

    @action(detail=True, methods=['post'], url_path='withdrawal/undo')
    @transaction.atomic
    def restore_withdrawal(self, request, pk=None):
        """Undo a withdrawal recorded by mistake; not possible once the account was closed."""
        candidate = self._locked(ENDED, 'There is no withdrawal to undo.')
        details = _events([candidate.pk]).get(candidate.pk, {}).get(WITHDRAWN)
        details = details.metadata if details else {}
        if details.get('account_closed') or not details.get('previous_status'):
            raise ValidationError({'detail': 'The employee account was closed, so this cannot be undone here.'})
        stopped = details.get('onboarding')
        if stopped:
            from apps.onboarding.models import OnboardingRecord
            OnboardingRecord.objects.filter(pk=stopped['id'], status='cancelled').update(
                status=stopped['status'], updated_at=timezone.now())
        candidate.status = details['previous_status']
        candidate.save(update_fields=['status', 'updated_at'])
        self._record(candidate, RESTORED, f'Withdrawal undone, back to {candidate.status}', restored_status=candidate.status)
        return Response({'saved': True})
