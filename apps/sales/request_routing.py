"""Route an opportunity to the preparation workflow its client request needs (no AI).

Request type -> workflow:
- EOI                    -> EOI letter (after Go/No-Go, unchanged)
- RFT / RFP / ITT        -> technical and commercial proposal (after Go/No-Go)
- RFQ                    -> quotation; the full proposal when the client also asks
                            for technical content (``technical_required``)
- RFI                    -> information response
- PQQ / prequalification -> prequalification
- clarification/addendum -> no new opportunity (email matching links them)

Legacy values keep their meaning: ``tender`` is an RFT, the ``eio`` typo is an
EOI, and budgetary/technical/commercial/techno-commercial stay on the proposal
path as before. A blank, ``other`` or ``direct_enquiry`` type is ``unconfirmed``:
it keeps today's behaviour and asks a person to confirm the request type.

Detection reads the requested deliverables in the email body and attachments
before the subject, so an RFQ that asks for a technical proposal is routed to
the proposal. A person can always correct the type; every change is audited.
"""

import re

from django.utils import timezone
from rest_framework.exceptions import ValidationError

WORKFLOWS = {
    'eoi_letter': 'EOI letter',
    'proposal': 'Technical and commercial proposal',
    'quotation': 'Quotation',
    'information_response': 'Information response',
    'prequalification': 'Prequalification',
    'unconfirmed': 'Confirm the request type',
}
PROPOSAL_TYPES = frozenset({'tender', 'rft', 'rfp', 'itt', 'budgetary', 'technical', 'commercial', 'techno_commercial'})
# Never prepared as a proposal (they have their own output).
NON_PROPOSAL_TYPES = frozenset({'eoi', 'eio', 'rfi', 'pqq'})
REQUEST_TYPES = ('eoi', 'rft', 'rfp', 'itt', 'rfq', 'rfi', 'pqq')

# Strong request phrases only; a passing mention of "tender" is not a request.
TYPE_PATTERNS = (
    ('pqq', r'pre-?\s?qualification\s+(?:questionnaire|document|submission|form)s?|\bPQQ\b'),
    ('eoi', r'expressions?\s+of\s+interest|\bEOI\b'),
    ('rfi', r'request\s+for\s+information\b'),
    ('itt', r'invitation\s+to\s+tender|\bITT\b'),
    ('rfp', r'request\s+for\s+proposals?\b|\bRFP\b'),
    ('rft', r'request\s+for\s+tenders?\b|\bRFT\b'),
    ('rfq', r'request\s+for\s+quotations?\b|\bRFQ\b|submit\s+(?:your|a|the|our)\s+(?:best\s+)?quotation'),
)
TECHNICAL = re.compile(
    r'technical\s+(?:proposal|offer|bid|submission|envelope)s?|techno[-\s]?commercial'
    r'|technical\s+(?:and|&)\s+commercial\s+(?:proposal|offer|bid|submission)s?|execution\s+methodology',
    re.I,
)
CLASSIFICATION_TYPES = {
    'rfq': 'rfq', 'eoi': 'eoi', 'rft': 'rft', 'rfp': 'rfp', 'itt': 'itt',
    'tender_opportunity': 'rft', 'proposal_request': 'rfp',
}
MAX_TEXT = 200_000


def _hits(text):
    found = {}
    for kind, pattern in TYPE_PATTERNS:
        matches = list(re.finditer(pattern, text, re.I))
        if matches:
            found[kind] = (len(matches), matches[0].group(0)[:120])
    return found


def detect_request(*, subject='', body='', attachment_texts=(), classification=''):
    """Deterministic request type from the requested deliverables.

    Returns ``{type, technical_required, needs_review, evidence, version}``.
    """
    content = '\n'.join([str(body or ''), *[str(text or '') for text in attachment_texts]])[:MAX_TEXT]
    content_hits = _hits(content)
    classified = CLASSIFICATION_TYPES.get(str(classification or '').lower(), '')
    needs_review = False
    if len(content_hits) == 1:
        kind = next(iter(content_hits))
    elif content_hits:
        # Several requests are named: the classifier decides if it agrees, else the most cited.
        kind = classified if classified in content_hits else max(content_hits, key=lambda key: content_hits[key][0])
        needs_review = classified not in content_hits
    else:
        subject_hits = _hits(str(subject or ''))
        kind = classified or (next(iter(subject_hits)) if len(subject_hits) == 1 else '')
        needs_review = bool(kind) and not classified
    technical = TECHNICAL.search(content)
    evidence = [{'type': key, 'source': 'content', 'text': text} for key, (_, text) in content_hits.items()]
    if technical:
        evidence.append({'type': 'technical_required', 'source': 'content', 'text': technical.group(0)[:120]})
    return {'type': kind, 'technical_required': bool(technical), 'needs_review': needs_review,
            'evidence': evidence[:6], 'version': 1}


def detect_for_intake(intake, classification=''):
    texts = []
    for row in intake.source_attachments.all()[:20]:
        chunks = row.text_chunks if isinstance(row.text_chunks, list) else []
        texts.append(' '.join(item.get('text', '') for item in chunks
                              if isinstance(item, dict) and isinstance(item.get('text'), str)))
    return detect_request(subject=intake.subject, body=intake.body_preview, attachment_texts=texts,
                          classification=classification)


def routing_record(detected, reviewed_type):
    """What is stored on the opportunity at email conversion."""
    record = {**detected, 'detected_type': detected.get('type', ''), 'source': 'email'}
    record.pop('type', None)
    if reviewed_type and detected.get('type') and _canonical(reviewed_type) != _canonical(detected['type']):
        record['needs_review'] = True
        record['conflict'] = {'reviewed': reviewed_type, 'detected': detected['type']}
    return record


def _canonical(value):
    return {'tender': 'rft', 'eio': 'eoi'}.get(value, value)


def routing(deal):
    value = (deal.custom_fields or {}).get('request_routing')
    return value if isinstance(value, dict) else {}


def preparation_workflow(deal):
    kind = deal.opportunity_type or ''
    if kind in ('eoi', 'eio'):
        return 'eoi_letter'
    if kind == 'rfi':
        return 'information_response'
    if kind == 'pqq':
        return 'prequalification'
    if kind == 'rfq':
        return 'proposal' if routing(deal).get('technical_required') else 'quotation'
    if kind in PROPOSAL_TYPES:
        return 'proposal'
    return 'unconfirmed'


def projection(deal):
    data = routing(deal)
    workflow = preparation_workflow(deal)
    return {
        'workflow': workflow, 'workflow_label': WORKFLOWS[workflow],
        'technical_required': bool(data.get('technical_required')),
        'detected_type': data.get('detected_type', ''), 'needs_review': bool(data.get('needs_review')),
        'evidence': data.get('evidence', []) if isinstance(data.get('evidence'), list) else [],
        'progress_suggestion': data.get('progress_suggestion') or None,
    }


NOT_A_PROPOSAL = {
    'eoi_letter': 'This is an EOI: prepare the EOI letter, not a proposal.',
    'information_response': 'This is an RFI: prepare an information response, not a proposal.',
    'prequalification': 'This is a prequalification request: complete the questionnaire, not a proposal.',
    'quotation': ('This RFQ asks for a commercial quotation. Mark "technical proposal required" on the '
                  'opportunity to build a technical proposal.'),
}


def proposal_blocker(deal):
    """Reason a draft (proposal or quotation) cannot be started, else ''."""
    workflow = preparation_workflow(deal)
    return NOT_A_PROPOSAL[workflow] if workflow in ('eoi_letter', 'information_response', 'prequalification') else ''


def require_technical_proposal(deal):
    workflow = preparation_workflow(deal)
    if workflow in NOT_A_PROPOSAL:
        raise ValidationError({'opportunity_type': NOT_A_PROPOSAL[workflow]})


EOI_TYPES = ('eoi', 'eio')
GO_DECISIONS = ('bid', 'conditional_bid')


def reopen_go_after_eoi(deal, actor, previous_type, *, method):
    """An EOI's Go does not authorise a tender proposal: leaving EOI needs a new Go/No-Go.

    The opportunity returns to Qualified / Pending on the same VF. The EOI decision is kept in
    the audit trail; the EOI letter, Planning link and pre-award project are not touched.
    Call inside the caller's transaction, after the new type is saved.
    """
    if previous_type not in EOI_TYPES or deal.opportunity_type in EOI_TYPES:
        return False
    if deal.stage != 'proposal' or deal.bid_decision not in GO_DECISIONS:
        return False
    from .models import Deal, OpportunityAuditEvent
    now = timezone.now()
    previous = {
        'decision': deal.bid_decision, 'reason': deal.bid_decision_reason or '',
        'decided_by': deal.bid_decided_by_id,
        'decided_at': deal.bid_decided_at.isoformat() if deal.bid_decided_at else None,
    }
    fields = dict(deal.custom_fields or {})
    data = dict(routing(deal))
    data['go_reopened'] = {'at': now.isoformat(), 'by': getattr(actor, 'pk', None),
                           'from_type': previous_type, 'to_type': deal.opportunity_type}
    fields['request_routing'] = data
    changes = {'stage': 'qualified', 'bid_decision': 'pending', 'bid_decision_reason': '',
               'bid_decided_by': None, 'bid_decided_at': None, 'stage_entered_at': now,
               'custom_fields': fields, 'updated_at': now}
    Deal.objects.filter(pk=deal.pk).update(**changes)
    for name, value in changes.items():
        setattr(deal, name, value)
    OpportunityAuditEvent.objects.create(
        opportunity=deal, actor=actor, event_type='go_decision_reopened',
        from_stage='proposal', to_stage='qualified',
        reason='The EOI Go does not cover the tender: a new Go/No-Go decision is required.',
        data={'from_type': previous_type, 'to_type': deal.opportunity_type, 'method': method,
              'previous_decision': previous},
    )
    return True


def require_new_go(deal):
    """After EOI -> tender, nothing is built until a new Go is recorded."""
    if routing(deal).get('go_reopened') and not (deal.stage == 'proposal' and deal.bid_decision in GO_DECISIONS):
        raise ValidationError({'bid_decision': 'This opportunity moved from EOI to a tender. Record a new '
                                               'Go/No-Go decision before building the proposal.'})


def keep_stored_routing(deal, data):
    """General edits cannot change or remove request_routing; only the request-type action can."""
    incoming = data.get('custom_fields')
    if not isinstance(incoming, dict):
        return data
    stored = (deal.custom_fields or {}).get('request_routing')
    fields = {key: value for key, value in incoming.items() if key != 'request_routing'}
    if stored is not None:
        fields['request_routing'] = stored
    data = data.dict() if hasattr(data, 'dict') else dict(data)
    data['custom_fields'] = fields
    return data


def suggest_progress(deal, detected, *, source_email_intake_id):
    """An RFT/RFP/ITT arriving for an EOI opportunity: suggest progressing it (same VF)."""
    if deal.opportunity_type not in ('eoi', 'eio') or detected.get('type') not in ('rft', 'rfp', 'itt', 'rfq'):
        return False
    from .models import Deal, OpportunityAuditEvent
    fields = dict(deal.custom_fields or {})
    data = dict(routing(deal))
    data['progress_suggestion'] = {
        'to': detected['type'], 'technical_required': bool(detected.get('technical_required')),
        'source_email_intake_id': str(source_email_intake_id), 'suggested_at': timezone.now().isoformat(),
    }
    fields['request_routing'] = data
    Deal.objects.filter(pk=deal.pk).update(custom_fields=fields)
    deal.custom_fields = fields
    OpportunityAuditEvent.objects.create(
        opportunity=deal, actor=None, event_type='request_type_progress_suggested',
        data={'from': deal.opportunity_type, **data['progress_suggestion']},
    )
    return True


def change_request_type(deal, actor, *, opportunity_type, technical_required=None, reason=''):
    """A person confirms or corrects the request type (also EOI -> RFT on the same VF)."""
    from .models import Deal, OpportunityAuditEvent
    allowed = {value for value, _ in Deal._meta.get_field('opportunity_type').choices}
    if opportunity_type not in allowed:
        raise ValidationError({'opportunity_type': 'Choose a valid request type.'})
    reason = str(reason or '').strip()
    if len(reason) > 500:
        raise ValidationError({'reason': 'Use at most 500 characters.'})
    previous_type, previous = deal.opportunity_type, routing(deal)
    data = dict(previous)
    suggestion = data.pop('progress_suggestion', None)
    if technical_required is not None:
        data['technical_required'] = bool(technical_required)
    data.update(needs_review=False, confirmed_by=actor.pk, confirmed_at=timezone.now().isoformat())
    data.pop('conflict', None)
    fields = {**(deal.custom_fields or {}), 'request_routing': data}
    deal.opportunity_type, deal.custom_fields = opportunity_type, fields
    deal.save(update_fields=['opportunity_type', 'custom_fields', 'updated_at'])
    OpportunityAuditEvent.objects.create(
        opportunity=deal, actor=actor, event_type='request_type_changed',
        data={'from': previous_type, 'to': opportunity_type,
              'technical_required': bool(data.get('technical_required')),
              'previous_technical_required': bool(previous.get('technical_required')),
              'progressed_from_eoi': previous_type in ('eoi', 'eio') and opportunity_type not in ('eoi', 'eio'),
              'accepted_suggestion': suggestion, 'reason': reason,
              'workflow': preparation_workflow(deal)},
    )
    reopen_go_after_eoi(deal, actor, previous_type, method='request_type')
    return deal
