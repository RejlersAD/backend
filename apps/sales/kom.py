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
from datetime import date

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.rbac.action_policy import module_action_allowed, record_workflow_not_denied
from .kom_agenda import ITEM_KEYS, ITEMS, build_agenda, current_key
from .kom_models import BidKickOffMeeting
from .kom_registers import (COMPLIANCE, build_registers, merge_clarifications, stable_id, suggested_actions,
                            tender_questions)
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
MAX_ATTENDEES, MAX_DECISIONS, MAX_ACTIONS, MAX_QUESTIONS = 40, 60, 80, 60
MAX_NOTES, MAX_TEXT, MAX_REFERENCE, MAX_JUSTIFICATION, MAX_NAME = 4000, 700, 200, 250, 120
MAX_QUESTION, MAX_COMPLIANCE_NOTE = 500, 300
ACTION_STATUSES = {'open': 'Open', 'done': 'Done'}
DEFAULT_LOCATION = 'Abu Dhabi'   # a new draft's meeting place (editable), decision 2026-12-25
OPTIONAL_KEYS = {item[0] for item in ITEMS if item[3]}
_DECISION_ID = re.compile(r'^[A-Za-z0-9-]{1,40}$')
KOM_FOLDER = re.compile(r'\bKOM\b|kick[\s-]*off', re.I)


class KickOffConflict(APIException):
    status_code = 409
    default_detail = 'This kick-off meeting changed. Refresh it and review before saving.'


class KickOffPreviewUnavailable(APIException):
    status_code = 503
    default_detail = 'The presentation preview could not be created. Download the PowerPoint to open it.'


PREVIEW_CACHE_SECONDS = 3600              # the PDF view of a deck, kept by content hash (not filed anywhere)
PREVIEW_CACHE_MAX = 20 * 1024 * 1024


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


def _tender(quote):
    from .kom_sources import proposal_tender
    return proposal_tender(quote)


def _record(deal, quote):
    owner = deal.owner
    return (('Client', deal.client.company_name if deal.client_id else ''), ('Opportunity', deal.deal_name),
            ('Proposal number', quote.quote_number if quote else ''), ('Client reference', deal.client_reference),
            ('Location', deal.location),
            ('Submission due', deal.submission_due_date.strftime('%d %b %Y') if deal.submission_due_date else ''),
            ('Opportunity owner', _person(owner) if owner else ''))


def _quantities(quote, actor, tender, previous_registers):
    """The tender's package quantity sheets (kom_quantities), reused while the tender analysis is unchanged."""
    from .kom_quantities import package_quantities

    if tender is None:
        return {}
    earlier = (previous_registers or {}).get('package_quantities')
    if isinstance(earlier, dict) and earlier.get('job_id') == tender['job_id']:
        return earlier
    return package_quantities(quote, actor)


def _agenda(deal, actor, previous=None, previous_registers=None, with_tender=False):
    """(agenda, basis, registers, tender questions) from the opportunity analysis and the proposal's tender
    analysis and tender scope. Needs at least one of the two analyses. `with_tender`: the proposal's tender
    reading (kom_sources.proposal_tender, or None) is returned fifth, for the KOM writer."""
    evaluation, data = _evaluation(deal, actor)
    quote = linked_quote(deal)
    tender = _tender(quote)
    if evaluation is None and tender is None:
        raise ValidationError({'analysis': 'Run the Opportunity Analysis (Analysis tab) or the proposal\'s tender '
                                           'analysis first; the agenda is built from them.'})
    if tender is not None:
        tender = {**tender, 'package_quantities': _quantities(quote, actor, tender, previous_registers)}
    scope = _scope(quote)
    registers = build_registers(tender, scope)
    basis = {'analysis_id': (data.get('id') or '') if evaluation else '',
             'analysis_updated_at': (data.get('updated_at') or '') if evaluation else '',
             'quote_id': str(quote.pk) if quote else '', 'tender_scope_version': scope['version'] if scope else None,
             'tender_job_id': tender['job_id'] if tender else ''}
    agenda = build_agenda(evaluation or {}, scope, previous, _record(deal, quote), tender, registers,
                          _milestones(deal))
    result = agenda, basis, registers, tender_questions(tender, evaluation, _known_facts(deal))
    return (*result, tender) if with_tender else result


def _milestones(deal):
    """Bid dates the opportunity record holds: (label, date, source), in date order."""
    rows = [(field, label) for field, label in (
        ('open_date', 'Opportunity opened'), ('submission_due_date', 'Bid submission due'),
        ('expected_close_date', 'Expected decision (opportunity close date)'),
        ('expected_start_date', 'Expected project start')) if getattr(deal, field, None)]
    rows.sort(key=lambda row: getattr(deal, row[0]))
    result = [(label, getattr(deal, field).strftime('%d %b %Y'), 'Opportunity record') for field, label in rows]
    if deal.next_action_date and deal.next_action:
        result.append((f'Next action ({deal.next_action[:120]})', deal.next_action_date.strftime('%d %b %Y'),
                       'Opportunity record'))
    return result


def _known_facts(deal):
    """Tender facts the opportunity record already answers (their clarification questions are dropped)."""
    known = set()
    if deal.submission_due_date:
        known.add('closing_date')
    if _text_value(deal.client_reference):
        known.add('reference')
    return known


def _text_value(value):
    return ' '.join(str(value or '').split())


def _agenda_outdated(row):
    """True when the analysis or the proposal's tender scope changed after the agenda was built."""
    from .analysis_models import OpportunityAnalysis
    from .models import QuoteTenderScope

    from .kom_sources import latest_tender_job

    basis = row.agenda_basis or {}
    if not basis.get('analysis_id') and not basis.get('tender_job_id'):
        return False
    if basis.get('analysis_id'):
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
    job = latest_tender_job(quote)
    if str(job.pk if job else '') != (basis.get('tender_job_id') or ''):
        return True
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
        if agenda_key and not current_key(agenda_key):
            raise ValidationError({'decisions': f'Decision {index}: unknown agenda item.'})
        agenda_key = current_key(agenda_key) if agenda_key else ''   # a draft built before the 12 KOM sections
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
    # Keys of this draft's own agenda (a draft built before the 12 KOM sections keeps its keys until refreshed).
    unknown = set(value) - set(ITEM_KEYS) - {item['key'] for item in agenda}
    if unknown:
        raise ValidationError({'agenda_notes': 'Unknown agenda item.'})
    for item in agenda:
        if item['key'] in value:
            item['notes'] = _clean(value[item['key']], MAX_NOTES, 'agenda_notes')
    return agenda


def _included(agenda, value):
    """The team includes or leaves out optional agenda items; required items are always included."""
    if not isinstance(value, dict) or set(value) - OPTIONAL_KEYS or not all(isinstance(v, bool) for v in value.values()):
        raise ValidationError({'agenda_included': 'Only optional agenda items can be included or left out.'})
    for item in agenda:
        if item['key'] in value:
            item['included'], item['include_set'] = value[item['key']], True
    return agenda


def _compliance(value, registers):
    """{requirement id: {'status', 'note'}} for requirements listed in the compliance summary."""
    listed = {row['id'] for row in ((registers or {}).get('requirements') or {}).get('items') or []}
    if not isinstance(value, dict) or set(value) - listed:
        raise ValidationError({'compliance': 'Set a status only for requirements in the compliance summary.'})
    result = {}
    for requirement_id, entry in value.items():
        if not isinstance(entry, dict) or entry.get('status') not in COMPLIANCE:
            raise ValidationError({'compliance': 'Choose a compliance status.'})
        note = _clean(entry.get('note'), MAX_COMPLIANCE_NOTE, 'compliance')
        if entry['status'] != 'open' or note:
            result[requirement_id] = {'status': entry['status'], 'note': note}
    return result


def _clarifications(value, existing):
    """The team's clarification questions: tender questions keep their source; new ones are the team's."""
    if not isinstance(value, list) or len(value) > MAX_QUESTIONS:
        raise ValidationError({'clarifications': f'Give a list of at most {MAX_QUESTIONS} questions.'})
    known = {row.get('id'): row for row in existing or []}
    rows, seen = [], set()
    for index, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise ValidationError({'clarifications': f'Question {index} is not valid.'})
        question = _clean(item.get('question'), MAX_QUESTION, 'clarifications')
        if not question:
            raise ValidationError({'clarifications': f'Question {index}: write the question.'})
        previous = known.get(str(item.get('id') or ''))
        question_id = previous['id'] if previous else stable_id('T', f'{question}|{index}')
        if question_id in seen:
            raise ValidationError({'clarifications': f'Question {index} is listed twice.'})
        seen.add(question_id)
        rows.append({'id': question_id, 'question': question, 'include': bool(item.get('include', True)),
                     'origin': previous.get('origin', 'team') if previous else 'team',
                     'source_file': previous.get('source_file', '') if previous else '',
                     'source_page': previous.get('source_page', '') if previous else ''})
    return rows


def _due(value, index):
    if value in (None, ''):
        return ''
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValidationError({'actions': f'Action {index}: use a date (YYYY-MM-DD).'})
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValidationError({'actions': f'Action {index}: use a valid date.'}) from None
    return value


def _actions(value):
    if not isinstance(value, list) or len(value) > MAX_ACTIONS:
        raise ValidationError({'actions': f'Give a list of at most {MAX_ACTIONS} actions.'})
    rows, seen = [], set()
    for index, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise ValidationError({'actions': f'Action {index} is not valid.'})
        task = _clean(item.get('task'), MAX_TEXT, 'actions')
        if not task:
            raise ValidationError({'actions': f'Action {index}: write the task.'})
        status = item.get('status') or 'open'
        if status not in ACTION_STATUSES:
            raise ValidationError({'actions': f'Action {index}: unknown status.'})
        agenda_key = item.get('agenda_key') or ''
        if agenda_key and agenda_key not in ITEM_KEYS:
            raise ValidationError({'actions': f'Action {index}: unknown agenda item.'})
        action_id = str(item.get('id') or '')
        if not _DECISION_ID.match(action_id) or action_id in seen:
            action_id = uuid.uuid4().hex[:12]
        seen.add(action_id)
        rows.append({'id': action_id, 'task': task, 'owner': _clean(item.get('owner'), MAX_NAME, 'actions'),
                     'due': _due(item.get('due'), index), 'status': status, 'agenda_key': agenda_key,
                     'origin': 'suggested' if item.get('origin') == 'suggested' else 'team'})
    return rows


# --- projection ----------------------------------------------------------------------------

def _person(user):
    if user is None:
        return ''
    return (user.get_full_name() or '').strip() or user.get_username()


def _serialize(row, *, outdated=False):
    return {'id': str(row.pk), 'revision': row.revision, 'status': row.status, 'row_version': row.row_version,
            'meeting_at': row.meeting_at.isoformat() if row.meeting_at else None, 'location': row.location,
            'attendees': row.attendees, 'agenda': row.agenda, 'decisions': row.decisions,
            'registers': row.registers or {}, 'compliance': row.compliance or {},
            'clarifications': row.clarifications or [], 'actions': row.actions or [],
            'minutes_file': row.minutes_file or None, 'deck_file': row.deck_file or None,
            'created_by': _person(row.created_by),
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
            'compliance_statuses': [{'key': key, 'label': label} for key, label in COMPLIANCE.items()],
            'action_statuses': [{'key': key, 'label': label} for key, label in ACTION_STATUSES.items()],
            'draft': _serialize(draft, outdated=_agenda_outdated(draft)) if draft else None,
            'approved': _serialize(approved) if approved else None,
            'history': [{'id': str(row.pk), 'revision': row.revision, 'status': row.status,
                         'approved_at': row.approved_at.isoformat() if row.approved_at else None,
                         'approved_by': _person(row.approved_by), 'minutes_file': row.minutes_file or None,
                         'deck_file': row.deck_file or None}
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
        agenda, basis, registers, questions = _agenda(deal, actor, approved.agenda if approved else None,
                                                      approved.registers if approved else None)
        if approved and (approved.registers or {}).get('kom_writer'):
            # The approved slides' text is reused while the tender is unchanged (no new AI request).
            registers = {**registers, 'kom_writer': approved.registers['kom_writer']}
        revision = (deal.kick_off_meetings.aggregate(value=Max('revision'))['value'] or 0) + 1
        if approved:
            # Decisions and actions of an earlier agenda version move to the current item keys.
            decisions = [{**item, 'agenda_key': current_key(item.get('agenda_key') or '')}
                         for item in approved.decisions]
            actions = [{**item, 'agenda_key': current_key(item.get('agenda_key') or '')}
                       for item in approved.actions or []]
            listed = {row['id'] for row in registers['requirements']['items']}
            compliance = {key: value for key, value in (approved.compliance or {}).items() if key in listed}
            clarifications = merge_clarifications(approved.clarifications, questions)
        else:
            decisions, compliance, actions = [], {}, []
            clarifications = merge_clarifications([], questions)
        if not actions:
            due = deal.submission_due_date.isoformat() if deal.submission_due_date else ''
            actions = suggested_actions(registers, due, len(clarifications))
        row = BidKickOffMeeting.objects.create(
            opportunity=deal, revision=revision, created_by=actor, agenda=agenda, agenda_basis=basis,
            registers=registers, compliance=compliance, clarifications=clarifications, actions=actions,
            meeting_at=approved.meeting_at if approved else None,
            location=(approved.location if approved else '') or DEFAULT_LOCATION,
            attendees=list(approved.attendees) if approved else [], decisions=decisions)
        _audit(deal, actor, 'kick_off_started', data={'kom_id': str(row.pk), 'revision': revision})
    return projection(deal_id, actor)


def update_draft(deal_id, kom_id, actor, data):
    allowed = {'row_version', 'meeting_at', 'location', 'attendees', 'agenda_notes', 'agenda_included', 'decisions',
               'compliance', 'clarifications', 'actions'}
    if not isinstance(data, dict) or set(data) - allowed:
        raise ValidationError({'detail': 'Only meeting details, attendees, notes, agenda items, decisions, compliance, '
                                         'clarifications and actions can be changed.'})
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
        if 'agenda_notes' in data or 'agenda_included' in data:
            agenda = [dict(item) for item in row.agenda]
            if 'agenda_notes' in data:
                agenda = _notes(agenda, data['agenda_notes'])
            if 'agenda_included' in data:
                agenda = _included(agenda, data['agenda_included'])
            row.agenda = agenda
            fields.append('agenda')
        if 'decisions' in data:
            row.decisions = _decisions(data['decisions'])
            fields.append('decisions')
        if 'compliance' in data:
            row.compliance = _compliance(data['compliance'], row.registers)
            fields.append('compliance')
        if 'clarifications' in data:
            row.clarifications = _clarifications(data['clarifications'], row.clarifications)
            fields.append('clarifications')
        if 'actions' in data:
            row.actions = _actions(data['actions'])
            fields.append('actions')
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
        _refresh(deal, actor, row)
        row.row_version += 1
        row.save(update_fields=REFRESHED_FIELDS + ['row_version', 'updated_at'])
    return projection(deal_id, actor)


REFRESHED_FIELDS = ['agenda', 'agenda_basis', 'registers', 'clarifications', 'decisions', 'actions']


def _refresh(deal, actor, row):
    """Rebuild a draft's tender-derived content (agenda facts, registers, tender questions) from the
    current analyses, then the slides' text (kom_writer: AI, reused while its inputs are unchanged; the
    no-AI text when the AI is off or fails). The team's notes, include choices, decisions, compliance
    statuses, actions and clarification wording are kept. The caller saves REFRESHED_FIELDS."""
    from .kom_writer import suggested_questions, write_slides

    first_registers = not row.registers   # a draft built before the registers existed
    previous_writer = (row.registers or {}).get('kom_writer')
    row.agenda, row.agenda_basis, registers, questions, tender = _agenda(deal, actor, row.agenda, row.registers,
                                                                         with_tender=True)
    # Questions already on the list (the writer does not repeat them); its own earlier ones are not
    # counted, so its inputs stay the same from one refresh to the next.
    raised = [entry['question'] for entry in merge_clarifications(row.clarifications, questions)
              if entry.get('origin') != 'ai']
    writer = write_slides(row.agenda, registers, tender, previous_writer, raised)
    row.registers = {**registers, 'kom_writer': writer}
    row.clarifications = merge_clarifications(row.clarifications, questions + suggested_questions(writer))
    row.decisions = [{**item, 'agenda_key': current_key(item.get('agenda_key') or '')} for item in row.decisions]
    if first_registers and not row.actions:
        due = deal.submission_due_date.isoformat() if deal.submission_due_date else ''
        row.actions = suggested_actions(row.registers, due, len(row.clarifications))
    _audit(deal, actor, 'kick_off_agenda_refreshed', data={'kom_id': str(row.pk), 'revision': row.revision})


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
        if not row.meeting_at:   # attendees are optional; the minutes say 'Not recorded'
            raise ValidationError({'detail': 'Before approval, record the meeting date and time.'})
        now = timezone.now()
        pdf = render_minutes(row, deal, approver=actor, approved_at=now)
        digest = hashlib.sha256(pdf).hexdigest()
        name = f'{_file_code(deal)}-KOM-Minutes-Rev{row.revision}.pdf'   # see proposal_engine_service.KOM_MINUTES_NAME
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


def _file_code(deal):
    return re.sub(r'[\\/:*?"<>|\s]+', '-', deal.deal_code).strip('-.') or 'Opportunity'


def create_presentation(deal_id, kom_id, actor, data):
    """Generate the KOM PowerPoint from the record (draft or approved revision) with the company KOM
    template and file it in the internal KOM folder; a later one becomes a new version of the same file.

    A draft's tender-derived content is rebuilt first (`_refresh`, the team's entries kept), so the deck
    never shows an agenda built by older rules or from an older analysis. An approved revision is
    rendered exactly as approved."""
    from .kom_pptx import render_deck
    from .private_attachments import upload_private_file

    if not isinstance(data, dict) or set(data) - {'row_version'}:
        raise ValidationError({'detail': 'Send the row_version only.'})
    deal = _deal(deal_id, actor, write=True)
    _require_go(deal)
    with transaction.atomic():
        deal = _deal(deal_id, actor, write=True, lock=True)
        row = _row(deal, kom_id, lock=True)
        if row.status == 'superseded':
            raise KickOffConflict('This revision is superseded; use the current kick-off meeting.')
        refreshed = row.status == 'draft'
        if refreshed:
            _require_draft(row, data.get('row_version'))
            _refresh(deal, actor, row)
        deck = render_deck(row, deal, quote=linked_quote(deal))
        digest = hashlib.sha256(deck).hexdigest()
        name = f'{_file_code(deal)}-KOM-Presentation-Rev{row.revision}.pptx'   # see KOM_DECK_NAME
        key, folder = _minutes_folder(actor, deal)
        request_id = uuid.uuid5(uuid.NAMESPACE_URL, f'sales_kom_deck:{row.pk}:{digest}')
        item, _ = upload_private_file(deal, actor, key, ContentFile(deck, name=name), request_id, subfolder_id=folder)
        row.deck_file = {'file_id': item['id'], 'folder': key, 'name': name, 'sha256': digest, 'size': len(deck),
                         'document_version': item.get('version'), 'generated_at': timezone.now().isoformat(),
                         'from_status': row.status}
        fields = ['deck_file', 'updated_at']
        if refreshed:
            row.row_version += 1
            fields += REFRESHED_FIELDS + ['row_version']
        row.save(update_fields=fields)
        _audit(deal, actor, 'kick_off_presentation_created', data={
            'kom_id': str(row.pk), 'revision': row.revision, 'status': row.status, 'sha256': digest})
    return projection(deal_id, actor)


def presentation_preview(deal_id, kom_id, actor):
    """The filed KOM PowerPoint as PDF pages for the preview: (pdf bytes, file name).

    Read only. The deck is read with the same access as its download and converted by the proposal
    engine's converter; the PDF is kept briefly in the cache by content hash, never filed.
    """
    import subprocess
    import tempfile
    from pathlib import Path

    from django.conf import settings
    from django.core.cache import cache
    from proposal_engine.convert import ConversionError, Converter
    from .private_attachments import download_private_file

    deal = _deal(deal_id, actor)
    row = _row(deal, kom_id)
    deck = row.deck_file or {}
    if not deck.get('file_id') or not deck.get('folder'):
        raise NotFound('This kick-off meeting has no presentation yet.')
    output, name = download_private_file(deal, actor, deck['folder'], deck['file_id'])
    with output:
        data = output.read()
    key = f'sales_kom_deck_preview:{hashlib.sha256(data).hexdigest()}'
    pdf = cache.get(key)
    if pdf is None:
        with tempfile.TemporaryDirectory(prefix='kom_preview_') as work:
            source = Path(work) / 'presentation.pptx'
            source.write_bytes(data)
            converter = Converter(Path(work) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
            try:
                pdf = converter.to_pdf(source).read_bytes()
            except (ConversionError, OSError, subprocess.SubprocessError):
                raise KickOffPreviewUnavailable() from None
            finally:
                converter.close()
        if len(pdf) <= PREVIEW_CACHE_MAX:
            cache.set(key, pdf, PREVIEW_CACHE_SECONDS)
    return pdf, f'{Path(name or deck.get("name") or "KOM-Presentation").stem}.pdf'


# --- proposal build --------------------------------------------------------------------------

def kick_off_state(deal):
    """(latest approved KOM or None, whether a draft exists). Callers enforce access."""
    approved = deal.kick_off_meetings.filter(status='approved').order_by('-revision').first()
    return approved, deal.kick_off_meetings.filter(status='draft').exists()


def proposal_decisions(row):
    """Approved decisions the proposal may use: every category except `other`."""
    return [item for item in (row.decisions if row else []) if item.get('category') in CATEGORIES
            and item.get('category') != 'other' and (item.get('text') or '').strip()]
