"""Match an incoming email to an existing opportunity before any new VF (no AI).

Strong signals:
- ``same_thread``: a reply in an Outlook thread already linked to an opportunity.
- ``same_reference``: same identified client and normalized tender reference.
- ``same_document``: an identical document (sha256) is already filed or linked.

A match is ``certain`` only when:
- the opportunity is active (not deleted, not in a closed stage);
- a known client does not conflict with the opportunity's client;
- a reference match has no conflicting known tender portal;
- a document match has an identified client that matches (a document alone
  never proves the client);
- exactly one opportunity has such eligible signals, and no other strong
  evidence (thread, reference or document) points at another opportunity.

Everything else is ``possible`` and needs a person: similar name, scope
overlap, closed opportunities, another client, unknown client by reference,
another portal, and strong signals that are unsafe to trust.
"""

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from difflib import SequenceMatcher

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException

from .decision_terminology import decision_text
from .models import DEAL_STAGES, Client, Contact, Deal, OpportunityAuditEvent, SalesEmailIntake
from .opportunity_duplicates import (
    CLOSED_STAGES, MAX_OVERRIDE_REASON, MIN_OVERRIDE_REASON, NAME_SIMILARITY, NAME_WINDOW_DAYS,
    deals_with_reference, normalize_name, normalize_reference,
)

logger = logging.getLogger(__name__)

CERTAIN_SIGNALS = frozenset({'same_thread', 'same_reference', 'same_document'})
# Evidence that names one specific opportunity. If any of it points at a second
# opportunity, nothing is linked automatically. Similar name and scope overlap
# are discovery hints only and never block.
STRONG_SIGNALS = CERTAIN_SIGNALS | {
    'closed_reference', 'closed_document', 'other_client_reference', 'reference_only',
    'other_portal_reference',
}
SIGNAL_TEXT = {
    'same_thread': 'Same email thread',
    'same_reference': 'Same client and tender reference',
    'same_document': 'Same document already filed',
    'similar_name': 'Similar project name',
    'scope_overlap': 'Overlapping scope text',
    'closed_reference': 'Same reference, closed opportunity',
    'closed_document': 'Same document, closed opportunity',
    'other_client_reference': 'Same reference, another client',
    'reference_only': 'Same tender reference (client not identified)',
    'other_portal_reference': 'Same reference, different tender portal',
}
# Signature logos and inline images repeat in every email from a client: only
# real documents of a meaningful size can identify a tender.
DOCUMENT_EXTENSIONS = frozenset({
    '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.xlsm', '.ppt', '.pptx', '.dwg', '.dxf',
    '.zip', '.rar', '.7z', '.rtf', '.csv', '.txt', '.msg', '.eml',
})
MIN_DOCUMENT_BYTES = 10_000
SHINGLE = 5
MIN_SHINGLES = 40
SCOPE_OVERLAP = 0.5
MAX_SCOPE_CHARS = 200_000
MAX_SCOPE_CANDIDATES = 200
MAX_MATCHES = 10
REPLY_PREFIX = re.compile(r'^\s*(?:(?:re|fw|fwd|aw|wg)\s*:\s*)+', re.I)


@dataclass
class EmailFacts:
    client_id: object = None
    reference: str = ''
    names: tuple = ()
    conversation_id: str = ''
    mailbox_connection_id: object = None
    document_hashes: tuple = ()
    scope_texts: tuple = ()
    exclude_intake_id: object = None
    source_portal: str = ''


def _portal(value):
    return value.strip().casefold() if isinstance(value, str) else ''


def _different_portal(facts, deal):
    """Proven distinct portals may reuse a reference (existing email rule)."""
    identity = (deal.custom_fields or {}).get('email_tender_identity')
    known = _portal(identity.get('source_portal')) if isinstance(identity, dict) else ''
    return bool(_portal(facts.source_portal) and known and _portal(facts.source_portal) != known)


@dataclass
class Candidate:
    deal: Deal
    signals: list = field(default_factory=list)
    certainty: str = 'possible'


def _is_closed(deal):
    """Closed opportunities (lost, no-bid, cancelled, awarded, converted) are never linked automatically."""
    return deal.stage in CLOSED_STAGES


def _eligible_certain_signals(facts, candidate):
    """Strong signals on this candidate that are safe to act on without a person."""
    deal = candidate.deal
    if deal.is_deleted or _is_closed(deal):
        return set()
    if facts.client_id is not None and deal.client_id != facts.client_id:
        return set()
    signals = set(candidate.signals)
    eligible = set()
    # A linked thread may identify the opportunity even when the client is unknown.
    if 'same_thread' in signals:
        eligible.add('same_thread')
    client_matches = facts.client_id is not None and deal.client_id == facts.client_id
    if 'same_reference' in signals and client_matches and not _different_portal(facts, deal):
        eligible.add('same_reference')
    if 'same_document' in signals and client_matches:
        eligible.add('same_document')
    return eligible


def _resolve_certainty(found, facts):
    """``certain`` only for exactly one eligible target with no strong evidence elsewhere."""
    eligible = []
    for candidate in found.values():
        candidate.certainty = 'possible'
        if _eligible_certain_signals(facts, candidate):
            eligible.append(candidate)
    if len(eligible) != 1:
        return 'possible' if found else 'none'
    target = eligible[0]
    if any(c is not target and STRONG_SIGNALS & set(c.signals) for c in found.values()):
        return 'possible'
    target.certainty = 'certain'
    return 'certain'


def _is_document(name, size):
    return (os.path.splitext(str(name or ''))[1].casefold() in DOCUMENT_EXTENSIONS
            and (size or 0) >= MIN_DOCUMENT_BYTES)


def _attachment_text(attachment):
    chunks = attachment.text_chunks if isinstance(attachment.text_chunks, list) else []
    return ' '.join(item.get('text', '') for item in chunks
                    if isinstance(item, dict) and isinstance(item.get('text'), str))[:MAX_SCOPE_CHARS]


def _shingles(text):
    words = re.findall(r'[a-z0-9]+', str(text or '').casefold())
    return {' '.join(words[index:index + SHINGLE]) for index in range(max(0, len(words) - SHINGLE + 1))}


def resolve_client_id(*, sender_email='', names=()):
    """A unique client by contact email, else by exact normalized company name."""
    from .email_customer_matching import NAME_FIELDS, normalize_customer_name
    sender = str(sender_email or '').strip()
    if sender:
        clients = set(Contact.objects.filter(email__iexact=sender).values_list('client_id', flat=True)[:3])
        if len(clients) == 1:
            return clients.pop()
    for name in names:
        normalized = normalize_customer_name(name or '')
        if not normalized:
            continue
        found = []
        for row in Client.objects.values('pk', *NAME_FIELDS).iterator(chunk_size=500):
            if any(normalize_customer_name(row[key]) == normalized for key in NAME_FIELDS):
                found.append(row['pk'])
                if len(found) > 1:
                    break
        if len(found) == 1:
            return found[0]
    return None


def facts_from_intake(intake, snapshot=None, *, client_id=None, reference=None, project_name=None):
    """Facts from a saved email; reviewed values (when given) replace detected ones."""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    detected_names = [snapshot.get('organization_name'), snapshot.get('customer_name')]
    if client_id is None:
        client_id = resolve_client_id(sender_email=intake.sender_email, names=[n for n in detected_names if n])
    attachments = list(intake.source_attachments.all()) if intake.pk else []
    if reference is None:
        # A detected reference counts only with source text evidence (as in
        # the earlier exact matcher); a reviewed reference is taken as given.
        evidence = snapshot.get('evidence') if isinstance(snapshot.get('evidence'), dict) else {}
        reference = snapshot.get('tender_reference') or '' if evidence.get('tender_reference') else ''
    return EmailFacts(
        client_id=client_id,
        reference=reference,
        names=tuple(name for name in (
            project_name if project_name is not None else snapshot.get('project_name'),
            REPLY_PREFIX.sub('', intake.subject or ''),
        ) if name),
        conversation_id=intake.conversation_id or '',
        mailbox_connection_id=intake.mailbox_connection_id,
        document_hashes=tuple(row.sha256 for row in attachments if row.sha256 and _is_document(row.name, row.size)),
        scope_texts=tuple(text for text in (
            _attachment_text(row) for row in attachments if _is_document(row.name, row.size)) if text),
        exclude_intake_id=intake.pk,
        source_portal=snapshot.get('source_portal') or '',
    )


def match_email(facts):
    found = {}

    def add(deal, signal):
        if deal is None or deal.is_deleted:
            return
        candidate = found.setdefault(deal.pk, Candidate(deal=deal))
        if signal not in candidate.signals:
            candidate.signals.append(signal)

    deals = Deal.objects.filter(is_deleted=False).select_related('client', 'owner')
    intakes = SalesEmailIntake.objects.filter(opportunity__isnull=False)
    if facts.exclude_intake_id:
        intakes = intakes.exclude(pk=facts.exclude_intake_id)

    if facts.conversation_id and facts.mailbox_connection_id:
        ids = set(intakes.filter(
            mailbox_connection_id=facts.mailbox_connection_id, conversation_id=facts.conversation_id,
        ).values_list('opportunity_id', flat=True)[:20])
        for deal in deals.filter(pk__in=ids):
            add(deal, 'same_thread')

    if normalize_reference(facts.reference):
        for deal in deals_with_reference(facts.reference, deals):
            if facts.client_id is None:
                add(deal, 'reference_only')
            elif deal.client_id != facts.client_id:
                add(deal, 'other_client_reference')
            elif _different_portal(facts, deal):
                add(deal, 'other_portal_reference')
            elif _is_closed(deal):
                add(deal, 'closed_reference')
            else:
                add(deal, 'same_reference')

    hashes = [value for value in facts.document_hashes if value]
    if hashes:
        from .evidence_models import SalesEmailIntakeAttachment
        from .workspace_models import OpportunityWorkspaceUpload
        ids = set(SalesEmailIntakeAttachment.objects.filter(
            sha256__in=hashes, intake__opportunity__isnull=False,
        ).exclude(intake_id=facts.exclude_intake_id).values_list('intake__opportunity_id', flat=True)[:50])
        ids |= set(OpportunityWorkspaceUpload.objects.filter(
            sha256__in=hashes, status='ready',
        ).values_list('workspace__opportunity_id', flat=True)[:50])
        for deal in deals.filter(pk__in=ids):
            add(deal, 'closed_document' if _is_closed(deal) else 'same_document')

    if facts.client_id:
        names = [normalize_name(name) for name in facts.names]
        names = [name for name in names if len(name) >= 6]
        if names:
            since = timezone.now() - timedelta(days=NAME_WINDOW_DAYS)
            recent = deals.filter(client_id=facts.client_id).filter(
                Q(created_at__gte=since) | ~Q(stage__in=CLOSED_STAGES),
            ).order_by('-created_at')[:500]
            for deal in recent:
                other = normalize_name(deal.deal_name)
                if other and any(SequenceMatcher(None, name, other).ratio() >= NAME_SIMILARITY for name in names):
                    add(deal, 'similar_name')

        incoming = [shingles for shingles in (_shingles(text) for text in facts.scope_texts)
                    if len(shingles) >= MIN_SHINGLES]
        if incoming:
            from .evidence_models import SalesEmailIntakeAttachment
            rows = SalesEmailIntakeAttachment.objects.filter(
                intake__opportunity__client_id=facts.client_id, intake__opportunity__is_deleted=False,
            ).exclude(intake_id=facts.exclude_intake_id).exclude(text_chunks=[]).select_related(
                'intake__opportunity__client', 'intake__opportunity__owner',
            ).order_by('-created_at')[:MAX_SCOPE_CANDIDATES]
            for row in rows:
                known = _shingles(_attachment_text(row))
                if len(known) < MIN_SHINGLES:
                    continue
                if any(len(mine & known) / min(len(mine), len(known)) >= SCOPE_OVERLAP for mine in incoming):
                    add(row.intake.opportunity, 'scope_overlap')

    state = _resolve_certainty(found, facts)
    ordered = sorted(found.values(), key=lambda c: (
        c.certainty != 'certain', -len(CERTAIN_SIGNALS & set(c.signals)), -len(c.signals),
        -c.deal.created_at.timestamp(),
    ))[:MAX_MATCHES]
    return {'state': state, 'matches': ordered}


def serialize_candidates(result, visible_ids=()):
    """Identifying fields only (same rule as manual registration); ``can_open``
    says whether this user may open and link the record."""
    visible = set(visible_ids)
    rows = []
    for candidate in result['matches']:
        deal = candidate.deal
        rows.append({
            'id': str(deal.pk),
            'kind': 'email_certain' if candidate.certainty == 'certain' else 'email_possible',
            'certainty': candidate.certainty,
            'signals': list(candidate.signals),
            'reason': ' · '.join(SIGNAL_TEXT.get(signal, signal) for signal in candidate.signals),
            'deal_code': deal.deal_code,
            'deal_name': deal.deal_name,
            # Kept for the earlier archive-pilot consumer.
            'code': deal.deal_code,
            'title': deal.deal_name,
            'client_name': deal.client.company_name if deal.client_id else '',
            'client_reference': deal.client_reference,
            'stage': deal.stage,
            'stage_display': decision_text(DEAL_STAGES.get(deal.stage, {}).get('name', deal.stage)),
            'owner_name': (deal.owner.get_full_name() or deal.owner.username) if deal.owner_id else '',
            'open_date': deal.open_date.isoformat() if deal.open_date else None,
            'can_open': deal.pk in visible,
        })
    return {'state': result['state'], 'matches': rows}


class EmailMatchesOpportunity(APIException):
    status_code = 409
    default_code = 'email_matches_opportunity'
    default_detail = ('This email belongs to an existing opportunity. Link it there, or confirm '
                      'this is a different opportunity and give a reason.')

    def __init__(self, result):
        self.result = result
        super().__init__()


def email_match_response(conflict, user):
    from rest_framework.response import Response
    from .email_permissions import visible_email_opportunities
    visible = visible_email_opportunities(user).filter(
        pk__in=[candidate.deal.pk for candidate in conflict.result['matches']],
    ).values_list('pk', flat=True)
    return Response({
        'detail': str(conflict.detail), 'code': conflict.default_code,
        **serialize_candidates(conflict.result, visible),
    }, status=409)


def require_new_opportunity(facts, override_reason):
    """Block a new VF when the email certainly belongs to an existing opportunity.

    Returns the audit fragment for an accepted override, else ``{}``.
    """
    result = match_email(facts)
    if result['state'] != 'certain':
        return {}
    reason = str(override_reason or '').strip()
    if len(reason) < MIN_OVERRIDE_REASON:
        raise EmailMatchesOpportunity(result)
    return {'email_match_override': {
        'reason': reason[:MAX_OVERRIDE_REASON],
        'matched': result['matches'][0].deal.deal_code,
        'signals': result['matches'][0].signals,
    }}


def link_intake(intake, candidate, *, actor, method, classification=None, snapshot=None):
    """Caller holds the intake row lock. Records the link in the opportunity audit."""
    data = {
        'source_email_intake_id': str(intake.pk), 'source_message_id': intake.source_message_id,
        'match_method': method, 'match_signals': list(candidate.signals),
    }
    if classification is not None:
        data['reviewed_classification'] = classification
    if snapshot is not None:
        data['reviewed_email_analysis'] = snapshot
    OpportunityAuditEvent.objects.create(
        opportunity=candidate.deal, actor=actor, event_type='opportunity_linked_from_email', data=data,
    )
    intake.opportunity = candidate.deal
    intake.status = 'converted'
    intake.reviewed_by = actor
    intake.reviewed_at = timezone.now()
    if method == 'automatic':
        intake.resolution_note = ('Linked automatically to {}: {}.'.format(
            candidate.deal.deal_code, ', '.join(SIGNAL_TEXT.get(s, s) for s in candidate.signals).lower()))[:1000]
    intake.save(update_fields=['opportunity', 'status', 'reviewed_by', 'reviewed_at',
                               'resolution_note', 'updated_at'])
    # An RFT/RFP/ITT/RFQ for an EOI opportunity: suggest progressing it on the same VF
    # (a person confirms; nothing changes type automatically).
    if candidate.deal.opportunity_type in ('eoi', 'eio'):
        from .request_routing import detect_for_intake, suggest_progress
        code = classification.get('code') if isinstance(classification, dict) else classification
        suggest_progress(candidate.deal, detect_for_intake(intake, code or ''), source_email_intake_id=intake.pk)
    # File the email and its attachments under this opportunity once the link commits.
    from .email_filing import file_intake
    intake_id, actor_id = intake.pk, getattr(actor, 'pk', None)
    transaction.on_commit(lambda: file_intake(intake_id, actor_id=actor_id, method=method))
    return intake


def auto_link_intake(intake_id):
    """Link a newly saved email when it certainly belongs to one opportunity.

    Never raises: a matching failure leaves the email in the review queue.
    """
    try:
        with transaction.atomic():
            intake = SalesEmailIntake.objects.select_for_update().filter(pk=intake_id).first()
            if intake is None or intake.opportunity_id or intake.status != 'received':
                return None
            from .saved_email_analysis import analyze_saved_email
            snapshot = analyze_saved_email(intake)
            facts = facts_from_intake(intake, snapshot)
            result = match_email(facts)
            if result['state'] != 'certain':
                return None
            candidate = result['matches'][0]
            # Defensive re-check right before the write.
            if candidate.certainty != 'certain' or not _eligible_certain_signals(facts, candidate):
                return None
            link_intake(intake, candidate, actor=None, method='automatic')
            return candidate.deal
    except Exception:  # noqa: BLE001 - intake storage must never fail on matching
        logger.exception('Automatic email-to-opportunity matching failed for intake %s', intake_id)
        return None
