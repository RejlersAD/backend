"""Requester-scoped SQL outbox for incremental, source-cited Opportunity Analysis."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import logging
from pathlib import PurePosixPath
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import F, Q, Prefetch
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.rbac.action_policy import module_action_allowed
from .analysis_content import CHUNK_CHARS, document_references, extract_analysis_chunks
from .analysis_models import OpportunityAnalysis as Report, OpportunityAnalysisSource as Source, OpportunityAnalysisChunk as Chunk
from .email_permissions import visible_email_intakes
from .evidence.evidence_engine import (build_unified_evidence, document_evidence_records,
                                       email_evidence_records, resolved_value)
from .evidence.revision_detector import revision_metadata
from .evidence.opportunity_evidence import extract_opportunity_evidence
from .evidence.tender_evaluator import EVALUATION_VERSION, build_tender_evaluation
from .evidence.capability_evidence import capability_evidence
from .evidence.commercial_evidence import commercial_evidence
from .evidence.resource_evidence import resource_evidence
from .models import Deal, OpportunityWorkspaceUpload
from .opportunity_workspace import _actor, require_access, download_workspace_file

VERSION = 'opportunity_sales_review_v5_management_briefing'
REVIEW_VERSION = 'opportunity_sow_evidence_v4'
# Re-reading the same bytes gives the same result; a retry skips these files.
PERMANENT_SOURCE_FAILURES = ('source_too_large', 'unsupported_format', 'some_pages_have_no_text')
# Result keys the analysis page reads; extraction diagnostics stay server-side.
PROJECTED_RESULT_KEYS = ('sections', 'item_counts', 'relationships', 'deadline_dates', 'review_note', 'manager_review')
logger = logging.getLogger(__name__)


def enqueue_analysis(report_id):
    """Wake the worker after commit; SQL intent survives broker outages."""
    from .tasks import analyze_opportunity_step
    try:
        analyze_opportunity_step.apply_async(args=[str(report_id)], retry=False)
    except Exception:
        # Do not include broker URLs, credentials or tender text in logs.
        logger.warning('Opportunity analysis dispatch unavailable; durable intent retained.')


class ProviderUnavailable(Exception):
    pass
KINDS = ('brief', 'client_need', 'submission', 'risk', 'action', 'milestone', 'deadline', 'next_step',
         'capability_fit', 'strategic_fit', 'resources', 'commercial', 'schedule', 'clarification')
REVIEW_DIMENSIONS = ('capability_fit', 'strategic_fit', 'resources', 'execution_risk', 'commercial', 'schedule')
REVIEW_SCHEMA = {'type': 'object', 'additionalProperties': False,
    'required': ['recommendation', 'rationale', 'rationale_evidence_ids', 'dimensions', 'business_risks', 'clarifications', 'suggested_letter'],
    'properties': {
        'recommendation': {'type': 'string', 'enum': ['go', 'conditional_go', 'no_go', 'insufficient_evidence']},
        'rationale': {'type': 'string'},
        'rationale_evidence_ids': {'type': 'array', 'items': {'type': 'string'}},
        'dimensions': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['dimension', 'assessment', 'summary', 'evidence_ids'],
            'properties': {
                'dimension': {'type': 'string', 'enum': list(REVIEW_DIMENSIONS)},
                'assessment': {'type': 'string', 'enum': ['fit', 'gap', 'mixed', 'unknown']},
                'summary': {'type': 'string'},
                'evidence_ids': {'type': 'array', 'items': {'type': 'string'}},
            }}},
        'business_risks': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['category', 'risk', 'decision_impact', 'evidence_ids'],
            'properties': {
                'category': {'type': 'string', 'enum': ['attractiveness', 'profitability', 'winnability', 'commercial_exposure']},
                'risk': {'type': 'string'},
                'decision_impact': {'type': 'string'},
                'evidence_ids': {'type': 'array', 'items': {'type': 'string'}},
            }}},
        'clarifications': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['text', 'evidence_ids'],
            'properties': {'text': {'type': 'string'}, 'evidence_ids': {'type': 'array',
                'items': {'type': 'string'}}}}},
        'suggested_letter': {'type': 'string', 'enum': ['eoi', 'regret_expertise', 'regret_manpower', 'user_choice', 'none']},
    }}
PROVIDER_ERRORS = frozenset({
    'disabled', 'configuration_missing', 'configuration_invalid', 'unsupported_provider',
    'invalid_input', 'invalid_schema', 'invalid_instructions', 'input_too_large',
    'output_too_large', 'provider_timeout', 'provider_authentication', 'provider_permission',
    'provider_rate_limit', 'provider_request', 'provider_dependency_missing',
    'provider_unavailable', 'provider_refused', 'provider_incomplete', 'invalid_response',
})
SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['claims'], 'properties': {
    'claims': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
        'required': ['kind', 'text', 'excerpt', 'date'], 'properties': {
            'kind': {'type': 'string', 'enum': list(KINDS)}, 'text': {'type': 'string'},
            'excerpt': {'type': 'string'}, 'date': {'type': 'string'},
        }}}}}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def authority(deal, actor):
    if not actor or not actor.is_active:
        raise PermissionDenied('Opportunity analysis requires an active identity.')
    require_access(actor, deal, 'export')


def inventory(deal, actor):
    from .proposal_engine_service import is_generated_output
    from .proposal_evidence import archive_provenance, is_company_evidence
    """No listing/page limit: every current tracked revision participates."""
    sources = []
    # Outgoing letters are stored in the same Correspondence folder as client
    # evidence. Exclude their exact attached upload IDs so an earlier draft
    # cannot become evidence for a later Go/No-Go recommendation.
    letter_files = set()
    for custom_data in deal.letters.values_list('custom_data', flat=True):
        attachments = custom_data.get('attachments') if isinstance(custom_data, dict) else None
        if not isinstance(attachments, dict):
            continue
        for entry in attachments.get('files') or []:
            if isinstance(entry, dict) and entry.get('status') == 'ready':
                file_data = entry.get('file')
                file_id = file_data.get('id') if isinstance(file_data, dict) else None
                if file_id:
                    letter_files.add((entry.get('provider'), str(file_id)))
    rows = OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=deal, status='ready').filter(
        Q(document__isnull=True) | Q(document__head_upload_id=F('pk'))).select_related(
        'subfolder__parent__parent').order_by('created_at', 'pk')
    for row in rows:
        remote_id = str((row.result or {}).get('id') or '')
        file_id = 'radai-' + str(row.pk) if row.provider == 'radai' else remote_id
        if row.folder_key == 'correspondence' and (row.provider, file_id) in letter_files:
            continue
        if is_company_evidence(row.folder_key, row.source_path) and archive_provenance(row.source_path):
            continue  # explicitly managed draft annexes carry no tender authority
        # Generated technical-proposal outputs and the Technical Proposal folder's templates
        # (DEC-TP-001) are not sources; company evidence enclosed in a proposal section is.
        if not is_company_evidence(row.folder_key, row.source_path) and is_generated_output(row.folder_key, row.name, row):
            continue
        metadata = {'name': row.name, 'folder': row.folder_key, 'size': row.size,
                    'provider': row.provider, 'upload_id': str(row.pk),
                    'file_id': file_id,
                    'version': row.version_number, 'sha256': row.sha256,
                    'source_path': row.source_path or row.name}
        sources.append({'key': 'upload:' + str(row.pk), 'identity': digest({
            'metadata': metadata, 'sha': row.sha256, 'storage': row.storage_fingerprint,
            'encoding': row.storage_encoding, 'stored_sha': row.stored_sha256,
            'remote': row.result}), 'metadata': metadata})
    if module_action_allowed(actor, 'sales_email_intake', 'read'):
        for intake in visible_email_intakes(actor).filter(opportunity=deal).order_by('received_at', 'pk'):
            sources.append({'key': 'intake:' + str(intake.pk), 'identity': digest({
                'subject': intake.subject, 'body': intake.body_preview, 'from': intake.sender_email,
                'date': intake.sent_at or intake.received_at}), 'metadata': {
                    'name': intake.subject, 'provider': 'email_intake', 'intake_id': str(intake.pk),
                    'size': len(intake.body_preview), 'folder': 'correspondence'}})
            # Keep existing opportunity analysis available while a rolling
            # deployment still has workers with the pre-attachment model set.
            attachment_manager = getattr(intake, 'source_attachments', None)
            attachments = (attachment_manager.order_by('source_part_index', 'pk')
                           if attachment_manager is not None else ())
            for attachment in attachments:
                metadata = {'name': attachment.name, 'provider': 'email_attachment',
                            'intake_id': str(intake.pk), 'attachment_id': str(attachment.pk),
                            'size': attachment.size, 'folder': 'correspondence', 'sha256': attachment.sha256}
                sources.append({'key': 'email_attachment:' + str(attachment.pk),
                                'identity': digest({'metadata': metadata, 'sha': attachment.sha256,
                                                   'storage': attachment.storage_fingerprint}),
                                'metadata': metadata})
    return sources


def unique_sources(sources, suppressed):
    by_key = {item['key']: item for item in sources}
    valid = {
        key: entry for key, entry in suppressed.items()
        if key in by_key and isinstance(entry, dict)
        and by_key[key]['identity'] == entry.get('identity')
        and entry.get('representative') in by_key
        and by_key[entry['representative']]['identity'] == entry.get('representative_identity')
    }
    return [item for item in sources if item['key'] not in valid], valid


def _document_words(parts):
    return re.findall(r'\w+', ' '.join(text for _, text in parts).casefold())


def _same_document(parts, other_parts):
    words, other = _document_words(parts), _document_words(other_parts)
    # A one-word change can reverse a deadline or obligation in a tender.
    return bool(words) and words == other


def _duplicate_source(source, parts, diagnostic=''):
    suffix = PurePosixPath(source.metadata['name'].casefold()).suffix
    if (not source.source_key.startswith('upload:') or suffix not in {'.pdf', '.docx'}
            or not parts or diagnostic not in {'', 'document_body_only'}):
        return None
    stem = PurePosixPath(source.metadata['name'].casefold()).stem
    other_name = stem + ('.docx' if suffix == '.pdf' else '.pdf')
    for candidate in source.report.sources.filter(
        pk__lt=source.pk, source_key__startswith='upload:',
        status__in=['extracted', 'ready', 'partial'],
        metadata__name__iexact=other_name,
    ).order_by('pk'):
        name = PurePosixPath(candidate.metadata['name'].casefold())
        if name.stem != stem or name.suffix == suffix or candidate.diagnostic not in {'', 'document_body_only'}:
            continue
        other_parts = [(chunk.location, chunk.text) for chunk in candidate.chunks.order_by('ordinal')]
        if _same_document(parts, other_parts):
            return candidate
    return None


def _collapse_existing_duplicates(report):
    for source in report.sources.filter(status__in=['extracted', 'ready', 'partial']).order_by('pk'):
        if PurePosixPath(source.metadata['name'].casefold()).suffix not in {'.pdf', '.docx'}:
            continue
        parts = [(chunk.location, chunk.text) for chunk in source.chunks.order_by('ordinal')]
        duplicate = _duplicate_source(source, parts, source.diagnostic)
        if duplicate:
            report.suppressed_sources[source.source_key] = {
                'identity': source.identity, 'representative': duplicate.source_key,
                'representative_identity': duplicate.identity,
            }
            source.delete()


def snapshot(deal, actor, sources):
    from .private_attachments import _storage
    from .workspace_graph import workspace_config
    try:
        private_identity = _storage()[1]
    except Exception:
        private_identity = 'unavailable'
    remote = workspace_config()
    return digest({'version': VERSION, 'review_version': REVIEW_VERSION,
                   'provider': 'rules-only-evidence-v2', 'sources': sources,
                   'storage': private_identity, 'remote': remote.fingerprint if remote else '',
                   'opportunity': {'id': deal.pk, 'name': deal.deal_name, 'client': deal.client_id,
                                   'stage': deal.stage, 'deadline': deal.submission_due_date}})


def mark_dirty(opportunity_id):
    # Durable intent: broker failure cannot lose the invalidation.
    Report.objects.filter(opportunity_id=opportunity_id).update(
        dirty=True, status='queued', result={}, error_code='', next_attempt_at=timezone.now(),
        updated_at=timezone.now())


def request_analysis(deal, actor, retry=False):
    authority(deal, actor)
    with transaction.atomic():
        # Serialize first creation and concurrent refreshes per opportunity.
        Deal.objects.select_for_update().get(pk=deal.pk)
        # The stored result can be very large; it is not needed to queue work,
        # and loading it under the opportunity lock stalls every other request.
        report = Report.objects.defer('result').filter(opportunity=deal, requested_by=actor).first()
        if report is None:
            report = Report.objects.create(opportunity=deal, requested_by=actor)
        sources = inventory(deal, actor)
        current = snapshot(deal, actor, sources)
        if report.dirty or report.snapshot != current:
            # Files were added, changed or removed. The worker re-reads only those;
            # unchanged files keep their extracted text and claims.
            report.dirty, report.status, report.result = True, 'queued', {}
            report.next_attempt_at, report.error_code = timezone.now(), ''
            report.save()
        elif retry and report.status not in {'queued', 'running'}:
            # No file changed: retry only work that can succeed on another attempt,
            # then rebuild the decision from the stored extraction.
            Chunk.objects.filter(source__report=report).filter(
                Q(status='failed') | Q(status='ready', error_code='invalid_evidence')
            ).update(status='queued', attempts=0, error_code='')
            Source.objects.filter(report=report, status='failed').exclude(
                diagnostic__in=PERMANENT_SOURCE_FAILURES).update(status='queued', diagnostic='')
            report.status = 'queued'
            report.next_attempt_at, report.error_code = timezone.now(), ''
            report.save()
        now = timezone.now()
        if (report.status in {'queued', 'running'}
                and (not report.lease_until or report.lease_until <= now)
                and (not report.next_attempt_at or report.next_attempt_at <= now)):
            transaction.on_commit(lambda report_id=report.pk: enqueue_analysis(report_id))
    return analysis_projection(deal, actor)


def analysis_projection(deal, actor, offset=None):
    authority(deal, actor)
    from apps.rbac.data_visibility_config import is_admin_user
    admin_diagnostics = is_admin_user(actor)
    report = Report.objects.defer('result').filter(opportunity=deal, requested_by=actor).first()
    base = {'opportunity_id': str(deal.pk),
            'coverage_note': 'Includes current RADAI files, tracked SharePoint uploads, accessible linked emails and '
                             'their retained direct attachments. Untracked SharePoint changes and nested attachments '
                             'are not automatically imported.'}
    if not report:
        return {**base, 'status': 'not_started', 'result': {}, 'counts': {}, 'sources': [], 'next_offset': None}
    current_sources = inventory(deal, actor)
    stale = report.dirty or report.snapshot != snapshot(deal, actor, current_sources)
    rows = report.sources.order_by('id')
    counts = {key: 0 for key in ('queued', 'extracted', 'ready', 'partial', 'failed')}
    counts.update(Counter(rows.values_list('status', flat=True)))
    counts['total'] = len(unique_sources(current_sources, report.suppressed_sources)[0])
    counts['chunks_total'] = Chunk.objects.filter(source__report=report).count()
    counts['chunks_done'] = Chunk.objects.filter(source__report=report, status='ready').count()
    counts['chunks_failed'] = Chunk.objects.filter(source__report=report, status='failed').count()
    if stale:
        counts = {'total': len(unique_sources(current_sources, report.suppressed_sources)[0]),
                  'queued': 0, 'extracted': 0, 'ready': 0, 'partial': 0, 'failed': 0,
                  'chunks_total': 0, 'chunks_done': 0, 'chunks_failed': 0}
    # Scan progress for every viewer: files read, then text chunks analysed.
    progress = {'files_total': counts['total'], 'files_done': max(0, counts['total'] - counts['queued']),
                'chunks_total': counts['chunks_total'],
                'chunks_done': counts['chunks_done'] + counts['chunks_failed']}
    page = []
    if offset is not None and not stale:
        for row in rows[offset:offset + 25].prefetch_related(Prefetch('chunks', queryset=Chunk.objects.defer('text'))):
            claims, rejected = [], []
            parsed = []
            for chunk in row.chunks.all():
                if not chunk.text:
                    continue
                diagnostics = extract_opportunity_evidence(
                    chunk.text, source_id=row.pk, source_name=row.metadata.get('name', 'Unknown source'),
                    source_location=chunk.location,
                )
                claims.extend(diagnostics['extracted'])
                rejected.extend(diagnostics['rejected'])
                parsed.extend(diagnostics['sections_identified'])
            failed = any(chunk.status == 'failed' for chunk in row.chunks.all())
            page.append({'id': row.pk, **row.metadata, 'status': row.status, 'diagnostic': row.diagnostic,
                         'analysis_failed': failed, 'analysis_error': next(
                             (chunk.error_code for chunk in row.chunks.all() if chunk.error_code), ''),
                         'references': row.references,
                         'claims': claims[:100], 'claims_total': len(claims),
                         'rejected': rejected[:100], 'rejected_total': len(rejected),
                         'sections_identified': list(dict.fromkeys(parsed)),
                         'document_discovered': True,
                         'document_parsed': any(chunk.text for chunk in row.chunks.all()),
                         'evidence_extracted': len(claims), 'evidence_rejected': len(rejected),
                         'evidence_unresolved': sum(item.get('status') in {'likely', 'manual_review_required', 'conflict'} for item in claims),
                         'evidence_verified': sum(item.get('status') == 'verified' for item in claims)})
    projected_result = {} if stale else _stored_result(report, PROJECTED_RESULT_KEYS + (
        ('unified_evidence',) if admin_diagnostics else ()))
    if not stale and isinstance(projected_result, dict) and projected_result:
        # Source facts remain visible independently of internal assessment status.
        evaluation = _current_evaluation(deal, report, projected_result)
        cited_ids = {str(fact.get('source_id'))
                     for facts in evaluation['opportunity_summary']['project_facts'].values()
                     for fact in facts if fact.get('source_id') is not None}
        cited_ids.update(str(item.get('source_id'))
                         for dimension in evaluation['rejlers_review']['dimensions']
                         for check in dimension['items'] for item in check['evidence']
                         if item.get('source_id') is not None)
        evaluation['source_documents'] = {
            str(source.pk): {
                'name': source.metadata.get('name', ''),
                'folder': source.metadata.get('folder', ''),
                'file_id': source.metadata.get('file_id', ''),
                'provider': source.metadata.get('provider', ''),
            }
            for source in rows if str(source.pk) in cited_ids
            and source.metadata.get('provider') in {'radai', 'sharepoint'}
            and source.metadata.get('file_id')
        }
        # Company evidence is advisory; a library problem never hides the tender analysis.
        try:
            evaluation['capability_evidence'] = capability_evidence(evaluation)
        except Exception:
            logger.exception('Capability evidence could not be prepared for opportunity %s', deal.pk)
            evaluation['capability_evidence'] = {'status': 'unavailable', 'requirements': [], 'counts': {},
                                                 'library': {}, 'note': ''}
        # Per viewer: HR headcounts and commercial limits only for users of those services.
        try:
            evaluation['resource_evidence'] = resource_evidence(evaluation, actor)
        except Exception:
            logger.exception('Resource evidence could not be prepared for opportunity %s', deal.pk)
            evaluation['resource_evidence'] = {'status': 'unavailable', 'requirements': [], 'counts': {}}
        try:
            evaluation['commercial_evidence'] = commercial_evidence(evaluation, actor)
        except Exception:
            logger.exception('Commercial evidence could not be prepared for opportunity %s', deal.pk)
            evaluation['commercial_evidence'] = {'status': 'unavailable', 'terms': [], 'counts': {}}
        projected_result = {**projected_result, 'manager_review': {
            **(projected_result.get('manager_review') or {}),
            'recommendation': evaluation['decision']['recommendation'].lower(),
            'rationale': evaluation['decision']['decision_rationale'],
            'tender_evaluation': evaluation,
        }}
    if not admin_diagnostics and isinstance(projected_result, dict):
        projected_result = {key: value for key, value in projected_result.items()
                            if key not in {'evidence_debug', 'unified_evidence'}}
        review = projected_result.get('manager_review')
        if isinstance(review, dict):
            review = {key: value for key, value in review.items() if key not in {'coverage', 'review_note'}}
            projected_result['manager_review'] = review
        counts = {key: value for key, value in counts.items() if not key.startswith('chunks_')}
    source_gaps = ([{'name': row.metadata.get('name', ''), 'status': row.status,
                     'reason': row.diagnostic or 'processing_incomplete'}
                    for row in rows if row.status in {'partial', 'failed', 'blocked'}]
                   if not stale else [])
    return {**base, 'id': str(report.pk), 'status': 'queued' if stale else report.status,
            'stale': stale, 'updated_at': report.updated_at.isoformat(), 'counts': counts, 'progress': progress,
            'result': projected_result, 'error_code': report.error_code,
            'source_gaps': source_gaps,
            'sources': page, 'next_offset': offset + 25 if offset is not None and not stale and rows.count() > offset + 25 else None}


def _stored_result(report, keys):
    """Read only the named top-level result keys; extraction diagnostics can be very large."""
    if connection.vendor == 'postgresql':
        row = Report.objects.filter(pk=report.pk).values_list(*[f'result__{key}' for key in keys]).first() or ()
        return {key: value for key, value in zip(keys, row) if value is not None}
    stored = Report.objects.values_list('result', flat=True).get(pk=report.pk) or {}
    return {key: stored[key] for key in keys if key in stored}


def _current_evaluation(deal, report, stored):
    """Serve the decision the worker stored; rebuild one stored under older rules."""
    evaluation = ((stored.get('manager_review') or {}).get('tender_evaluation')) or {}
    if evaluation.get('evaluation_version') == EVALUATION_VERSION:
        return dict(evaluation)
    key = 'sales-analysis-evaluation:' + digest((str(report.pk), report.snapshot, EVALUATION_VERSION,
                                                 stored.get('item_counts'), stored.get('deadline_dates')))
    evaluation = cache.get(key)
    if evaluation is None:
        full = Report.objects.values_list('result', flat=True).get(pk=report.pk) or {}
        evaluation = build_tender_evaluation(deal, full)
        cache.set(key, evaluation, 60 * 60 * 24)
    return dict(evaluation)


def due_analysis_ids():
    now = timezone.now()
    return list(Report.objects.filter(status__in=['queued', 'running']).filter(
        Q(lease_until__isnull=True) | Q(lease_until__lt=now)).filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)).order_by('updated_at').values_list('pk', flat=True)[:50])


def _date_supported(value, excerpt):
    if not value:
        return True
    try:
        date = datetime.strptime(value, '%Y-%m-%d')
    except (TypeError, ValueError):
        return False
    normalized = excerpt.lower().replace(',', '').replace('/', '-').replace('.', '-')
    normalized = re.sub(r'(\d)(?:st|nd|rd|th)\b', r'\1', normalized)
    normalized = ' '.join(normalized.split())
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d %B %Y', '%d %b %Y', '%B %d %Y', '%b %d %Y'):
        candidate = date.strftime(fmt).lower()
        if candidate in normalized or candidate.replace(' 0', ' ').lstrip('0') in normalized:
            return True
    return False


def _source_excerpt(excerpt, text):
    if excerpt in text:
        return excerpt
    # PDF/Office text often contains line breaks where the model quotes spaces.
    match = re.search(r'\s+'.join(re.escape(part) for part in excerpt.split()), text)
    return match.group(0) if match and len(match.group(0)) <= 1200 else None


def _verified_claims(proposal, text):
    if not isinstance(proposal, dict) or set(proposal) != {'claims'} or not isinstance(proposal['claims'], list) or len(proposal['claims']) > 16:
        raise ValueError('invalid_output')
    result, rejected = [], 0
    for item in proposal['claims']:
        if (not isinstance(item, dict) or set(item) != {'kind', 'text', 'excerpt', 'date'}
                or item['kind'] not in KINDS
                or not all(isinstance(item[key], str) for key in ('text', 'excerpt', 'date'))
                or not 1 <= len(item['text']) <= 1000 or not 8 <= len(item['excerpt']) <= 1200):
            rejected += 1
            continue
        excerpt = _source_excerpt(item['excerpt'], text)
        if not excerpt or not _date_supported(item['date'], excerpt):
            rejected += 1
            continue
        result.append({**item, 'excerpt': excerpt})
    return result, rejected


def validate_claims(proposal, text):
    result, rejected = _verified_claims(proposal, text)
    if rejected:
        raise ValueError('invalid_evidence')
    return result


def _extract_source(source, deal, actor, *, coverage=None):
    metadata = source.metadata
    if metadata.get('provider') == 'email_attachment':
        intake = visible_email_intakes(actor).get(pk=metadata['intake_id'], opportunity=deal)
        if not module_action_allowed(actor, 'sales_email_intake', 'read'):
            raise PermissionDenied()
        from .evidence.attachment_store import read_attachment
        attachment = intake.source_attachments.get(pk=metadata['attachment_id'])
        stream = read_attachment(attachment)
        try:
            return extract_analysis_chunks(stream, attachment.name, attachment.size, coverage=coverage)
        finally:
            stream.close()
    if metadata['provider'] == 'email_intake':
        intake = visible_email_intakes(actor).get(pk=metadata['intake_id'], opportunity=deal)
        if not module_action_allowed(actor, 'sales_email_intake', 'read'):
            raise PermissionDenied()
        text = f'From: {intake.sender_name} <{intake.sender_email}>\nSubject: {intake.subject}\n\n{intake.body_preview}'
        chunks = [(f'Email part {index // CHUNK_CHARS + 1}', text[index:index + CHUNK_CHARS])
                  for index in range(0, len(text), CHUNK_CHARS)]
        return chunks, 'email_preview_only'
    if not metadata.get('file_id'):
        return [], 'remote_identity_unavailable'
    stream, name = download_workspace_file(deal, actor, metadata['folder'], metadata['file_id'])
    try:
        return extract_analysis_chunks(stream, name, metadata['size'], coverage=coverage)
    finally:
        stream.close()


def refresh_legacy_docx(report, sources, actor):
    """Upgrade only the selected body-only cache entries for the current inventory."""
    recovered = {}
    for source in sources:
        if source.diagnostic != 'document_body_only':
            continue
        coverage = {}
        try:
            parts, diagnostic = _extract_source(source, report.opportunity, actor, coverage=coverage)
        except PermissionDenied:
            raise
        except Exception:
            logger.warning('DOCX extraction refresh failed for analysis source %s', source.pk)
            continue
        if parts:
            recovered[source.pk] = (source.identity, parts, diagnostic, coverage)
    if not recovered:
        return
    with transaction.atomic():
        locked = Report.objects.select_for_update().get(pk=report.pk)
        if locked.dirty or locked.snapshot != report.snapshot or locked.lease_token:
            return
        changed = False
        for source in locked.sources.select_for_update().filter(pk__in=recovered, diagnostic='document_body_only'):
            identity, parts, diagnostic, coverage = recovered[source.pk]
            if source.identity != identity:
                continue
            source.chunks.all().delete()
            Chunk.objects.bulk_create([Chunk(source=source, ordinal=index, location=location,
                                            text=storable_text(text), status='ready')
                                       for index, (location, text) in enumerate(parts)])
            source.diagnostic, source.status = diagnostic, 'partial' if diagnostic else 'ready'
            source.metadata = {**source.metadata, 'extraction_coverage': coverage}
            source.references = document_references('\n'.join(text for _, text in parts))
            source.save(update_fields=['diagnostic', 'status', 'metadata', 'references'])
            changed = True
        if changed:
            result = _compile(locked)
            result['extraction_signature'] = _extraction_signature(locked)
            result['manager_review'] = _manager_review(locked, report.opportunity, result)
            report.status = locked.status = 'partial' if locked.sources.exclude(status='ready').exists() else 'ready'
            locked.result = result
            locked.save(update_fields=['result', 'status', 'updated_at'])


def _compile(report):
    """Cited executive digest over all extracted facts; no invented synthesis."""
    sections = {kind: [] for kind in KINDS}
    item_counts = {kind: 0 for kind in KINDS}
    refs, identical = defaultdict(list), defaultdict(list)
    deadline_dates = set()
    today = timezone.now().astimezone(ZoneInfo('Asia/Dubai')).date().isoformat()
    deadline_order = lambda item: (0 if item['date'] and item['date'] >= today else 1 if item['date'] else 2, item['date'])
    sources = report.sources.order_by('id')
    seen = set()
    source_diagnostics = []
    for source in sources:
        label = {'source_id': source.pk, 'name': source.metadata['name']}
        if source.metadata.get('sha256'):
            identical[source.metadata['sha256']].append(label)
        for ref in source.references:
            refs[ref.upper()].append(label)
        chunks = list(source.chunks.order_by('ordinal'))
        diagnostics = {'source_id': source.pk, 'source_key': source.source_key,
                       'source_name': source.metadata.get('name', 'Unknown source'),
                       'provider': source.metadata.get('provider', 'unknown'), 'document_discovered': True,
                       'document_parsed': bool(chunks) and any(chunk.text for chunk in chunks),
                       'sections_identified': [], 'evidence_extracted': 0, 'evidence_rejected': 0,
                       'evidence_unresolved': 0, 'evidence_verified': 0, 'extracted': [], 'rejected': [],
                       'parse_status': source.status, 'parse_reason': source.diagnostic or '', 'chunks': []}
        for chunk in chunks:
            diagnostics['chunks'].append({'location': chunk.location, 'text': chunk.text})
            parsed = extract_opportunity_evidence(chunk.text, source_id=source.pk,
                                                   source_name=source.metadata.get('name', 'Unknown source'),
                                                   source_location=chunk.location)
            diagnostics['sections_identified'].extend(parsed['sections_identified'])
            diagnostics['rejected'].extend(parsed['rejected'])
            diagnostics['evidence_rejected'] += len(parsed['rejected'])
            for claim in parsed['extracted']:
                claim = {**claim, 'excerpt': claim['excerpt'], 'location': chunk.location,
                         'source_id': source.pk, 'name': source.metadata.get('name', 'Unknown source'),
                         'file_id': source.metadata.get('file_id'), 'folder': source.metadata.get('folder')}
                diagnostics['extracted'].append(claim)
                diagnostics['evidence_extracted'] += 1
                diagnostics['evidence_unresolved'] += 1
                key = digest((claim['kind'], claim['text'], claim.get('date', '')))
                if key in seen:
                    continue
                seen.add(key)
                kind = claim['kind']
                if kind == 'deadline' and claim.get('date'):
                    deadline_dates.add(claim['date'])
                item_counts[kind] += 1
                if len(sections[kind]) < 12 or kind == 'deadline':
                    sections[kind].append(claim)
        diagnostics['sections_identified'] = list(dict.fromkeys(diagnostics['sections_identified']))
        source_diagnostics.append(diagnostics)
    sections['deadline'].sort(key=deadline_order)
    relationships = [{'kind': 'shared_reference', 'reference': key, 'sources': values}
                     for key, values in refs.items() if len(values) > 1]
    relationships.extend({'kind': 'identical_content', 'reference': 'Same file content', 'sources': values}
                         for values in identical.values() if len(values) > 1)
    dates = sorted(deadline_dates)
    # Multiple dates are a review signal, never an assertion that all refer to
    # the same milestone or that the latest document overrides earlier evidence.
    unified_records = []
    for source in sources:
        source_chunks = list(source.chunks.order_by('ordinal').values_list('location', 'text'))
        if source.metadata.get('provider') == 'email_intake':
            text = '\n'.join(value for _, value in source_chunks)
            source_records = email_evidence_records(
                source.metadata.get('name', ''), text, source_id=source.source_key,
                source_name=source.metadata.get('name', ''),
            )
            revision = revision_metadata(source.metadata.get('name', ''), text)
            for record in source_records:
                record['revision'] = revision['revision']
                record['revision_date'] = revision.get('revision_date', '')
            unified_records.extend(source_records)
        elif source.metadata.get('provider') == 'email_attachment':
            intake = visible_email_intakes(report.requested_by).filter(
                pk=source.metadata['intake_id'], opportunity_id=report.opportunity_id).first()
            if intake:
                attachment = intake.source_attachments.filter(pk=source.metadata['attachment_id']).first()
                if attachment:
                    attachment_records = document_evidence_records(
                        attachment.name,
                        [(item.get('location', 'Document text'), item.get('text', ''))
                         for item in attachment.text_chunks if isinstance(item, dict)
                         and isinstance(item.get('text'), str)],
                        source.source_key,
                    )
                    unified_records.extend(attachment_records)
        else:
            document_records = document_evidence_records(
                source.metadata.get('name', ''), source_chunks, source.source_key,
            )
            revision = revision_metadata(
                source.metadata.get('name', ''), '\n'.join(text for _, text in source_chunks),
            )
            for record in document_records:
                record['revision'] = revision['revision']
                record['revision_date'] = revision.get('revision_date', '')
            unified_records.extend(document_records)
    unified_evidence = build_unified_evidence(unified_records)
    return {'sections': {kind: values[:12] for kind, values in sections.items()},
            'item_counts': item_counts,
            'relationships': relationships[:50], 'deadline_dates': dates,
            'unified_evidence': unified_evidence,
            'evidence_debug': source_diagnostics,
            'review_note': 'Rules-based findings and recommendations require management review. Source excerpts support traceability, '
                           'not legal interpretation or approval. Multiple dates may refer to different milestones.'}


def _extraction_signature(report):
    """Identity of everything _compile reads: each source and the state of each chunk."""
    return digest({
        'sources': list(report.sources.order_by('pk').values_list('pk', 'identity', 'status', 'diagnostic')),
        'chunks': list(Chunk.objects.filter(source__report=report).order_by('pk').values_list(
            'pk', 'status', 'attempts', 'error_code')),
    })


def _manager_review(report, deal, compiled):
    """Build a rules-only, source-cited review; never infer an internal go/no-go."""
    evidence = {}
    record_values = {
        'Opportunity reference': deal.deal_code,
        'Opportunity title': deal.deal_name,
        'Client': getattr(deal.client, 'company_name', ''),
        'Opportunity type': deal.opportunity_type,
        'Scope type': deal.scope_type,
        'Service categories': ', '.join(deal.service_categories or []),
        'Estimated value': f'{deal.estimated_value} {deal.currency}'.strip() if deal.estimated_value is not None else '',
        'Submission deadline': str(deal.submission_due_date or ''),
        'Expected award date': str(deal.expected_close_date or ''),
    }
    record_value_count = sum(bool(value) for value in record_values.values())
    for field, value in record_values.items():
        if value:
            evidence_id = f'record:{field.casefold().replace(" ", "_")}'
            evidence[evidence_id] = {'source_id': 'opportunity', 'name': 'Saved Opportunity record',
                                     'location': field, 'text': str(value), 'excerpt': str(value)}
    unified = compiled.get('unified_evidence') or {}
    source_rows = [item for group in compiled.get('evidence_debug', []) for item in group.get('extracted', [])]
    source_claim_count = len(source_rows)
    for index, item in enumerate(source_rows):
        evidence[f"source:{index}"] = {'source_id': item.get('source_id', ''), 'name': item.get('name', ''),
            'location': item.get('location', ''), 'text': item.get('text', ''), 'excerpt': item.get('excerpt', ''),
            'confidence': item.get('confidence', 0), 'status': item.get('status', 'likely')}
    facts = {
        'reference': deal.deal_code, 'title': deal.deal_name, 'opportunity_type': deal.opportunity_type,
        'client': resolved_value(unified, 'organization_name') or resolved_value(unified, 'customer_name'),
        'scope_type': resolved_value(unified, 'scope_type'),
        'service_categories': deal.service_categories or [],
        'estimated_value': resolved_value(unified, 'estimated_value'),
        'currency': resolved_value(unified, 'currency'),
        'submission_due_date': resolved_value(unified, 'due_date'),
        'expected_close_date': resolved_value(unified, 'expected_award_date'),
        'internal_company_information': 'Not provided. Capability inventory, strategic priorities, current resource availability, margin and commercial thresholds are unknown.',
    }
    risks = []
    clarifications = []
    for index, item in enumerate(source_rows):
        if item.get('kind') == 'risk':
            risks.append({'category': 'commercial_exposure', 'risk': item['text'],
                          'decision_impact': 'Source states this risk; assess its relevance before deciding.',
                          'evidence': [evidence[f'source:{index}']]})
        if item.get('kind') == 'clarification':
            clarifications.append({'text': item['text'], 'evidence': [evidence[f'source:{index}']]})
    evaluation = build_tender_evaluation(deal, compiled)
    clarifications = [{
        'text': item['question'], 'field': item.get('field'),
        'reason': item['why_material'],
        'evidence': [{'name': row.get('source_file', ''), 'location': row.get('source_page', ''),
                      'excerpt': row.get('source_text', row.get('excerpt', ''))}
                     for row in item.get('evidence', [])],
    } for item in evaluation['critical_clarifications']]
    return {'status': 'ready', 'recommendation': evaluation['decision']['recommendation'].lower(),
            'rationale': evaluation['decision']['decision_rationale'],
            'rationale_evidence': [],
            'dimensions': [{'dimension': key, 'assessment': 'unknown',
                            'summary': 'Requires internal opportunity information; source text alone cannot establish this.',
                            'evidence': []} for key in REVIEW_DIMENSIONS],
            'business_risks': risks[:12], 'clarifications': clarifications[:12], 'suggested_letter': 'none',
            'tender_evaluation': evaluation,
            'coverage': {'source_claims_considered': source_claim_count,
                         'opportunity_fields_considered': record_value_count, 'sources': report.sources.count()},
            'review_note': 'Rules-only, evidence-backed preliminary review. Internal capability, resources and commercial terms require approval before a recommendation; record the official decision separately.'}

def storable_text(value):
    """Extracted text as PostgreSQL can store it (NUL characters removed)."""
    return str(value or '').replace('\x00', '')


# Longer than the step task's hard time limit (analyze_opportunity_step), so a running step is never
# taken over by a second worker; a lost worker's report is recovered once the lease expires.
ANALYSIS_LEASE = timedelta(minutes=12)


def run_analysis_step(report_id):
    """One durable extraction/provider unit per task; leases recover worker loss."""
    token, now = uuid4(), timezone.now()
    with transaction.atomic():
        # Steps never read the stored result; save() then writes only loaded fields.
        report = Report.objects.select_for_update().defer('result').filter(
            pk=report_id, status__in=['queued', 'running']).first()
        if (not report or (report.lease_until and report.lease_until > now)
                or (report.next_attempt_at and report.next_attempt_at > now)):
            return False
        report.lease_token, report.lease_until, report.status = token, now + ANALYSIS_LEASE, 'running'
        report.save()
    try:
        actor = _actor(report.requested_by_id)
        deal = Deal.objects.get(pk=report.opportunity_id)
        authority(deal, actor)
        available = inventory(deal, actor)
        current = snapshot(deal, actor, available)
        if report.dirty or report.snapshot != current:
            with transaction.atomic():
                locked = Report.objects.select_for_update().defer('result').get(pk=report.pk)
                if locked.lease_token != token:
                    return False
                effective, suppressed = unique_sources(available, locked.suppressed_sources)
                locked.suppressed_sources = suppressed
                keys = {item['key'] for item in effective}
                locked.sources.exclude(source_key__in=keys).delete()
                # Reuse unchanged source/chunk results on later generations.
                for item in effective:
                    row, created = Source.objects.get_or_create(report=locked, source_key=item['key'], defaults={
                        'identity': item['identity'], 'metadata': item['metadata']})
                    if not created and row.identity != item['identity']:
                        row.chunks.all().delete()
                        row.identity, row.metadata, row.status, row.diagnostic, row.references = item['identity'], item['metadata'], 'queued', '', []
                        row.save()
                _collapse_existing_duplicates(locked)
                effective, _ = unique_sources(available, locked.suppressed_sources)
                # Rule changes invalidate extracted claims for identical files.
                old_provider = locked.provider_identity
                provider = digest(('rules-only-evidence-v2', VERSION))
                if old_provider and old_provider != provider:
                    locked.sources.all().delete()
                    Source.objects.bulk_create([Source(report=locked, source_key=item['key'], identity=item['identity'], metadata=item['metadata']) for item in effective])
                else:
                    Chunk.objects.filter(source__report=locked, status='failed').update(
                        status='queued', attempts=0, error_code='')
                locked.snapshot, locked.dirty, locked.result, locked.provider_identity = current, False, {}, provider
                locked.save()
            report.refresh_from_db()
        source = report.sources.filter(status='queued').order_by('id').first()
        chunk = None
        final = None
        if source:
            try:
                extraction_coverage = {}
                parts, diagnostic = _extract_source(source, deal, actor, coverage=extraction_coverage)
                extracted = (parts, diagnostic)
            except PermissionDenied:
                raise
            except Exception:
                extraction_coverage = {}
                extracted = ([], 'source_unavailable_or_invalid')
        else:
            chunk = Chunk.objects.filter(source__report=report, status='queued').select_related('source').order_by('id').first()
            if chunk:
                claims = []
                chunk_error = ''
            else:
                signature = _extraction_signature(report)
                stored = Report.objects.values_list('result', flat=True).get(pk=report.pk) or {}
                if stored.get('extraction_signature') == signature and 'evidence_debug' in stored:
                    # Nothing was read or re-read since the last compile: refresh
                    # only the decision from the stored extraction.
                    final = {key: value for key, value in stored.items() if key != 'manager_review'}
                else:
                    final = _compile(report)
                    final['extraction_signature'] = signature
                del stored
                final['manager_review'] = _manager_review(report, deal, final)
        # Nothing generated with stale access/content/configuration is published.
        actor = _actor(report.requested_by_id)
        deal = Deal.objects.get(pk=report.opportunity_id)
        authority(deal, actor)
        latest = snapshot(deal, actor, inventory(deal, actor))
        with transaction.atomic():
            locked = Report.objects.select_for_update().defer('result').get(pk=report.pk)
            if locked.lease_token != token:
                return False
            if locked.dirty or latest != report.snapshot:
                locked.dirty, locked.status, locked.result = True, 'queued', {}
            elif source:
                parts, diagnostic = extracted
                # PostgreSQL text cannot hold NUL; some PDFs extract with it, which failed the whole report.
                parts = [(location, storable_text(text)) for location, text in parts]
                duplicate = _duplicate_source(source, parts, diagnostic)
                if duplicate:
                    locked.suppressed_sources[source.source_key] = {
                        'identity': source.identity, 'representative': duplicate.source_key,
                        'representative_identity': duplicate.identity,
                    }
                    source.delete()
                else:
                    source.chunks.all().delete()
                    Chunk.objects.bulk_create([Chunk(source=source, ordinal=index, location=location, text=text)
                                              for index, (location, text) in enumerate(parts)])
                    source.status = 'extracted' if parts else 'failed'
                    source.diagnostic = diagnostic
                    source.metadata = {**source.metadata, 'extraction_coverage': extraction_coverage}
                    source.references = document_references('\n'.join(text for _, text in parts))
                    source.save()
                locked.status = 'queued'
            elif chunk:
                chunk.claims, chunk.error_code = claims, chunk_error
                chunk.attempts += 1
                chunk.status = 'ready' if not chunk_error else 'failed' if chunk.attempts >= 3 else 'queued'
                chunk.save()
                remaining = chunk.source.chunks.exclude(status__in=['ready', 'failed']).exists()
                if not remaining:
                    chunk.source.status = 'partial' if chunk.source.diagnostic or chunk.source.chunks.exclude(error_code='').exists() else 'ready'
                    chunk.source.save(update_fields=['status'])
                locked.status = 'queued'
                locked.error_code = chunk_error
            else:
                locked.result = final
                locked.status = 'partial' if locked.sources.exclude(status='ready').exists() else 'ready'
                has_readable = Chunk.objects.filter(source__report=locked, status='ready').exists()
                locked.error_code = '' if has_readable or not locked.sources.exists() else 'no_readable_sources'
                if locked.error_code:
                    locked.status = 'failed'
            locked.lease_token = locked.lease_until = None
            locked.next_attempt_at = timezone.now() + timedelta(seconds=20 if chunk and chunk_error else 0)
            locked.save()
        return True
    except Exception as error:
        code = 'access_changed' if isinstance(error, PermissionDenied) else 'analysis_unavailable'
        if code == 'analysis_unavailable':  # previously silent; ids only, no document text
            logger.exception('Opportunity analysis step failed for report %s', report.pk)
        Report.objects.filter(pk=report.pk, lease_token=token).update(
            status='blocked' if code == 'access_changed' else 'failed', error_code=code,
            result={}, lease_token=None, lease_until=None, updated_at=timezone.now())
        return False
