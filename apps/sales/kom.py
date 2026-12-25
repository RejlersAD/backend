"""Internal bid kick-off meeting (KOM) commands and projection.

The KOM is held after the Go decision. Its agenda comes from the tender analysis (kom_agenda), its
minutes are issued as a PDF into the opportunity's internal bid folder, and its approved decisions
are read by the Technical Proposal build (`approved_kick_off`). Approval needs the Sales
opportunity approve right; edits need update access. Approved revisions never change.
"""
from __future__ import annotations

import hashlib
import re
import uuid

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.rbac.action_policy import module_action_allowed, record_workflow_not_denied
from .kom_agenda import ITEM_KEYS, build_agenda
from .kom_models import BidKickOffMeeting
from .opportunity_workspace import workspace_allowed
from .workflow import _audit

GO_DECISIONS = {'bid', 'conditional_bid'}
CATEGORIES = {
    'technical_qualification': 'Technical qualification',
    'commercial_qualification': 'Commercial qualification',
    'scope_assumption': 'Scope assumption',
    'schedule': 'Schedule basis',
    'win_theme': 'Win theme',
    'other': 'Other (not used in the proposal)',
}
QUALIFICATION_TABLE = {'technical_qualification': 'technical', 'commercial_qualification': 'commercial'}
MAX_ATTENDEES, MAX_DECISIONS = 40, 60
MAX_NOTES, MAX_TEXT, MAX_REFERENCE, MAX_JUSTIFICATION, MAX_NAME = 4000, 700, 200, 250, 120
_DECISION_ID = re.compile(r'^[A-Za-z0-9-]{1,40}$')
KOM_FOLDER = re.compile(r'\bKOM\b|kick[\s-]*off', re.I)


class KickOffConflict(APIException):
    status_code = 409
    default_detail = 'This kick-off meeting changed. Refresh it and review before saving.'


# --- access -------------------------------------------------------------------------------

def _deal(deal_id, actor, *, write=False, lock=False):
    from .bid_preparation import _deal as preparation_deal
    return preparation_deal(deal_id, actor, write=write, lock=lock)


def _current(actor):
    return get_user_model().objects.filter(pk=getattr(actor, 'pk', None), is_active=True).first()


def can_approve(actor):
    current = _current(actor)
    return bool(current and module_action_allowed(current, 'sales_opportunities', 'approve')
                and record_workflow_not_denied(current, 'sales_opportunities', 'approve'))


def _require_approver(actor):
    if not can_approve(actor):
        raise PermissionDenied('Approving kick-off minutes needs the Sales opportunity approve right.')


def _require_go(deal):
    if deal.bid_decision not in GO_DECISIONS:
        raise ValidationError({'bid_decision': 'The kick-off meeting is available after the Go decision.'})


def _row(deal, kom_id, *, lock=False):
    try:
        kom_uuid = uuid.UUID(str(kom_id))
    except (TypeError, ValueError, AttributeError):
        raise ValidationError({'kom_id': 'A valid UUID is required.'}) from None
    query = BidKickOffMeeting.objects.filter(opportunity=deal, pk=kom_uuid)
    if lock:
        query = query.select_for_update(of=('self',))
    row = query.first()
    if row is None:
        raise NotFound('This kick-off meeting is unavailable.')
    return row


def _require_draft(row, row_version):
    if row.status != 'draft':
        raise KickOffConflict('This kick-off meeting is approved; start a new revision to change it.')
    if row_version is None or str(row_version) != str(row.row_version):
        raise KickOffConflict()


# --- tender basis --------------------------------------------------------------------------

def linked_quote(deal):
    """The opportunity's current proposal: newest that is not cancelled or withdrawn."""
    return (deal.quotes.exclude(status__in=['cancelled', 'withdrawn'])
            .order_by('-created_at', '-version').first())


def _scope(quote):
    from .tender_scope import latest_scope
    row = latest_scope(quote) if quote else None
    return {'version': row.version, 'content': row.content} if row else None


def _evaluation(deal, actor):
    """(tender evaluation, analysis projection) of the actor's current analysis, or (None, projection)."""
    from .opportunity_analysis import analysis_projection
    try:
        data = analysis_projection(deal, actor)
    except PermissionDenied:
        return None, {}
    evaluation = ((data.get('result') or {}).get('manager_review') or {}).get('tender_evaluation')
    if data.get('stale') or not evaluation:
        return None, data
    return evaluation, data


def _agenda(deal, actor, previous=None):
    evaluation, data = _evaluation(deal, actor)
    if evaluation is None:
        raise ValidationError({'analysis': 'Run the Opportunity Analysis (Analysis tab) first; the agenda is built '
                                           'from it.'})
    quote = linked_quote(deal)
    scope = _scope(quote)
    basis = {'analysis_id': data.get('id') or '', 'analysis_updated_at': data.get('updated_at') or '',
             'quote_id': str(quote.pk) if quote else '', 'tender_scope_version': scope['version'] if scope else None}
    record = (('Opportunity', deal.deal_name), ('Client', deal.client.company_name if deal.client_id else ''),
              ('Client reference', deal.client_reference), ('Location', deal.location),
              ('Submission due', deal.submission_due_date.strftime('%d %b %Y') if deal.submission_due_date else ''))
    return build_agenda(evaluation, scope, previous, record), basis


def _agenda_outdated(row):
    """True when the analysis or the proposal's tender scope changed after the agenda was built."""
    from .analysis_models import OpportunityAnalysis
    from .models import QuoteTenderScope

    basis = row.agenda_basis or {}
    if not basis.get('analysis_id'):
        return False
    try:
        analysis_id = uuid.UUID(str(basis['analysis_id']))
    except ValueError:
        return True
    updated = OpportunityAnalysis.objects.filter(pk=analysis_id).values_list('updated_at', flat=True).first()
    if updated is None or updated.isoformat() != basis.get('analysis_updated_at'):
        return True
    quote = linked_quote(row.opportunity)
    if str(quote.pk if quote else '') != (basis.get('quote_id') or ''):
        return True
    if quote is None:
        return False
    latest = QuoteTenderScope.objects.filter(quote=quote).aggregate(value=Max('version'))['value']
    return latest != basis.get('tender_scope_version')


# --- validation ----------------------------------------------------------------------------

def _clean(value, limit, field):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValidationError({field: 'Text is required.'})
    text = value.strip()
    if len(text) > limit:
        raise ValidationError({field: f'Use at most {limit} characters.'})
    return text


def _meeting_at(value):
    if value in (None, ''):
        return None
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed is None:
        raise ValidationError({'meeting_at': 'Use an ISO date and time.'})
    return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed


def _attendees(value):
    if not isinstance(value, list) or len(value) > MAX_ATTENDEES:
        raise ValidationError({'attendees': f'Give a list of at most {MAX_ATTENDEES} attendees.'})
    rows = []
    for item in value:
        if not isinstance(item, dict):
            raise ValidationError({'attendees': 'Each attendee needs a name and a role.'})
        name = _clean(item.get('name'), MAX_NAME, 'attendees')
        role = _clean(item.get('role'), MAX_NAME, 'attendees')
        if name:
            rows.append({'name': name, 'role': role})
    return rows


def _decisions(value):
    if not isinstance(value, list) or len(value) > MAX_DECISIONS:
        raise ValidationError({'decisions': f'Give a list of at most {MAX_DECISIONS} decisions.'})
    rows, seen = [], set()
    for index, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise ValidationError({'decisions': f'Decision {index} is not valid.'})
        category = item.get('category')
        if category not in CATEGORIES:
            raise ValidationError({'decisions': f'Decision {index}: choose a category.'})
        agenda_key = item.get('agenda_key') or ''
        if agenda_key and agenda_key not in ITEM_KEYS:
            raise ValidationError({'decisions': f'Decision {index}: unknown agenda item.'})
        text = _clean(item.get('text'), MAX_TEXT, 'decisions')
        if not text:
            raise ValidationError({'decisions': f'Decision {index}: write the decision.'})
        justification = _clean(item.get('justification'), MAX_JUSTIFICATION, 'decisions')
        if category in QUALIFICATION_TABLE and not justification:
            raise ValidationError({'decisions': f'Decision {index}: a qualification needs a justification.'})
        decision_id = str(item.get('id') or '')
        if not _DECISION_ID.match(decision_id) or decision_id in seen:
            decision_id = uuid.uuid4().hex[:12]
        seen.add(decision_id)
        rows.append({'id': decision_id, 'agenda_key': agenda_key, 'category': category, 'text': text,
                     'reference': _clean(item.get('reference'), MAX_REFERENCE, 'decisions'),
                     'justification': justification})
    return rows


def _notes(agenda, value):
    if not isinstance(value, dict):
        raise ValidationError({'agenda_notes': 'Give notes by agenda item.'})
    unknown = set(value) - set(ITEM_KEYS)
    if unknown:
        raise ValidationError({'agenda_notes': 'Unknown agenda item.'})
    for item in agenda:
        if item['key'] in value:
            item['notes'] = _clean(value[item['key']], MAX_NOTES, 'agenda_notes')
    return agenda


# --- projection ----------------------------------------------------------------------------

def _person(user):
    if user is None:
        return ''
    return (user.get_full_name() or '').strip() or user.get_username()


def _serialize(row, *, outdated=False):
    return {'id': str(row.pk), 'revision': row.revision, 'status': row.status, 'row_version': row.row_version,
            'meeting_at': row.meeting_at.isoformat() if row.meeting_at else None, 'location': row.location,
            'attendees': row.attendees, 'agenda': row.agenda, 'decisions': row.decisions,
            'minutes_file': row.minutes_file or None, 'created_by': _person(row.created_by),
            'created_at': row.created_at.isoformat(), 'approved_by': _person(row.approved_by),
            'approved_at': row.approved_at.isoformat() if row.approved_at else None,
            'agenda_outdated': outdated}


def projection(deal_id, actor):
    deal = _deal(deal_id, actor)
    rows = list(deal.kick_off_meetings.select_related('created_by', 'approved_by').order_by('-revision')[:20])
    draft = next((row for row in rows if row.status == 'draft'), None)
    approved = next((row for row in rows if row.status == 'approved'), None)
    go = deal.bid_decision in GO_DECISIONS
    return {'opportunity_id': str(deal.pk), 'go_decision': go,
            'can_edit': go and workspace_allowed(actor, 'update'),
            'can_approve': go and can_approve(actor),
            'categories': [{'key': key, 'label': label, 'used_in_proposal': key != 'other',
                            'qualification': key in QUALIFICATION_TABLE} for key, label in CATEGORIES.items()],
            'draft': _serialize(draft, outdated=_agenda_outdated(draft)) if draft else None,
            'approved': _serialize(approved) if approved else None,
            'history': [{'id': str(row.pk), 'revision': row.revision, 'status': row.status,
                         'approved_at': row.approved_at.isoformat() if row.approved_at else None,
                         'approved_by': _person(row.approved_by), 'minutes_file': row.minutes_file or None}
                        for row in rows if row.status != 'draft']}


# --- commands ------------------------------------------------------------------------------

def start_draft(deal_id, actor, data=None):
    """Start the draft: a first KOM, or a new revision copied from the latest approved one."""
    if data not in (None, {}) and not isinstance(data, dict):
        raise ValidationError({'detail': 'Send an empty body.'})
    deal = _deal(deal_id, actor, write=True)
    _require_go(deal)
    with transaction.atomic():
        deal = _deal(deal_id, actor, write=True, lock=True)
        if deal.kick_off_meetings.filter(status='draft').exists():
            raise KickOffConflict('A draft kick-off meeting already exists; refresh the page.')
        approved = deal.kick_off_meetings.filter(status='approved').order_by('-revision').first()
        agenda, basis = _agenda(deal, actor, approved.agenda if approved else None)
        revision = (deal.kick_off_meetings.aggregate(value=Max('revision'))['value'] or 0) + 1
        row = BidKickOffMeeting.objects.create(
            opportunity=deal, revision=revision, created_by=actor, agenda=agenda, agenda_basis=basis,
            meeting_at=approved.meeting_at if approved else None, location=approved.location if approved else '',
            attendees=list(approved.attendees) if approved else [],
            decisions=list(approved.decisions) if approved else [])
        _audit(deal, actor, 'kick_off_started', data={'kom_id': str(row.pk), 'revision': revision})
    return projection(deal_id, actor)


def update_draft(deal_id, kom_id, actor, data):
    allowed = {'row_version', 'meeting_at', 'location', 'attendees', 'agenda_notes', 'decisions'}
    if not isinstance(data, dict) or set(data) - allowed:
        raise ValidationError({'detail': 'Only meeting details, attendees, notes and decisions can be changed.'})
    deal = _deal(deal_id, actor, write=True)
    _require_go(deal)
    with transaction.atomic():
        row = _row(deal, kom_id, lock=True)
        _require_draft(row, data.get('row_version'))
        fields = ['row_version', 'updated_at']
        if 'meeting_at' in data:
            row.meeting_at = _meeting_at(data['meeting_at'])
            fields.append('meeting_at')
        if 'location' in data:
            row.location = _clean(data['location'], 200, 'location')
            fields.append('location')
        if 'attendees' in data:
            row.attendees = _attendees(data['attendees'])
            fields.append('attendees')
        if 'agenda_notes' in data:
            row.agenda = _notes([dict(item) for item in row.agenda], data['agenda_notes'])
            fields.append('agenda')
        if 'decisions' in data:
            row.decisions = _decisions(data['decisions'])
            fields.append('decisions')
        row.row_version += 1
        row.save(update_fields=fields)
    return projection(deal_id, actor)


def refresh_agenda(deal_id, kom_id, actor, data):
    if not isinstance(data, dict) or set(data) - {'row_version'}:
        raise ValidationError({'detail': 'Send the row_version only.'})
    deal = _deal(deal_id, actor, write=True)
    _require_go(deal)
    with transaction.atomic():
        row = _row(deal, kom_id, lock=True)
        _require_draft(row, data.get('row_version'))
        row.agenda, row.agenda_basis = _agenda(deal, actor, row.agenda)
        row.row_version += 1
        row.save(update_fields=['agenda', 'agenda_basis', 'row_version', 'updated_at'])
        _audit(deal, actor, 'kick_off_agenda_refreshed', data={'kom_id': str(row.pk), 'revision': row.revision})
    return projection(deal_id, actor)


def _minutes_folder(actor, deal):
    """The internal bid folder for KOM material (config `internal_folders`), created when missing."""
    from proposal_engine.config import load_config

    from .private_attachments import create_private_subfolder
    from .proposal_folder_copy import INTERNAL_FOLDER, _subfolder_id

    names = (load_config(None).get('thomas_layout') or {}).get('internal_folders') or []
    name = next((value for value in names if KOM_FOLDER.search(value)), None)
    if not name:
        return INTERNAL_FOLDER, None
    return INTERNAL_FOLDER, _subfolder_id(actor, deal, INTERNAL_FOLDER, (name,), create_private_subfolder)


def approve(deal_id, kom_id, actor, data):
    """Freeze the draft as the approved revision, issue its minutes PDF and supersede the previous one."""
    from .kom_pdf import render_minutes
    from .private_attachments import upload_private_file

    if not isinstance(data, dict) or set(data) - {'row_version'}:
        raise ValidationError({'detail': 'Send the row_version only.'})
    deal = _deal(deal_id, actor, write=True)
    _require_go(deal)
    _require_approver(actor)
    with transaction.atomic():
        deal = _deal(deal_id, actor, write=True, lock=True)
        row = _row(deal, kom_id, lock=True)
        _require_draft(row, data.get('row_version'))
        missing = [label for label, value in (('meeting date and time', row.meeting_at),
                                              ('attendees', row.attendees)) if not value]
        if missing:
            raise ValidationError({'detail': 'Before approval, record the ' + ' and '.join(missing) + '.'})
        now = timezone.now()
        pdf = render_minutes(row, deal, approver=actor, approved_at=now)
        digest = hashlib.sha256(pdf).hexdigest()
        code = re.sub(r'[\\/:*?"<>|\s]+', '-', deal.deal_code).strip('-.') or 'Opportunity'
        name = f'{code}-KOM-Minutes-Rev{row.revision}.pdf'   # see proposal_engine_service.KOM_MINUTES_NAME
        key, folder = _minutes_folder(actor, deal)
        request_id = uuid.uuid5(uuid.NAMESPACE_URL, f'sales_kom:{row.pk}:{digest}')
        item, _ = upload_private_file(deal, actor, key, ContentFile(pdf, name=name), request_id,
                                      subfolder_id=folder)
        previous = list(deal.kick_off_meetings.select_for_update().filter(status='approved'))
        for old in previous:
            old.status = 'superseded'
            old.save(update_fields=['status', 'updated_at'])
        row.status, row.approved_by, row.approved_at = 'approved', actor, now
        row.minutes_file = {'file_id': item['id'], 'folder': key, 'name': name, 'sha256': digest,
                            'size': len(pdf), 'document_version': item.get('version')}
        row.row_version += 1
        row.save(update_fields=['status', 'approved_by', 'approved_at', 'minutes_file', 'row_version',
                                'updated_at'])
        _audit(deal, actor, 'kick_off_approved', data={
            'kom_id': str(row.pk), 'revision': row.revision, 'decisions': len(row.decisions),
            'superseded': [str(old.pk) for old in previous], 'minutes_sha256': digest})
    return projection(deal_id, actor)


# --- proposal build --------------------------------------------------------------------------

def kick_off_state(deal):
    """(latest approved KOM or None, whether a draft exists). Callers enforce access."""
    approved = deal.kick_off_meetings.filter(status='approved').order_by('-revision').first()
    return approved, deal.kick_off_meetings.filter(status='draft').exists()


def proposal_decisions(row):
    """Approved decisions the proposal may use: every category except `other`."""
    return [item for item in (row.decisions if row else []) if item.get('category') in CATEGORIES
            and item.get('category') != 'other' and (item.get('text') or '').strip()]
