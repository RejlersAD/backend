"""AI Champion KPI targets measured from stored records only.

Nothing here is estimated or filled in: a figure without records is None with a
state. Every headline count is produced by the same query as its record list.
"""
from calendar import monthrange
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Q, Sum
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.activity.models import SystemActivity
from apps.hr_core.models import EmployeeMaster

from .ai_champion_models import ActivityEvent
from .ai_outcome_models import AIOutcomeEvidence
from .ai_training_models import RadaiTrainingCompletion
from .models import AuditLog, Organization
from .organization_entities import DEFAULT_ENTITY, ORGANIZATION_CODES

DUBAI = ZoneInfo('Asia/Dubai')
ACTIVE_TARGET = 70
RELEASED_TARGET = 5
FTE_TARGET = 25
TRAINED_TARGET = 100
TRAINING_DEADLINE = getattr(settings, 'AI_KPI_TRAINING_DEADLINE', date(2027, 6, 30))
FTE_HOURS = getattr(settings, 'AI_KPI_FTE_HOURS_PER_MONTH', 160)
ACTIVE_DAYS = 30
TREND_MONTHS = 6
PAST_MONTH_CACHE_SECONDS = 24 * 60 * 60
STAFF_STATUSES = ['active', 'probation', 'notice_period']
DELIVERY = Q(department__istartswith='delivery')
MEASURED_NET = F('baseline_minutes') - F('ai_minutes') - F('review_minutes') - F('rework_minutes')


class KpiQuery(serializers.Serializer):
    department = serializers.ChoiceField(choices=['all', 'delivery'], default='all')


class RecordQuery(KpiQuery):
    kind = serializers.ChoiceField(choices=['active', 'trained', 'released', 'worked', 'cost'])
    state = serializers.ChoiceField(choices=['', 'yes', 'no', 'estimated', 'pending'], default='')
    month = serializers.RegexField(r'^2\d{3}-(0[1-9]|1[0-2])$', required=False, default='')
    search = serializers.CharField(max_length=120, required=False, allow_blank=True, default='')
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.ChoiceField(choices=[10, 25, 50], default=10)


# Periods (Asia/Dubai)
def month_bounds(year, month):
    start = datetime(year, month, 1, tzinfo=DUBAI)
    return start, datetime(year + month // 12, month % 12 + 1, 1, tzinfo=DUBAI)


def recent_months(now, count=TREND_MONTHS):
    local = now.astimezone(DUBAI)
    total = local.year * 12 + local.month - 1
    return [(n // 12, n % 12 + 1) for n in range(total - count + 1, total + 1)]


def _key(year, month):
    return f'{year}-{month:02d}'


def _month_of(moment):
    local = moment.astimezone(DUBAI)
    return _key(local.year, local.month)


def _parse(key):
    return tuple(int(part) for part in key.split('-'))


def _pct(part, whole, places=1):
    return round(float(part) / float(whole) * 100, places) if whole else None


# Staff and activity
def staff_scope(organization_id=None, department='all', current=True):
    """HR employees. ``current`` keeps only working staff with an active RADAI account."""
    rows = EmployeeMaster.objects.all()
    if current:
        rows = rows.filter(employment_status__in=STAFF_STATUSES, user__is_active=True,
                           user__rbac_profile__status='active', user__rbac_profile__is_deleted=False)
    if organization_id is not None:
        code = Organization.objects.filter(pk=organization_id).values_list('code', flat=True).first()
        entity = next((e for e, c in ORGANIZATION_CODES.items() if c == code), None)
        branch = Q(branch=entity) if entity else Q(pk__in=[])
        if entity == DEFAULT_ENTITY:
            branch |= Q(branch='')
        no_profile = Q(user__isnull=True) | Q(user__rbac_profile__isnull=True)
        rows = rows.filter(Q(user__rbac_profile__organization_id=organization_id) | (no_profile & branch))
    return rows.filter(DELIVERY) if department == 'delivery' else rows


def _active_user_ids(start, end):
    """Accounts with a signed-in request or recorded screen visit from ``start`` up to ``end``.

    One pass over the period for everyone: looking up each person separately takes minutes on a large activity log.
    """
    period = {'user_id__isnull': False, 'timestamp__gte': start, 'timestamp__lt': end}
    requests = SystemActivity.objects.filter(activity_type='api_request', **period)
    screens = ActivityEvent.objects.filter(**period)
    return {pk for rows in (requests, screens) for pk in rows.order_by().values_list('user_id', flat=True).distinct()}


def _past_active_user_ids(start, end):
    """The same for a finished month. Its activity no longer changes, so it is read once a day."""
    key = f'ai-kpi-active-users:{end.date().isoformat()}:{ACTIVE_DAYS}'
    found = cache.get(key)
    if found is None:
        found = _active_user_ids(start, end)
        cache.set(key, found, PAST_MONTH_CACHE_SECONDS)
    return found


def _last_seen(user_ids, end):
    """{account: latest activity before ``end``} for the people on one page."""
    seen = {}
    for rows in (SystemActivity.objects.filter(activity_type='api_request'), ActivityEvent.objects.all()):
        latest = rows.filter(user_id__in=user_ids, timestamp__lt=end).order_by().values('user_id').annotate(last=Max('timestamp'))
        for row in latest:
            seen[row['user_id']] = max(filter(None, (seen.get(row['user_id']), row['last'])))
    return seen


def _active_kpi(staff, total, now):
    first = (SystemActivity.objects.filter(activity_type='api_request').order_by('timestamp')
             .values_list('timestamp', flat=True).first())
    count = staff.filter(user_id__in=_active_user_ids(now - timedelta(days=ACTIVE_DAYS), now)).count()
    trend = []
    for year, month in recent_months(now):
        end = month_bounds(year, month)[1]
        row = {'month': _key(year, month), 'partial': end > now, 'value': None, 'numerator': None, 'denominator': None}
        start = end - timedelta(days=ACTIVE_DAYS)
        if row['partial']:
            row.update(numerator=count, denominator=total, value=_pct(count, total))
        elif first and first <= start:
            # Dated staff history does not exist, so past months use today's staff who had joined by then.
            joined = staff.filter(join_date__lt=end.date())
            used, size = joined.filter(user_id__in=_past_active_user_ids(start, end)).count(), joined.count()
            row.update(numerator=used, denominator=size, value=_pct(used, size))
        trend.append(row)
    needed = -(-total * ACTIVE_TARGET // 100)
    return {'value': _pct(count, total), 'numerator': count, 'denominator': total, 'target': ACTIVE_TARGET,
            'target_count': needed, 'gap_count': max(needed - count, 0), 'trend': trend,
            'state': 'recorded' if total and (first or count) else 'no_records',
            'recording_since': first}


# Released hours
def _evidence(organization_id=None, month=''):
    rows = AIOutcomeEvidence.objects.all()
    if organization_id is not None:
        rows = rows.filter(organization_id=organization_id)
    if month:
        start, end = month_bounds(*_parse(month))
        rows = rows.filter(created_at__gte=start, created_at__lt=end)
    return rows


def _hours(rows):
    return round((rows.aggregate(total=Sum(MEASURED_NET))['total'] or 0) / 60, 2)


def _worked_rows(organization_id=None):
    """Delivery rows of each full-month ValueFrame report, keyed by month."""
    from apps.timesheet.identity import norm_code
    from apps.timesheet.models import ValueFrameEntry, ValueFrameImport
    imports = {}
    for item in ValueFrameImport.objects.order_by('-period_start', '-uploaded_at'):
        first, last = item.period_start, item.period_end
        if (first.day == 1 and (first.year, first.month) == (last.year, last.month)
                and last.day == monthrange(last.year, last.month)[1]):
            imports.setdefault(_key(first.year, first.month), item.pk)
    if not imports:
        return {}
    # Anyone recorded in Delivery counts, including people who have since left.
    codes = {norm_code(code) for pair in staff_scope(organization_id, 'delivery', current=False)
             .values_list('employee_code', 'emp_code') for code in pair if code}
    month_of = {pk: month for month, pk in imports.items()}
    result = {}
    for row in ValueFrameEntry.objects.filter(vf_import_id__in=month_of).order_by('employee_name', 'employee_code'):
        if row.employee_code in codes:
            result.setdefault(month_of[row.vf_import_id], []).append(row)
    return result


def _released_kpi(organization_id, worked, now, delivery_staff):
    evidence = _evidence(organization_id)
    current = _month_of(now)
    hours = {month: round(sum(r.normal_hours for r in rows), 2) for month, rows in worked.items()}

    def summary(month):
        rows = _evidence(organization_id, month).filter(status='approved', measurement='measured')
        records, base = rows.count(), hours.get(month)
        saved = _hours(rows) if records else None
        return {'month': month, 'partial': month == current, 'records': records, 'numerator': saved, 'denominator': base,
                'value': _pct(saved, base, 2) if records and base else None,
                'fte': round(saved / FTE_HOURS, 1) if records else None}

    months = {_month_of(t) for t in evidence.filter(status='approved', measurement='measured').values_list('created_at', flat=True)}
    comparable = [m for m in months if hours.get(m)]
    # Prefer the newest month that has both sides; otherwise show the hours alone.
    chosen = max(comparable or months, default=None)
    head = summary(chosen) if chosen else {}
    base = head.get('denominator')
    target_hours = round(base * RELEASED_TARGET / 100, 1) if base else None
    estimated = _evidence(organization_id, chosen or current).filter(status='approved', measurement='self_reported')
    return {'value': head.get('value'), 'month': chosen, 'numerator': head.get('numerator'), 'denominator': base,
            'target': RELEASED_TARGET, 'target_hours': target_hours,
            'gap_hours': round(max(target_hours - head['numerator'], 0), 1) if target_hours is not None else None,
            'records': head.get('records', 0), 'fte': head.get('fte'), 'fte_target': FTE_TARGET, 'fte_hours': FTE_HOURS,
            'estimate_month': chosen or current, 'estimated_records': estimated.count(), 'estimated_hours': _hours(estimated),
            'pending_records': evidence.filter(status='pending').count(),
            'state': 'no_records' if not head else 'recorded' if base else 'no_worked_hours',
            'delivery_staff': delivery_staff, 'headcount_fte': round(delivery_staff * RELEASED_TARGET / 100, 1),
            'latest_worked_month': max(hours, default=None), 'trend': [summary(_key(y, m)) for y, m in recent_months(now)]}


# Training
def _trained_kpi(staff, total, now):
    today = now.astimezone(DUBAI).date()
    records = RadaiTrainingCompletion.objects.filter(voided_at__isnull=True, employee__in=staff)
    count = records.count()
    trend = []
    for year, month in recent_months(now):
        end = month_bounds(year, month)[1].date()
        partial = end > today
        if partial:
            done, size = count, total
        else:
            done = records.filter(completed_on__lt=end, employee__join_date__lt=end).count()
            size = staff.filter(join_date__lt=end).count()
        trend.append({'month': _key(year, month), 'partial': partial, 'numerator': done if count else None,
                      'denominator': size if count else None, 'value': _pct(done, size) if count else None})
    remaining, days = total - count, (TRAINING_DEADLINE - today).days
    needed = int(-(-remaining // max(days / 30.4375, 1))) if remaining and days >= 0 else 0
    recent = records.filter(completed_on__gt=today - timedelta(days=90)).count() / 3
    pace = 'reached' if not remaining else 'overdue' if days < 0 else 'on_pace' if recent >= needed else 'behind'
    return {'value': _pct(count, total) if count else None, 'numerator': count, 'denominator': total, 'target': TRAINED_TARGET,
            'gap_count': remaining, 'deadline': TRAINING_DEADLINE, 'needed_per_month': needed, 'pace': pace if count else None,
            'state': 'recorded' if count else 'no_records', 'trend': trend}


# Engineering context
def can_view_worked_hours(user):
    from apps.timesheet.views import _can_manage_attendance
    return _can_manage_attendance(user)


def can_view_cost(user):
    profile = getattr(user, 'rbac_profile', None)
    return bool(user.is_superuser or (profile and profile.roles.filter(code='super_admin', is_active=True).exists()))


def _cost_rows():
    from apps.project_control.models import ApprovedHourEntry
    return ApprovedHourEntry.objects.filter(status='approved', is_deleted=False, hourly_cost_rate__gt=0)


def _engineering(user, worked, released):
    efficiency = {'state': 'restricted', 'value': None, 'month': None}
    if can_view_worked_hours(user):
        month = max(worked, default=None)
        efficiency.update(state='no_records')
        if month:
            hours = sum(r.normal_hours for r in worked[month])
            invoiced = sum(r.invoicing_hours for r in worked[month])
            efficiency = {'state': 'recorded', 'value': _pct(invoiced, hours), 'month': month,
                          'numerator': round(invoiced, 2), 'denominator': round(hours, 2)}
    cost = {'state': 'restricted', 'value': None, 'month': None}
    if can_view_cost(user):
        latest = _cost_rows().aggregate(last=Max('work_date'))['last']
        cost.update(state='no_records')
        if latest:
            rows = _cost_rows().filter(work_date__year=latest.year, work_date__month=latest.month)
            totals = rows.order_by().values('currency').annotate(total_hours=Sum('hours'), total_cost=Sum(F('hours') * F('hourly_cost_rate')))
            # Currencies are never added together.
            cost = {'state': 'recorded', 'month': _key(latest.year, latest.month), 'records': rows.count(),
                    'value': [{'currency': r['currency'], 'per_hour': round(float(r['total_cost'] / r['total_hours']), 2)}
                              for r in totals.order_by('currency')]}
    return {'efficiency': efficiency, 'cost_per_hour': cost,
            'capacity': {'fte': released['fte'], 'hours': released['numerator'], 'month': released['month']}}


def kpi_report(user, organization_id=None, department='all', now=None):
    now = now or timezone.now()
    staff = staff_scope(organization_id, department)
    total = staff.count()
    worked = _worked_rows(organization_id)
    released = _released_kpi(organization_id, worked, now, staff_scope(organization_id, 'delivery').count())
    return {'generated_at': now, 'timezone': 'Asia/Dubai', 'scope': 'All organizations' if organization_id is None else 'Your organization',
            'department': department, 'active_days': ACTIVE_DAYS, 'active_users': _active_kpi(staff, total, now),
            'released_hours': released, 'trained': _trained_kpi(staff, total, now), 'engineering': _engineering(user, worked, released)}


# Records behind the figures
def _name(user):
    return (user.get_full_name() or user.email) if user else None


def _person(row):
    return {'id': str(row.pk), 'name': f'{row.first_name} {row.last_name}'.strip() or row.employee_code,
            'department': row.department or 'Not specified'}


def _active_records(rows, state, window, now):
    since = now - timedelta(days=ACTIVE_DAYS)
    if state == 'yes':
        rows = rows.filter(user_id__in=_active_user_ids(since, now))
    elif state == 'no':
        rows = rows.exclude(user_id__in=_active_user_ids(since, now))
    people = list(rows.order_by('first_name', 'last_name', 'pk')[window])
    last_seen = _last_seen([row.user_id for row in people], now)
    results = []
    for row in people:
        # Last day only: pages, modules and times of day never leave this endpoint.
        seen = last_seen.get(row.user_id)
        results.append({**_person(row), 'active': bool(seen and seen >= since),
                        'last_active': seen.astimezone(DUBAI).date() if seen else None})
    return rows.count(), results


def _trained_records(rows, state, window):
    done = RadaiTrainingCompletion.objects.filter(voided_at__isnull=True)
    if state == 'yes':
        rows = rows.filter(pk__in=done.values('employee_id'))
    elif state == 'no':
        rows = rows.exclude(pk__in=done.values('employee_id'))
    people = list(rows.order_by('first_name', 'last_name', 'pk')[window])
    records = {r.employee_id: r for r in done.filter(employee__in=[p.pk for p in people]).select_related('recorded_by')}
    results = []
    for row in people:
        record = records.get(row.pk)
        results.append({**_person(row), 'training': {
            'id': str(record.pk), 'completed_on': record.completed_on, 'evidence': record.evidence,
            'recorded_by': _name(record.recorded_by)} if record else None})
    return rows.count(), results


def _released_records(organization_id, state, month, search, window):
    rows = _evidence(organization_id, month).select_related('module', 'reviewed_by')
    if state == 'pending':
        rows = rows.filter(status='pending')
    else:
        rows = rows.filter(status='approved', measurement='self_reported' if state == 'estimated' else 'measured')
    if search:
        rows = rows.filter(Q(title__icontains=search) | Q(task_reference__icontains=search))
    return rows.count(), [
        {'id': str(r.pk), 'title': r.title, 'module': r.module.name, 'submitted_on': r.created_at.astimezone(DUBAI).date(),
         'before_minutes': r.baseline_minutes, 'after_minutes': r.ai_minutes + r.review_minutes + r.rework_minutes,
         'saved_minutes': r.saved_minutes, 'evidence_url': r.evidence_url, 'approved_by': _name(r.reviewed_by)}
        for r in rows.order_by('-created_at', 'pk')[window]], _hours(rows)


def kpi_records(user, organization_id, kind, department='all', state='', month='', search='', page=1, page_size=10, now=None):
    now = now or timezone.now()
    window = slice((page - 1) * page_size, page * page_size)
    extra = {}
    if kind in ('active', 'trained'):
        rows = staff_scope(organization_id, department)
        for word in search.split():
            rows = rows.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word) | Q(department__icontains=word))
        count, results = _active_records(rows, state, window, now) if kind == 'active' else _trained_records(rows, state, window)
    elif kind == 'released':
        count, results, extra['total_hours'] = _released_records(organization_id, state, month, search, window)
    elif kind == 'worked':
        if not can_view_worked_hours(user):
            raise PermissionDenied('HR or payroll manager access is required to see hours per person.')
        rows = _worked_rows(organization_id).get(month, [])
        rows = [r for r in rows if search.casefold() in r.employee_name.casefold()]
        count, extra['total_hours'] = len(rows), round(sum(r.normal_hours for r in rows), 2)
        results = [{'id': str(r.pk), 'name': r.employee_name or r.employee_code, 'worked': r.normal_hours,
                    'invoiced': r.invoicing_hours} for r in rows[window]]
    else:
        if not can_view_cost(user):
            raise PermissionDenied('Super Administrator access is required to see cost rates.')
        rows = _cost_rows().filter(Q(employee_name__icontains=search) | Q(source_reference__icontains=search))
        if month:
            year, number = _parse(month)
            rows = rows.filter(work_date__year=year, work_date__month=number)
        count = rows.count()
        results = [{'id': str(r.pk), 'name': r.employee_name or r.employee_code, 'work_date': r.work_date, 'hours': float(r.hours),
                    'rate': float(r.hourly_cost_rate), 'currency': r.currency} for r in rows.order_by('-work_date', 'pk')[window]]
    return {'kind': kind, 'count': count, 'page': page, 'page_size': page_size, 'results': results, **extra}


# Training register
class TrainingInput(serializers.Serializer):
    employees = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=50)
    completed_on = serializers.DateField()
    evidence = serializers.CharField(min_length=5, max_length=500)

    def validate_completed_on(self, value):
        if value > timezone.now().astimezone(DUBAI).date():
            raise ValidationError('The completion date cannot be in the future.')
        if value < date(2020, 1, 1):
            raise ValidationError('Check the completion date.')
        return value


class TrainingVoid(serializers.Serializer):
    id = serializers.UUIDField()
    reason = serializers.CharField(min_length=5, max_length=500)


def _audit(row, user, action, changes):
    AuditLog.objects.create(user=user, user_email=user.email, action=action, resource_type='RadaiTrainingCompletion',
                            resource_id=row.pk, resource_repr=f'RADAI training {row.completed_on}', changes=changes,
                            metadata={'employee_id': str(row.employee_id)}, success=True)


def record_training(data, user, organization_id=None):
    form = TrainingInput(data=data)
    form.is_valid(raise_exception=True)
    values = form.validated_data
    wanted = set(values['employees'])
    people = list(staff_scope(organization_id).filter(pk__in=wanted))
    if len(people) != len(wanted):
        raise ValidationError({'detail': 'Some selected people are not current staff in your organization. Refresh the list.'})
    if RadaiTrainingCompletion.objects.filter(employee__in=people, voided_at__isnull=True).exists():
        raise ValidationError({'detail': 'Some selected people already have a completion. Refresh the list.'})
    try:
        with transaction.atomic():
            for person in people:
                row = RadaiTrainingCompletion.objects.create(employee=person, completed_on=values['completed_on'],
                                                             evidence=values['evidence'], recorded_by=user)
                _audit(row, user, 'create', {'completed_on': {'old': None, 'new': row.completed_on.isoformat()}})
    except IntegrityError as exc:
        raise ValidationError({'detail': 'Someone else has just recorded one of these people. Refresh the list.'}) from exc
    return {'recorded': len(people)}


def void_training(data, user, organization_id=None):
    form = TrainingVoid(data=data)
    form.is_valid(raise_exception=True)
    with transaction.atomic():
        row = (RadaiTrainingCompletion.objects.select_for_update()
               .filter(pk=form.validated_data['id'], voided_at__isnull=True,
                       employee__in=staff_scope(organization_id, current=False)).first())
        if row is None:
            raise ValidationError({'detail': 'This completion is no longer current. Refresh the list.'})
        row.voided_at, row.voided_by, row.void_reason = timezone.now(), user, form.validated_data['reason']
        row.save(update_fields=['voided_at', 'voided_by', 'void_reason'])
        _audit(row, user, 'update', {'voided': {'old': False, 'new': True}, 'reason': row.void_reason})
    return {'voided': str(row.pk)}
