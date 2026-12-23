"""Routing, notifications, and lifecycle operations for enquiries."""
from datetime import timedelta
import re

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from apps.core import hr_help_desk
from apps.core.models import Enquiry, EnquiryActivity, EnquiryFeedback, EnquiryMessage, EnquiryRoutingRule


DEFAULT_ROUTING = {
    'general': ('Customer Service', 24),
    'technical_support': ('IT / Digital', 8),
    'complaint': ('Quality Management', 12),
    'suggestion': ('Corporate Services', 48),
    'partnership': ('Business Development', 24),
    'legal': ('Legal', 24),
    'hr': ('Human Resources', 24),
    'talent_requisition': ('Human Resources', 24),
    'it_request': ('IT / Digital', 8),
    'finance_request': ('Finance', 24),
    'procurement': ('Procurement', 24),
    'facility_request': ('Facilities', 12),
    'other': ('Administration', 24),
}

LEGACY_TYPE_MAP = {
    'password-reset': 'it_request', 'pid-analysis': 'technical_support',
    'pfd-conversion': 'technical_support', 'asset-integrity': 'technical_support',
    'engineering-consulting': 'technical_support', 'digital-twin': 'technical_support',
    'ai-ml-services': 'technical_support', 'general': 'general', 'other': 'other',
}

# Talent requisitions are decided in stages: the requester's reporting manager
# first, then Human Resources. Stage state lives in Enquiry.requisition_details
# so the core enquiry lifecycle is untouched.
REQUISITION_STAGES = (
    ('reporting_manager', 'Reporting Manager'),
    ('hr', 'HR Approval'),
)


def _requester_manager(enquiry):
    """The requester's reporting manager (UserProfile.manager), if active."""
    requester = enquiry.requester
    profile = getattr(requester, 'rbac_profile', None) if requester else None
    manager_profile = getattr(profile, 'manager', None) if profile else None
    manager_user = getattr(manager_profile, 'user', None)
    return manager_user if manager_user and manager_user.is_active else None


def requisition_stage_state(enquiry):
    details = enquiry.requisition_details if isinstance(enquiry.requisition_details, dict) else {}
    stages = details.get('approval_stages') or []
    try:
        index = int(details.get('current_stage', 0))
    except (TypeError, ValueError):
        index = 0
    return stages, index


def requisition_current_approver_id(enquiry):
    stages, index = requisition_stage_state(enquiry)
    if 0 <= index < len(stages):
        return stages[index].get('approver_id')
    return None


def _user_label(user):
    return (user.get_full_name() or user.username) if user else ''


# When nobody holds Head of HR & Administration, the HR stage goes to these HR positions.
# Holders still need the RBAC 'approve' action on Enquiry Management.
HR_STAGE_FALLBACK_POSITIONS = ('hr_manager', 'hr_admin')


def _hr_stage_candidates():
    users = _manager_candidates('Human Resources', approval_required=True)
    if users:
        return users
    from apps.rbac.approval_eligibility import position_users
    users = list(position_users(HR_STAGE_FALLBACK_POSITIONS, 'enquiry_management'))
    if users:
        return _by_workload(users)
    # HR staff working the HR Help Desk usually have no general enquiry grant; they are still
    # HR, so a Man Power Request's HR stage must never be left with nobody to approve it.
    from apps.core import hr_help_desk
    return _by_workload(hr_help_desk.hr_team())


def is_hr_stage_decider(user, enquiry):
    """Any HR Help Desk member may decide a Man Power Request's HR Approval stage."""
    from apps.core import hr_help_desk
    stages, index = requisition_stage_state(enquiry)
    return bool(enquiry.inquiry_type == 'talent_requisition' and enquiry.approval_status == 'pending'
                and enquiry.status not in ('resolved', 'closed', 'spam')
                and 0 <= index < len(stages) and stages[index].get('key') == 'hr'
                and user and user.is_authenticated and hr_help_desk.is_hr_staff(user)
                and hr_help_desk.can_use_help_desk(user, 'update'))


def heal_unassigned_requisitions(*, actor=None):
    """Give stuck Man Power Requests (current stage without approver) an approver now."""
    stuck = []
    for row in Enquiry.objects.filter(inquiry_type='talent_requisition', approval_status='pending').exclude(
            status__in=['resolved', 'closed', 'spam']).only('pk', 'requisition_details'):
        stages, index = requisition_stage_state(row)
        if 0 <= index < len(stages) and not stages[index].get('approver_id'):
            stuck.append(row.pk)
    for pk in stuck:
        with transaction.atomic():
            assign_unassigned_requisition_stage(Enquiry.objects.select_for_update().get(pk=pk), actor=actor)


def assign_unassigned_requisition_stage(enquiry, *, actor=None):
    """Give a pending requisition stage that has no approver one now (e.g. after HR access is granted).

    Returns the approver assigned, or None when there is still nobody eligible.
    """
    if enquiry.inquiry_type != 'talent_requisition' or enquiry.approval_status != 'pending':
        return None
    stages, index = requisition_stage_state(enquiry)
    if not (0 <= index < len(stages)) or stages[index].get('approver_id'):
        return None
    candidates = _hr_stage_candidates() if stages[index].get('key') == 'hr' else []
    approver = candidates[0] if candidates else None
    if approver is None:
        return None
    details = dict(enquiry.requisition_details or {})
    stages = [dict(stage) for stage in stages]
    stages[index].update(approver_id=approver.pk, approver_name=_user_label(approver))
    details['approval_stages'] = stages
    enquiry.requisition_details = details
    enquiry.assigned_to, enquiry.assigned_by, enquiry.assigned_at = approver, actor, timezone.now()
    enquiry.save(update_fields=['requisition_details', 'assigned_to', 'assigned_by', 'assigned_at', 'updated_at'])
    EnquiryActivity.objects.create(enquiry=enquiry, actor=actor, action='requisition_stage_assigned',
                                   details={'stage': stages[index].get('key'), 'approver_id': approver.pk})
    _notify_requisition_stage_assignment(enquiry, sender=actor)
    return approver


def requisition_stage_is_stuck(enquiry):
    """The current step waits for one named person whose account is no longer active.

    Any HR team member can decide the HR step, so that step never gets stuck this way.
    """
    from django.contrib.auth import get_user_model
    stages, index = requisition_stage_state(enquiry)
    if (enquiry.inquiry_type != 'talent_requisition' or enquiry.approval_status != 'pending'
            or enquiry.status in ('resolved', 'closed', 'spam') or not 0 <= index < len(stages)
            or stages[index].get('key') == 'hr' or not stages[index].get('approver_id')):
        return False
    return not get_user_model().objects.filter(pk=stages[index]['approver_id'], is_active=True).exists()


def requisition_approver_choices(enquiry, *, actor):
    """Active employees who may take over a stuck step: never the requester or the person choosing."""
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(
        is_active=True, rbac_profile__is_deleted=False, rbac_profile__status='active',
    ).exclude(pk__in=[pk for pk in (enquiry.requester_id, actor.pk) if pk]).select_related('rbac_profile')


@transaction.atomic
def replace_requisition_approver(enquiry, *, actor, approver_id, reason):
    """Give a stuck step to another person. The approval itself is still that person's decision."""
    enquiry = Enquiry.objects.select_for_update().get(pk=enquiry.pk)
    if not requisition_stage_is_stuck(enquiry):
        raise ValueError('This step can no longer be given to someone else. Refresh to see where the request is now.')
    reason = str(reason or '').strip()[:500]
    if not reason:
        raise ValueError('Write a short reason for the change.')
    approver = (requisition_approver_choices(enquiry, actor=actor).filter(pk=approver_id).first()
                if str(approver_id or '').isdigit() else None)
    if approver is None:
        raise ValueError('Choose an active employee other than yourself or the person who made the request.')
    details = dict(enquiry.requisition_details or {})
    stages, index = requisition_stage_state(enquiry)
    stages = [dict(stage) for stage in stages]
    now, stage = timezone.now(), stages[index]
    change = {'from_id': stage['approver_id'], 'from_name': stage.get('approver_name') or '',
              'to_id': approver.pk, 'to_name': _user_label(approver),
              'by_name': _user_label(actor), 'at': now.isoformat(), 'reason': reason}
    stage.update(approver_id=approver.pk, approver_name=change['to_name'],
                 changes=[*(stage.get('changes') or []), change])
    details['approval_stages'] = stages
    enquiry.requisition_details = details
    enquiry.assigned_to, enquiry.assigned_by, enquiry.assigned_at = approver, actor, now
    enquiry.save(update_fields=['requisition_details', 'assigned_to', 'assigned_by', 'assigned_at', 'updated_at'])
    EnquiryActivity.objects.create(enquiry=enquiry, actor=actor, action='requisition_approver_changed',
                                   details={'stage': stage.get('key'), **change})
    _notify_requisition_stage_assignment(enquiry, sender=actor)
    if enquiry.requester:
        _notify(enquiry.requester, sender=actor, title=f'New approver: {enquiry.reference}',
                message=f'Your man power request "{enquiry.subject}" is now with {change["to_name"]} for approval.',
                action_url=f'/my-enquiries/{enquiry.pk}',
                metadata={'enquiry_id': enquiry.pk, 'event_type': 'requisition_approver_changed'})
    return enquiry


def _setup_requisition_stages(enquiry, hr_representative):
    """Initialise the approval stage chain; returns the first-stage assignee."""
    manager = _requester_manager(enquiry)
    stages = []
    if manager and manager.pk != getattr(enquiry.requester, 'pk', None):
        stages.append({
            'key': 'reporting_manager', 'label': 'Reporting Manager',
            'approver_id': manager.pk, 'approver_name': _user_label(manager), 'status': 'pending',
        })
    stages.append({
        'key': 'hr', 'label': 'HR Approval',
        'approver_id': hr_representative.pk if hr_representative else None,
        'approver_name': _user_label(hr_representative), 'status': 'pending',
    })
    details = dict(enquiry.requisition_details or {})
    details['approval_stages'] = stages
    details['current_stage'] = 0
    enquiry.requisition_details = details
    return manager if stages[0]['key'] == 'reporting_manager' else hr_representative


def _notify_requisition_stage_assignment(enquiry, *, sender=None):
    recipient = enquiry.assigned_to
    if not recipient or not enquiry.assigned_at:
        return
    stages, index = requisition_stage_state(enquiry)
    label = stages[index].get('label', 'Approval') if 0 <= index < len(stages) else 'Approval'
    _notify(
        recipient, sender=sender,
        title=f'Approval required: {enquiry.reference}',
        message=f'Man power request "{enquiry.subject}" awaits your approval ({label}).',
        action_url=f'/requisition-approvals/{enquiry.pk}', priority='HIGH',
        metadata={
            'enquiry_id': enquiry.pk, 'department': enquiry.department,
            'requires_action': True, 'event_type': 'requisition_stage_assignment',
            'requisition_stage': stages[index].get('key') if 0 <= index < len(stages) else None,
            'assigned_at': enquiry.assigned_at.isoformat(),
        },
    )


@transaction.atomic
def decide_requisition_stage(enquiry, *, actor, decision, comment='', allow_override=False):
    """Record the current stage approver's decision and advance the chain.

    Rejection finalises the requisition (approval_status='rejected'). Approving
    the final stage sets approval_status='approved'; otherwise the request is
    reassigned to the next stage approver.
    """
    if enquiry.inquiry_type != 'talent_requisition':
        raise ValueError('This request is not a talent requisition.')
    if enquiry.status in ('resolved', 'closed', 'spam'):
        raise ValueError('This requisition is already completed.')
    if decision not in ('approved', 'rejected'):
        raise ValueError('Invalid decision.')
    details = dict(enquiry.requisition_details or {})
    stages = [dict(stage) for stage in (details.get('approval_stages') or [])]
    try:
        index = int(details.get('current_stage', 0))
    except (TypeError, ValueError):
        index = 0
    if enquiry.approval_status != 'pending' or not (0 <= index < len(stages)):
        raise ValueError('There is no pending approval stage.')
    stage = stages[index]
    if (not allow_override and stage.get('approver_id') != actor.pk and enquiry.assigned_to_id != actor.pk
            and not is_hr_stage_decider(actor, enquiry)):
        raise PermissionError('Only the current stage approver may decide this requisition.')

    now = timezone.now()
    stage.update({
        'status': decision, 'decided_by_id': actor.pk, 'decided_by_name': _user_label(actor),
        'decided_at': now.isoformat(), 'comment': str(comment or '').strip(),
    })
    stages[index] = stage
    details['approval_stages'] = stages
    update_fields = ['requisition_details', 'updated_at']

    if decision == 'rejected':
        enquiry.approval_status = 'rejected'
        enquiry.approved_by = actor
        enquiry.approved_at = now
        update_fields += ['approval_status', 'approved_by', 'approved_at']
    elif index + 1 < len(stages):
        from django.contrib.auth import get_user_model
        next_index = index + 1
        next_stage = stages[next_index]
        approver = None
        if next_stage.get('approver_id'):
            approver = get_user_model().objects.filter(pk=next_stage['approver_id'], is_active=True).first()
        if approver is None:
            candidates = (_hr_stage_candidates() if next_stage.get('key') == 'hr'
                          else _manager_candidates(enquiry.department, approval_required=True))
            approver = candidates[0] if candidates else None
        next_stage['approver_id'] = approver.pk if approver else None
        next_stage['approver_name'] = _user_label(approver)
        details['current_stage'] = next_index
        enquiry.assigned_to = approver
        enquiry.assigned_by = actor
        enquiry.assigned_at = now if approver else None
        update_fields += ['assigned_to', 'assigned_by', 'assigned_at']
    else:
        enquiry.approval_status = 'approved'
        enquiry.approved_by = actor
        enquiry.approved_at = now
        update_fields += ['approval_status', 'approved_by', 'approved_at']

    enquiry.requisition_details = details
    enquiry.save(update_fields=update_fields)
    opening = None
    if enquiry.approval_status == 'approved':
        # Every stage approved: the vacancy (and any named candidate) lands in Talent Acquisition.
        from apps.hr_core.requisition_handoff import open_requisition_position
        opening = open_requisition_position(enquiry, actor=actor)
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=actor, action='requisition_stage_decision',
        details={'stage': stage['key'], 'decision': decision, 'comment': stage['comment']},
    )
    if decision == 'approved' and details.get('current_stage') != index:
        _notify_requisition_stage_assignment(enquiry, sender=actor)
    if enquiry.requester:
        stage_word = 'approved' if decision == 'approved' else 'did not approve'
        _notify(
            enquiry.requester, sender=actor,
            title=f'Requisition {decision}: {enquiry.reference}',
            message=(f'{stage["label"]} {stage_word} your man power request "{enquiry.subject}".'
                     + (f' Comments: {stage["comment"]}' if stage['comment'] else '')
                     + (' It is now an open position in Talent Acquisition.' if opening else '')),
            action_url=f'/my-enquiries/{enquiry.pk}',
            priority='HIGH' if decision == 'rejected' else 'NORMAL',
            metadata={'enquiry_id': enquiry.pk, 'requires_action': False,
                      'event_type': 'requisition_stage_result', 'requisition_stage': stage['key']},
        )
    return enquiry



def normalize_inquiry_type(value):
    raw = str(value or '').strip().lower()
    value = LEGACY_TYPE_MAP.get(raw, raw.replace('-', '_').replace(' ', '_'))
    return value if value in dict(Enquiry.TYPE_CHOICES) else 'other'


def _normalise_words(value):
    return set(re.findall(r'[a-z0-9]+', str(value or '').lower()))


def _is_department_head(profile):
    """Return True only for an explicitly identifiable department/discipline head."""
    metadata = profile.metadata or {}
    explicit_flags = (
        metadata.get('is_department_head'), metadata.get('is_discipline_head'),
        metadata.get('department_head'), metadata.get('discipline_head'),
    )
    if any(value is True or str(value).strip().lower() in {'1', 'true', 'yes'} for value in explicit_flags):
        return True
    return bool(re.search(r'\bhead\b', profile.job_title or '', flags=re.IGNORECASE))


def _profile_matches_department(profile, department):
    target = _normalise_words(department)
    # These generic words cannot identify an organisational owner on their own.
    target -= {'and', 'the', 'of', 'service', 'services', 'management', 'department'}
    if not target:
        target = _normalise_words(department)
    searchable = _normalise_words(f'{profile.department} {profile.job_title}')
    return bool(target & searchable)


def _department_head_positions(department):
    from apps.rbac.organization_catalog import DEPARTMENTS, resolve_department_code
    code = resolve_department_code(department)
    return [row['head_role_code'] for row in DEPARTMENTS
            if row['code'] == code and row['head_role_code']]


def _manager_candidates(department, *, approval_required=False):
    from apps.rbac.models import UserProfile
    if approval_required:
        from apps.rbac.approval_eligibility import position_users
        positions = _department_head_positions(department)
        users = list(position_users(positions, 'enquiry_management')) if positions else []
    else:
        profiles = list(UserProfile.objects.select_related('user').filter(
            is_deleted=False, status='active', user__is_active=True,
        ))
        users = [profile.user for profile in profiles
                 if _is_department_head(profile) and _profile_matches_department(profile, department)]
    return _by_workload(users)


def _by_workload(users):
    """Least-loaded first, so approvals spread across eligible people."""
    workload = dict(
        Enquiry.objects.filter(assigned_to_id__in=[user.pk for user in users]).exclude(
            status__in=['resolved', 'closed', 'spam'],
        ).values('assigned_to_id').annotate(total=Count('id')).values_list('assigned_to_id', 'total')
    )
    return sorted(users, key=lambda user: (workload.get(user.pk, 0), user.get_full_name() or user.username))


def _email_external_response(enquiry, body):
    try:
        from django.conf import settings
        from django.core.mail import EmailMultiAlternatives
        email = EmailMultiAlternatives(
            subject=f'[RADAI {enquiry.reference}] {enquiry.subject}',
            body=(f'Dear {enquiry.name},\n\n{body}\n\n'
                  f'Reference: {enquiry.reference}\n\nRegards,\nRADAI Team'),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[enquiry.email],
        )
        email.send(fail_silently=True)
    except Exception:
        return


def can_approve_enquiry(user, enquiry):
    from apps.rbac.approval_eligibility import eligible_approver, has_business_position
    if (enquiry.inquiry_type == 'talent_requisition' and user and user.is_authenticated
            and enquiry.approval_required and enquiry.approval_status == 'pending'
            and enquiry.status not in ('resolved', 'closed', 'spam')
            and requisition_current_approver_id(enquiry) == user.pk):
        return True
    if is_hr_stage_decider(user, enquiry):
        return True
    positions = _department_head_positions(enquiry.department)
    return eligible_approver(
        user, 'enquiry_management',
        assigned=bool(user and enquiry.assigned_to_id == user.pk
                      and positions and has_business_position(user, positions)),
        current=bool(enquiry.approval_required and enquiry.approval_status == 'pending'
                     and enquiry.status not in ('resolved', 'closed', 'spam')),
    )


def _notify(user, *, title, message, action_url, priority='NORMAL', metadata=None, sender=None):
    if not user:
        return
    from apps.notifications.services import NotificationService
    metadata = {'requires_action': False, **(metadata or {})}
    actionable = metadata.get('requires_action') is True
    NotificationService.create_notification(
        user, title=title, message=message, category='APPROVAL' if actionable else 'INFO', priority=priority,
        action_url=action_url, action_label='Review Request' if actionable else 'Open Request', metadata=metadata, sender=sender,
    )


def notify_enquiry_assignment(enquiry, *, sender=None, title=None):
    recipient = enquiry.assigned_to
    if not recipient:
        return
    if hr_help_desk.is_hr_enquiry(enquiry):
        hr_help_desk.notify_hr(
            enquiry, sender=sender, title=title or f'HR enquiry assigned to you: {enquiry.reference}',
            message=f'{hr_help_desk.topic_label(enquiry)} · from {enquiry.name}', event='hr_enquiry_assignment',
            priority='HIGH' if enquiry.urgency in ('high', 'urgent') else 'NORMAL',
        )
        return
    actionable = bool(enquiry.approval_required)
    if actionable and (not enquiry.assigned_at or not can_approve_enquiry(recipient, enquiry)):
        return
    _notify(
        recipient, sender=sender,
        title=title or f'{"Approval required" if actionable else "Request assigned"}: {enquiry.reference}',
        message=f'{enquiry.get_inquiry_type_display()} assigned to you: {enquiry.subject}',
        action_url=hr_help_desk.workspace_url(enquiry),
        priority='HIGH' if actionable or enquiry.urgency in ('high', 'urgent') else 'NORMAL',
        metadata={
            'enquiry_id': enquiry.pk, 'department': enquiry.department,
            'requires_action': actionable,
            'event_type': 'enquiry_approval_assignment' if actionable else 'enquiry_assignment',
            'assigned_at': enquiry.assigned_at.isoformat() if enquiry.assigned_at else None,
        },
    )


@transaction.atomic
def route_enquiry(enquiry, *, actor=None):
    rule = EnquiryRoutingRule.objects.select_related('representative', 'representative__rbac_profile').filter(
        inquiry_type=enquiry.inquiry_type, is_active=True,
    ).first()
    department, sla_hours = DEFAULT_ROUTING.get(enquiry.inquiry_type, DEFAULT_ROUTING['other'])
    is_hr = hr_help_desk.is_hr_enquiry(enquiry)
    # HR answers its own enquiries: an urgent one is worked at once, without a separate approval step.
    approval_required = not is_hr and enquiry.urgency in ('high', 'urgent') or enquiry.inquiry_type == 'talent_requisition'
    representative = None
    if rule:
        department, sla_hours = rule.department, rule.sla_hours
        if rule.representative and rule.representative.is_active:
            profile = getattr(rule.representative, 'rbac_profile', None)
            if (approval_required and any(user.pk == rule.representative_id for user in _manager_candidates(department, approval_required=True))
                    or not approval_required and profile and _is_department_head(profile) and _profile_matches_department(profile, department)):
                representative = rule.representative
    if representative is None:
        candidates = _manager_candidates(department, approval_required=approval_required)
        representative = candidates[0] if candidates else None
    if enquiry.inquiry_type == 'talent_requisition':
        if representative is None:
            fallback = _hr_stage_candidates()
            representative = fallback[0] if fallback else None
        representative = _setup_requisition_stages(enquiry, representative)
    if is_hr and representative and not hr_help_desk.can_use_help_desk(representative, 'update'):
        representative = None  # Never hand a confidential HR enquiry to someone outside the HR team.

    enquiry.department = department
    enquiry.due_at = enquiry.created_at + timedelta(hours=sla_hours)
    enquiry.assigned_to = representative
    enquiry.assigned_by = actor if getattr(actor, 'is_authenticated', False) else None
    enquiry.assigned_at = timezone.now() if representative else None
    enquiry.status = 'assigned' if representative else 'new'
    enquiry.approval_required = approval_required
    enquiry.approval_status = 'pending' if enquiry.approval_required else 'not_required'
    enquiry.save(update_fields=[
        'department', 'due_at', 'assigned_to', 'assigned_by', 'assigned_at', 'status',
        'approval_required', 'approval_status', 'requisition_details', 'updated_at',
    ])
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=enquiry.assigned_by, action='auto_routed',
        details={'department': department, 'representative_id': representative.pk if representative else None,
                 'sla_hours': sla_hours,
                 'assignment_strategy': 'department_head' if representative else 'unassigned_no_department_head'},
    )
    if enquiry.inquiry_type == 'talent_requisition':
        _notify_requisition_stage_assignment(enquiry, sender=actor)
    elif is_hr:
        hr_help_desk.notify_new_enquiry(enquiry)
    else:
        notify_enquiry_assignment(enquiry, sender=actor)
    return enquiry


def add_initial_message(enquiry):
    return EnquiryMessage.objects.create(
        enquiry=enquiry, author=enquiry.requester, sender_type='requester', body=enquiry.message,
    )


@transaction.atomic
def add_response(enquiry, *, actor, body, is_internal=False, requester_reply=False):
    body = str(body or '').strip()
    if not body:
        raise ValueError('Response message is required.')
    message = EnquiryMessage.objects.create(
        enquiry=enquiry, author=actor,
        sender_type='requester' if requester_reply else 'representative',
        body=body, is_internal=bool(is_internal and not requester_reply),
    )
    now = timezone.now()
    if requester_reply:
        enquiry.status = 'in_progress'
        if hr_help_desk.is_hr_enquiry(enquiry):
            # The next step is HR's again, so HR's response time starts again.
            enquiry.due_at = max(enquiry.due_at or now, now + timedelta(hours=hr_help_desk.HR_SLA_HOURS))
    elif not is_internal:
        enquiry.status = 'responded'
        enquiry.first_response_at = enquiry.first_response_at or now
    enquiry.save(update_fields=['status', 'first_response_at', 'due_at', 'updated_at'])
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=actor,
        action='requester_replied' if requester_reply else (
            'internal_note_added' if is_internal else 'representative_responded'
        ), details={'message_id': message.pk},
    )
    if not requester_reply and not is_internal and enquiry.requester:
        _notify(
            enquiry.requester, sender=actor, title=f'Response to ENQ-{enquiry.pk:06d}',
            message=f'{enquiry.department or "RADAI"} responded to your request.',
            action_url=f'/my-enquiries/{enquiry.pk}', metadata={'enquiry_id': enquiry.pk},
        )
    elif not requester_reply and not is_internal:
        _email_external_response(enquiry, body)
    elif requester_reply and hr_help_desk.is_hr_enquiry(enquiry):
        hr_help_desk.notify_hr(enquiry, sender=actor, title=f'New reply: {enquiry.reference}',
                               message=f'{enquiry.name} replied · {hr_help_desk.topic_label(enquiry)}',
                               event='hr_enquiry_reply')
    return message


@transaction.atomic
def escalate_enquiry(enquiry, *, actor=None, reason='SLA deadline exceeded'):
    if enquiry.status in ('resolved', 'closed', 'spam'):
        return enquiry
    enquiry.escalation_level = min(3, enquiry.escalation_level + 1)
    enquiry.escalated_at = timezone.now()
    enquiry.escalation_reason = str(reason or 'Escalated for review').strip()
    enquiry.status = 'escalated'
    if enquiry.escalation_level >= 2:
        enquiry.urgency = 'urgent'
    elif enquiry.urgency in ('low', 'normal'):
        enquiry.urgency = 'high'
    is_hr = hr_help_desk.is_hr_enquiry(enquiry)
    enquiry.approval_required = enquiry.approval_required if is_hr else True
    if not is_hr and enquiry.approval_status == 'not_required':
        enquiry.approval_status = 'pending'
    enquiry.save(update_fields=[
        'escalation_level', 'escalated_at', 'escalation_reason', 'status', 'urgency',
        'approval_required', 'approval_status', 'updated_at',
    ])
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=actor, action='enquiry_escalated',
        details={'level': enquiry.escalation_level, 'reason': enquiry.escalation_reason},
    )
    if is_hr:
        hr_help_desk.notify_hr(enquiry, sender=actor, title=f'HR enquiry escalated: {enquiry.reference}',
                               message=f'Level {enquiry.escalation_level} · {hr_help_desk.topic_label(enquiry)} · from {enquiry.name}',
                               priority='HIGH', event='hr_enquiry_escalation', team=True)
        return enquiry
    recipients = {user.pk: user for user in _manager_candidates(enquiry.department, approval_required=True)}
    if enquiry.assigned_to:
        recipients[enquiry.assigned_to.pk] = enquiry.assigned_to
    for recipient in recipients.values():
        if enquiry.assigned_to_id == recipient.pk and can_approve_enquiry(recipient, enquiry):
            notify_enquiry_assignment(enquiry, sender=actor, title=f'Escalated approval request: {enquiry.reference}')
            continue
        _notify(
            recipient, sender=actor, title=f'Escalated request: {enquiry.reference}',
            message=f'Level {enquiry.escalation_level}: {enquiry.escalation_reason}',
            action_url=hr_help_desk.workspace_url(enquiry), priority='HIGH',
            metadata={'enquiry_id': enquiry.pk, 'escalation_level': enquiry.escalation_level,
                      'event_type': 'enquiry_escalation_information', 'requires_action': False},
        )
    return enquiry


@transaction.atomic
def propose_resolution(enquiry, *, actor, summary):
    summary = str(summary or '').strip()
    if not summary:
        raise ValueError('A resolution summary is required.')
    if (enquiry.approval_required and enquiry.approval_status != 'approved'
            and not hr_help_desk.is_hr_enquiry(enquiry)):
        raise ValueError('Manager approval is required before proposing resolution.')
    enquiry.resolution_summary = summary
    enquiry.resolution_proposed_at = timezone.now()
    enquiry.status = 'pending_confirmation'
    enquiry.save(update_fields=['resolution_summary', 'resolution_proposed_at', 'status', 'updated_at'])
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=actor, action='resolution_proposed', details={'summary': summary},
    )
    if enquiry.requester:
        _notify(
            enquiry.requester, sender=actor, title=f'Confirm resolution: {enquiry.reference}',
            message='RADAI has proposed a resolution. Please confirm or reopen the request.',
            action_url=f'/my-enquiries/{enquiry.pk}', priority='HIGH',
            metadata={'enquiry_id': enquiry.pk, 'action': 'confirm_resolution'},
        )
    else:
        from django.conf import settings
        feedback_url = f"{getattr(settings, 'FRONTEND_URL', 'https://radai.ae').rstrip('/')}/enquiry/feedback/{enquiry.feedback_token}"
        _email_external_response(enquiry, f'{summary}\n\nConfirm the resolution and leave feedback: {feedback_url}')
    return enquiry


@transaction.atomic
def confirm_resolution(enquiry, *, actor=None, accepted=True, comment=''):
    now = timezone.now()
    if accepted:
        # User confirmation completes the service lifecycle and closes the
        # ticket. Feedback is collected after closure as a separate reporting
        # step and must never be required in order to close the request.
        enquiry.status = 'closed'
        enquiry.resolved_at = now
        enquiry.resolution_confirmed_at = now
        enquiry.closed_at = now
        action = 'resolution_confirmed_and_closed'
    else:
        enquiry.status = 'reopened'
        enquiry.resolved_at = None
        enquiry.resolution_confirmed_at = None
        enquiry.escalation_level = min(3, enquiry.escalation_level + 1)
        enquiry.escalated_at = now
        enquiry.escalation_reason = str(comment or 'Requester rejected the proposed resolution')
        if hr_help_desk.is_hr_enquiry(enquiry):
            enquiry.due_at = now + timedelta(hours=hr_help_desk.HR_SLA_HOURS)
        action = 'resolution_rejected'
    enquiry.save(update_fields=[
        'status', 'resolved_at', 'resolution_confirmed_at', 'escalation_level',
        'escalated_at', 'escalation_reason', 'closed_at', 'due_at', 'updated_at',
    ])
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=actor, action=action, details={'comment': str(comment or '')},
    )
    if hr_help_desk.is_hr_enquiry(enquiry):
        if enquiry.assigned_to or not accepted:
            hr_help_desk.notify_hr(
                enquiry, sender=actor, title=f'Resolution {"confirmed" if accepted else "rejected"}: {enquiry.reference}',
                message=f'{hr_help_desk.topic_label(enquiry)} · {enquiry.name}',
                priority='NORMAL' if accepted else 'HIGH', event='hr_enquiry_resolution',
            )
    elif enquiry.assigned_to:
        _notify(
            enquiry.assigned_to, sender=actor,
            title=f'Resolution {"confirmed" if accepted else "rejected"}: {enquiry.reference}',
            message=str(comment or enquiry.subject), action_url=hr_help_desk.workspace_url(enquiry),
            priority='NORMAL' if accepted else 'HIGH', metadata={'enquiry_id': enquiry.pk},
        )
    return enquiry


@transaction.atomic
def submit_feedback(enquiry, *, rating, comment='', would_recommend=None, actor=None):
    try:
        rating = int(rating)
    except (TypeError, ValueError):
        raise ValueError('Rating must be a number from 1 to 5.')
    if rating < 1 or rating > 5:
        raise ValueError('Rating must be between 1 and 5.')
    if enquiry.status not in ('resolved', 'closed'):
        raise ValueError('Feedback is available after the resolution is confirmed.')
    feedback, _ = EnquiryFeedback.objects.update_or_create(
        enquiry=enquiry,
        defaults={
            'submitted_by': actor if getattr(actor, 'is_authenticated', False) else None,
            'rating': rating, 'comment': str(comment or '').strip(),
            'resolution_confirmed': True, 'would_recommend': would_recommend,
        },
    )
    enquiry.status = 'closed'
    enquiry.closed_at = timezone.now()
    enquiry.save(update_fields=['status', 'closed_at', 'updated_at'])
    EnquiryActivity.objects.create(
        enquiry=enquiry, actor=actor if getattr(actor, 'is_authenticated', False) else None,
        action='feedback_submitted', details={'rating': rating, 'feedback_id': feedback.pk},
    )
    if enquiry.assigned_to:
        _notify(
            enquiry.assigned_to, sender=actor if getattr(actor, 'is_authenticated', False) else None,
            title=f'Feedback received: {enquiry.reference}', message=f'{rating}/5 rating received.',
            action_url=hr_help_desk.workspace_url(enquiry), metadata={'enquiry_id': enquiry.pk, 'rating': rating},
        )
    return feedback


def process_sla_escalations(now=None):
    """Idempotent scheduled escalation pass; run from Celery beat or the management command."""
    now = now or timezone.now()
    queryset = Enquiry.objects.filter(due_at__lt=now).exclude(
        status__in=['resolved', 'closed', 'spam', 'pending_confirmation'],
    )
    processed = 0
    for enquiry in queryset.select_related('assigned_to'):
        if hr_help_desk.is_hr_enquiry(enquiry) and not hr_help_desk.is_hr_overdue(enquiry, now):
            continue  # Waiting for the employee, not for HR.
        # Escalate once at the deadline, then once per additional 24-hour breach.
        required_level = min(3, 1 + max(0, int((now - enquiry.due_at).total_seconds() // 86400)))
        if enquiry.escalation_level < required_level:
            escalate_enquiry(enquiry, reason=f'SLA overdue by {now - enquiry.due_at}')
            processed += 1
    return processed
