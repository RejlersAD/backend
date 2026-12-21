"""HR Help Desk (4.7): who may read HR enquiries, HR topics, routing recipients and hand-over.

HR enquiries are ordinary enquiries with inquiry_type 'hr'; there is no second ticket store.
They are confidential: only HR Help Desk staff, Super Administrators and the person who raised
the enquiry may read them. Holding the Human Resources module is not enough on its own, because
that role is also given to department heads and managers who are not HR.
"""
import re

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.models import Enquiry, EnquiryActivity, EnquiryMessage

HR_TYPE = 'hr'
MANPOWER_TYPE = 'talent_requisition'
# Everything raised under "Human Resource" in the request form is worked in the HR Help Desk,
# never in the general enquiry queue: HR enquiries and Man Power Requests.
HR_DESK_TYPES = (HR_TYPE, MANPOWER_TYPE)
HR_MODULE = 'hr_management'
HR_SLA_HOURS = 24

# Stored in Enquiry.service as 'hr_<topic>', so no new database field is needed.
# HR enquiries raised before the Help Desk have service 'hr' and show as 'Not specified'.
HR_TOPICS = (
    ('leave', 'Leave and absence'),
    ('payroll', 'Payroll and salary'),
    ('documents', 'Documents and letters'),
    ('insurance', 'Insurance and benefits'),
    ('visa', 'Visa and residency'),
    ('onboarding', 'Onboarding and offboarding'),
    ('workplace', 'Workplace concern'),
    ('other', 'Other HR matter'),
)
TOPIC_LABELS = dict(HR_TOPICS)
TOPIC_PREFIX = 'hr_'

COMPLETED_STATUSES = ('resolved', 'closed', 'spam')
WAITING_STATUSES = ('waiting_user', 'responded', 'pending_confirmation')
HANDED_OVER = 'passed_from_hr'

_HR_WORDS = re.compile(r'\bhr\b|\bhuman\s+resources?\b', re.IGNORECASE)


def is_hr_enquiry(enquiry):
    return enquiry.inquiry_type == HR_TYPE


def is_hr_desk_enquiry(enquiry):
    return enquiry.inquiry_type in HR_DESK_TYPES


def is_manpower_request(enquiry):
    return enquiry.inquiry_type == MANPOWER_TYPE


def awaiting_approval(enquiry):
    """A Man Power Request whose approval chain has not finished; its approver owns it until then."""
    return is_manpower_request(enquiry) and enquiry.approval_status == 'pending'


# ── Topics ──────────────────────────────────────────────────────────────────

def service_for_topic(topic):
    topic = str(topic or '').strip().lower()
    return f'{TOPIC_PREFIX}{topic}' if topic in TOPIC_LABELS else HR_TYPE


def topic_of(enquiry):
    if not is_hr_enquiry(enquiry):
        return ''
    topic = str(enquiry.service or '').removeprefix(TOPIC_PREFIX)
    return topic if topic in TOPIC_LABELS else ''


def topic_label(enquiry):
    if is_manpower_request(enquiry):
        return 'Man Power Request'
    return TOPIC_LABELS.get(topic_of(enquiry), 'Not specified') if is_hr_enquiry(enquiry) else ''


# ── Access ──────────────────────────────────────────────────────────────────

def is_hr_staff(user):
    """The employee record kept by HR names an HR position or the Human Resources department."""
    from apps.rbac.approval_eligibility import canonical_employee
    employee = canonical_employee(user)
    if employee is None:
        return False
    title = employee.designation or employee.job_title_uae or employee.job_title_finland
    return bool(_HR_WORDS.search(title or '') or _HR_WORDS.search(employee.department or ''))


def can_use_help_desk(user, action='read'):
    """Server-side gate for every read and write of an HR enquiry."""
    from apps.rbac.action_policy import module_action_allowed
    if not module_action_allowed(user, HR_MODULE, action):
        return False
    return user.rbac_profile.is_super_admin() or is_hr_staff(user)


def hr_team():
    """HR staff who can work the queue; they are notified and can be assigned."""
    from django.contrib.auth import get_user_model
    candidates = get_user_model().objects.filter(
        is_active=True, employee_master__isnull=False,
    ).filter(
        Q(employee_master__department__icontains='human')
        | Q(employee_master__department__icontains='hr')
        | Q(employee_master__designation__icontains='human')
        | Q(employee_master__designation__icontains='hr')
        | Q(employee_master__job_title_uae__icontains='human')
        | Q(employee_master__job_title_uae__icontains='hr')
        | Q(employee_master__job_title_finland__icontains='human')
        | Q(employee_master__job_title_finland__icontains='hr')
    ).select_related('rbac_profile').order_by('first_name', 'last_name', 'username')
    return [user for user in candidates if is_hr_staff(user) and can_use_help_desk(user, 'update')]


def visible_enquiries(queryset, user):
    """Remove HR enquiries from any general enquiry query unless this user may read them."""
    return queryset if can_use_help_desk(user) else queryset.exclude(inquiry_type=HR_TYPE)


def general_queue(queryset):
    """The general enquiry queue (/admin/enquiries) never holds HR Help Desk requests."""
    return queryset.exclude(inquiry_type__in=HR_DESK_TYPES)


def waiting_or_done():
    return (*COMPLETED_STATUSES, *WAITING_STATUSES)


def is_hr_overdue(enquiry, now=None):
    """HR is late only while the next step is HR's, not while waiting for the employee."""
    return bool(enquiry.due_at and enquiry.due_at < (now or timezone.now())
                and enquiry.status not in waiting_or_done())


# ── Links and notifications ─────────────────────────────────────────────────

def workspace_url(enquiry):
    if awaiting_approval(enquiry):
        return f'/requisition-approvals/{enquiry.pk}'
    return f'/hr/help-desk/{enquiry.pk}' if is_hr_desk_enquiry(enquiry) else f'/admin/enquiries/{enquiry.pk}'


def notify_hr(enquiry, *, title, message, sender=None, priority='NORMAL', event='hr_enquiry', team=False):
    """Tell the assigned HR colleague, or the whole HR team when nobody is assigned.

    The text carries the topic, never the subject or message: it can appear on a lock screen.
    """
    from apps.core.enquiry_workflow import _notify
    assigned = enquiry.assigned_to
    if assigned and not team and can_use_help_desk(assigned, 'update'):
        recipients = [assigned]
    else:
        recipients = hr_team() or _super_administrators()
    for recipient in recipients:
        if sender is not None and recipient.pk == getattr(sender, 'pk', None):
            continue
        _notify(recipient, sender=sender, title=title, message=message, action_url=workspace_url(enquiry),
                priority=priority, metadata={'enquiry_id': enquiry.pk, 'event_type': event, 'requires_action': False})


def _super_administrators():
    """Last resort so an HR enquiry is never silent when no HR employee has access yet."""
    from django.contrib.auth import get_user_model
    users = get_user_model().objects.filter(is_active=True).filter(
        Q(is_superuser=True) | Q(rbac_profile__roles__code='super_admin')).distinct()
    return [user for user in users if can_use_help_desk(user, 'update')]


def notify_new_enquiry(enquiry):
    notify_hr(
        enquiry, title=f'New HR enquiry: {enquiry.reference}',
        message=f'{topic_label(enquiry)} · from {enquiry.name}' + (
            f' · assigned to {enquiry.assigned_to.get_full_name() or enquiry.assigned_to.username}'
            if enquiry.assigned_to else ' · not assigned yet'),
        priority='HIGH' if enquiry.urgency in ('high', 'urgent') else 'NORMAL',
        event='hr_enquiry_new', team=True,
    )


# ── Passing an enquiry between HR and other teams ───────────────────────────

def _reset_deadline(enquiry):
    """The receiving team gets its full response time from now, not from submission."""
    enquiry.due_at = timezone.now() + (enquiry.due_at - enquiry.created_at)
    enquiry.save(update_fields=['due_at', 'updated_at'])


def _check_movable(enquiry, reason):
    if enquiry.status in (*COMPLETED_STATUSES, 'pending_confirmation'):
        raise ValueError('This enquiry is already completed or waiting for the employee to confirm.')
    if not reason:
        raise ValueError('Say briefly why this enquiry belongs to the other team.')


@transaction.atomic
def pass_to_team(enquiry, *, actor, inquiry_type, reason):
    """Re-route a misfiled HR enquiry. HR's internal notes stay with HR (see internal_note_cutoff)."""
    from apps.core.enquiry_workflow import _notify, route_enquiry
    reason = str(reason or '').strip()
    if is_manpower_request(enquiry):
        raise ValueError('A Man Power Request stays with Human Resources.')
    _check_movable(enquiry, reason)
    if not is_hr_enquiry(enquiry) or inquiry_type not in TRANSFER_TYPES:
        raise ValueError('Choose the team that should receive this enquiry.')
    if enquiry.admin_notes:
        EnquiryMessage.objects.create(enquiry=enquiry, author=actor, sender_type='representative',
                                      is_internal=True, body=f'HR administrative notes:\n{enquiry.admin_notes}')
        enquiry.admin_notes = ''
    previous_topic = enquiry.service
    enquiry.inquiry_type = enquiry.service = inquiry_type
    enquiry.save(update_fields=['inquiry_type', 'service', 'admin_notes', 'updated_at'])
    EnquiryActivity.objects.create(enquiry=enquiry, actor=actor, action=HANDED_OVER,
                                   details={'from': previous_topic, 'to': inquiry_type})
    EnquiryMessage.objects.create(enquiry=enquiry, author=actor, sender_type='representative',
                                  is_internal=True, body=f'Passed on by Human Resources: {reason}')
    route_enquiry(enquiry, actor=actor)
    _reset_deadline(enquiry)
    if enquiry.requester:
        _notify(enquiry.requester, sender=actor, title=f'Request passed on: {enquiry.reference}',
                message=f'Human Resources passed your request to {enquiry.department}.',
                action_url=f'/my-enquiries/{enquiry.pk}', metadata={'enquiry_id': enquiry.pk})
    return enquiry


@transaction.atomic
def send_to_hr(enquiry, *, actor, reason):
    """A general enquiry manager found an HR matter in the general queue."""
    from apps.core.enquiry_workflow import _notify, route_enquiry
    reason = str(reason or '').strip()
    _check_movable(enquiry, reason)
    if enquiry.inquiry_type in (HR_TYPE, 'talent_requisition'):
        raise ValueError('This request is already handled by Human Resources.')
    previous = enquiry.inquiry_type
    enquiry.inquiry_type = enquiry.service = HR_TYPE
    enquiry.save(update_fields=['inquiry_type', 'service', 'updated_at'])
    EnquiryActivity.objects.create(enquiry=enquiry, actor=actor, action='sent_to_hr', details={'from': previous})
    EnquiryMessage.objects.create(enquiry=enquiry, author=actor, sender_type='representative',
                                  is_internal=True, body=f'Sent to Human Resources: {reason}')
    route_enquiry(enquiry, actor=actor)
    _reset_deadline(enquiry)
    if enquiry.requester:
        _notify(enquiry.requester, sender=actor, title=f'Request passed on: {enquiry.reference}',
                message='Your request was passed to Human Resources.',
                action_url=f'/my-enquiries/{enquiry.pk}', metadata={'enquiry_id': enquiry.pk})
    return enquiry


TRANSFER_TYPES = tuple(value for value, _ in Enquiry.TYPE_CHOICES if value not in (HR_TYPE, 'talent_requisition'))


def internal_note_cutoff(enquiry):
    """Internal notes written before HR passed the enquiry on are not shown to the other team."""
    if is_hr_enquiry(enquiry):
        return None
    activity = enquiry.activities.filter(action=HANDED_OVER).order_by('-created_at', '-pk').first()
    return activity.created_at if activity else None
