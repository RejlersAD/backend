"""Actor-scoped source selection and versioned local proposal operations."""
from __future__ import annotations

import hashlib
import json
from uuid import UUID

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.rbac.action_policy import module_action_allowed
from .analysis_models import OpportunityAnalysis as Report
from .bid_preparation import require_editable, visible_deals
from .models import (
    Deal, OpportunityProposalSourceSelection, Quote, QuoteTechnicalProposalVersion,
)
from .opportunity_workspace import require_access
from .proposal_composer import analysis_requirements, compose_technical_proposal
from .proposal_workspace import _validate_content
from .tender_requirements import proposal_source_coverage_is_complete
from .workflow import _audit


def _actor(actor):
    if not actor or not actor.is_active:
        raise PermissionDenied('An active Sales identity is required.')
    return actor


def _deal(actor, deal_id, *, write=False):
    deal = Deal.objects.filter(
        pk=deal_id, pk__in=visible_deals(_actor(actor)),
    ).select_related('client').first()
    if deal is None:
        raise ValidationError({'opportunity': 'This opportunity is unavailable.'})
    require_access(actor, deal, *(['update'] if write else []))
    return deal


def _quote(actor, quote_id, *, write=False, lock=False):
    actions = ('read', 'update') if write else ('read',)
    if not all(module_action_allowed(actor, 'sales_proposals', action) for action in actions):
        raise PermissionDenied('You do not have access to this proposal action.')
    query = Quote.objects.filter(
        pk=quote_id, deal__in=visible_deals(_actor(actor)),
    ).select_related('deal__client', 'client')
    if lock:
        query = query.select_for_update(of=('self',))
    quote = query.first()
    if quote is None:
        raise ValidationError({'proposal': 'This proposal is unavailable.'})
    require_access(actor, quote.deal, *(['update'] if write else []))
    if quote.client_id != quote.deal.client_id:
        raise ValidationError({'proposal': 'The proposal client no longer matches its opportunity.'})
    if write:
        require_editable(quote)
    return quote


def _digest(content):
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _report(deal, actor):
    report = Report.objects.filter(opportunity=deal, requested_by=actor).first()
    if report is None:
        raise ValidationError({'analysis': 'Start and complete document analysis before selecting sources.'})
    if report.dirty:
        raise ValidationError({'analysis': 'Refresh it before proposal generation.'})
    from .opportunity_analysis import inventory, snapshot
    if report.snapshot != snapshot(deal, actor, inventory(deal, actor)):
        raise ValidationError({'analysis': 'The source inventory changed. Refresh analysis before proposal generation.'})
    return report


def source_registry(actor, deal_id, query):
    deal = _deal(actor, deal_id)
    if set(query) - {'offset', 'page_size'}:
        raise ValidationError({'detail': 'Only offset and page_size are supported.'})
    try:
        offset = int(query.get('offset', 0))
        page_size = int(query.get('page_size', 50))
    except (TypeError, ValueError):
        raise ValidationError({'page_size': 'Use integer pagination values.'})
    if offset < 0 or not 1 <= page_size <= 200:
        raise ValidationError({'page_size': 'Select between 1 and 200 rows per page.'})
    report = _report(deal, actor)
    selection = OpportunityProposalSourceSelection.objects.filter(
        opportunity=deal, actor=actor,
    ).first()
    selected = set(selection.source_keys if selection else [])
    sources = report.sources.order_by('id')
    rows = []
    for source in sources[offset:offset + page_size]:
        chunks = source.chunks.values_list('status', flat=True)
        rows.append({
            'key': source.source_key,
            'id': str(source.pk),
            'name': source.metadata.get('name', ''),
            'path': source.metadata.get('source_path') or source.metadata.get('name', ''),
            'folder': source.metadata.get('folder', ''),
            'file_id': source.metadata.get('file_id', ''),
            'provider': source.metadata.get('provider', ''),
            'version': source.metadata.get('version'),
            'sha256': source.metadata.get('sha256', ''),
            'status': source.status,
            'diagnostic': source.diagnostic,
            'chunks_total': len(chunks),
            'chunks_ready': sum(value == 'ready' for value in chunks),
            'selected': source.source_key in selected,
        })
    return {
        'opportunity_id': str(deal.pk),
        'report_status': report.status,
        'snapshot': report.snapshot,
        'total': sources.count(),
        'offset': offset,
        'page_size': page_size,
        'next_offset': offset + page_size if offset + page_size < sources.count() else None,
        'selected_source_keys': sorted(selected),
        'sources': rows,
    }


# Large tender packages exceed 500 files; the frontend mirrors this (MAX_SELECTED_SOURCES).
MAX_SELECTED_SOURCES = 2000


@transaction.atomic
def save_source_selection(actor, deal_id, payload):
    if not isinstance(payload, dict) or set(payload) != {'source_keys'}:
        raise ValidationError({'source_keys': 'Provide only the selected source_keys list.'})
    values = payload.get('source_keys')
    if not isinstance(values, list) or not values or len(values) > MAX_SELECTED_SOURCES:
        raise ValidationError({'source_keys': f'Select between 1 and {MAX_SELECTED_SOURCES} current sources.'})
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValidationError({'source_keys': 'Every source key must be a string.'})
    values = list(dict.fromkeys(values))
    deal = _deal(actor, deal_id, write=True)
    report = _report(deal, actor)
    available = set(report.sources.values_list('source_key', flat=True))
    missing = sorted(set(values) - available)
    if missing:
        raise ValidationError({'source_keys': f'Select only current registry sources; unknown: {missing}'})
    selection, _ = OpportunityProposalSourceSelection.objects.update_or_create(
        opportunity=deal, actor=actor,
        defaults={'source_keys': values, 'expected_snapshot': report.snapshot},
    )
    return {
        'source_keys': selection.source_keys,
        'snapshot': report.snapshot,
        'selected_count': len(selection.source_keys),
    }


AUTO_SELECTED_FOLDERS = ('tender', 'correspondence')


def carry_selection(selection, report):
    """Bring a saved document selection up to a newer, complete analysis (no manual re-save).

    A selected file's new version replaces it; a removed file drops out; company evidence enclosed
    in a proposal section, and files uploaded to Tender or Correspondence after the selection was
    saved, are added. Files the user left unselected stay unselected. Returns True when the
    selection matches the analysis.
    """
    if selection is None or selection.expected_snapshot == report.snapshot:
        return selection is not None
    from .models import OpportunityWorkspaceUpload
    from .proposal_evidence import EVIDENCE_PREFIX

    available = {source.source_key: source.metadata or {} for source in report.sources.all()}
    # Files that cannot be (fully) read would block generation, so they are never added automatically.
    unusable = set(report.sources.filter(status__in=('failed', 'partial')).values_list('source_key', flat=True))
    upload_ids = {key[len('upload:'):] for key in [*selection.source_keys, *available] if key.startswith('upload:')}
    uploads = {str(row.pk): row for row in OpportunityWorkspaceUpload.objects.filter(pk__in=upload_ids)
               .select_related('document')}
    carried = []
    for key in selection.source_keys:
        if key not in available and key.startswith('upload:'):
            row = uploads.get(key[len('upload:'):])
            head = row.document.head_upload_id if row is not None and row.document_id else None
            key = f'upload:{head}' if head else key
        if key in available and key not in carried:
            carried.append(key)
    for key, metadata in available.items():
        row = uploads.get(key[len('upload:'):]) if key.startswith('upload:') else None
        if row is None or key in carried or key in unusable:
            continue
        evidence = str(metadata.get('source_path') or '').startswith(EVIDENCE_PREFIX)
        new_upload = (metadata.get('folder') in AUTO_SELECTED_FOLDERS and row.version_number == 1
                      and row.created_at > selection.updated_at)
        if evidence or new_upload:
            carried.append(key)
    if not carried:
        return False
    selection.source_keys = carried
    selection.expected_snapshot = report.snapshot
    selection.save(update_fields=['source_keys', 'expected_snapshot', 'updated_at'])
    return True


import re as _re

# Tender bulletins and the package terms of reference govern the bid. A partly read copy (a .docx
# read body-only, a PDF with a few image-only pages) still carries the governing text, whereas
# leaving it out silently drops a bulletin's precedence or a whole scope package (Q-102142 V26).
_BULLETIN_PATH = _re.compile(r'(?:^|/)\d*_?TBs?/|(?:^|/)TB-?\d+/|tender bulletin', _re.I)
_PACKAGE_MAIN = _re.compile(r'(?:^|/)\d{1,2}\s*\.\s*SOW\s*[-–]\s*P\d{4,6}[A-Z]?/(?:[^/]*\b(?:tor|sow|scope of work|'
                            r'terms of reference)\b[^/]*|[^/]*-0601\b[^/]*)$', _re.I)
_DOCUMENT_SUFFIX = ('.pdf', '.docx', '.doc')


def governing_partial_sources(report, selected_keys):
    """Partly read bulletins and package TOR/SOW files the selection could not include.

    Returns [{'source_key', 'path', 'diagnostic', 'pages_failed'}], one per distinct file content.
    Files that were never readable, other folders and other formats are not added.
    """
    selected = set(selected_keys)
    known = {(row.metadata or {}).get('sha256') for row in report.sources.filter(source_key__in=selected)}
    rows = []
    for row in report.sources.filter(status='partial').exclude(source_key__in=selected).order_by('pk'):
        metadata = row.metadata or {}
        rows.append({'source_key': row.source_key, 'folder': metadata.get('folder'), 'sha256': metadata.get('sha256'),
                     'path': str(metadata.get('source_path') or metadata.get('name') or ''),
                     'diagnostic': row.diagnostic or '', 'has_text': row.chunks.exclude(text='').exists(),
                     'pages_failed': list((metadata.get('extraction_coverage') or {}).get('pages_failed') or [])})
    return select_governing_partial(rows, known)


def select_governing_partial(rows, known_sha256=()):
    """The rows (partly read, unselected sources) that govern the bid, one per distinct content."""
    known, added = set(known_sha256), []
    for row in rows:
        path = row['path'].replace('\\', '/')
        if (row.get('folder') not in (None, '', 'tender') or not path.lower().endswith(_DOCUMENT_SUFFIX)
                or not (_BULLETIN_PATH.search(path) or _PACKAGE_MAIN.search(path)) or not row.get('has_text')):
            continue
        sha = row.get('sha256')
        if sha and sha in known:
            continue
        known.add(sha)
        added.append({'source_key': row['source_key'], 'path': path, 'diagnostic': row.get('diagnostic') or '',
                      'pages_failed': list(row.get('pages_failed') or [])})
    return added


def selected_source_projection(actor, deal_id):
    deal = _deal(actor, deal_id)
    report = _report(deal, actor)
    selection = OpportunityProposalSourceSelection.objects.filter(
        opportunity=deal, actor=actor,
    ).first()
    carry_selection(selection, report)
    stale = bool(selection and selection.expected_snapshot != report.snapshot)
    return {
        'source_keys': selection.source_keys if selection else [],
        'snapshot': report.snapshot,
        'stale': stale,
    }


def _selected_matrix(quote, actor):
    selection = OpportunityProposalSourceSelection.objects.filter(
        opportunity=quote.deal, actor=actor,
    ).first()
    if selection is None or not selection.source_keys:
        raise ValidationError({'sources': 'Select current proposal source files before generation.'})
    report = _report(quote.deal, actor)
    if not carry_selection(selection, report):
        raise ValidationError({'sources': 'The selected source snapshot changed. Review the selection again.'})
    source_rows = list(report.sources.filter(source_key__in=selection.source_keys))
    found = {row.source_key for row in source_rows}
    if found != set(selection.source_keys):
        raise ValidationError({'sources': 'One or more selected files are no longer current.'})
    failed = [row.source_key for row in source_rows if row.status not in {'ready', 'extracted'}]
    if failed:
        raise ValidationError({'sources': f'Every selected file must be fully processed: {failed}'})
    matrix = analysis_requirements(quote.deal, actor, source_keys=selection.source_keys)
    coverage = matrix.get('coverage') or {}
    primary = any(
        str(row.metadata.get('folder') or '').casefold() == 'tender'
        and str((row.metadata.get('name') or '')).casefold().find('request for tender') >= 0
        for row in source_rows
    ) or any(item.get('source_type') in {'RFT', 'SOW', 'Specification'} for item in matrix.get('requirements') or [])
    source_coverage = {
        'files_selected': len(source_rows),
        'files_processed': sum(row.status in {'ready', 'extracted'} for row in source_rows),
        'files_failed': sum(row.status == 'failed' for row in source_rows),
        'files_unreadable': sum(row.diagnostic in {'no_readable_text', 'unsupported', 'source_too_large'} for row in source_rows),
        'files_partial': sum(row.status == 'partial' for row in source_rows),
        'mandatory_documents_processed': primary,
        'critical_file_failures': sum(row.status == 'failed' for row in source_rows),
        'source_selection_complete': found == set(selection.source_keys),
        'readable_primary_technical_source': primary,
    }
    matrix['coverage'] = {**coverage, 'proposal_sources': source_coverage}
    matrix['snapshot'] = report.snapshot
    matrix['selected_source_keys'] = selection.source_keys
    matrix['builder_mode'] = 'folder_pipeline'
    from .opportunity_workspace import download_workspace_file
    from .technical_proposal_folder import read_office_source
    by_id = {str(source['source_id']): source for source in matrix.get('all_sources') or []}
    for row in source_rows:
        source = by_id.get(str(row.pk))
        if not source:
            continue
        try:
            stream, filename = download_workspace_file(
                quote.deal, actor, row.metadata.get('folder'), row.metadata.get('file_id'),
            )
            try:
                source.update(read_office_source(stream, filename))
            finally:
                stream.close()
        except ImportError as error:
            source['extraction_error'] = f'optional_reader_missing:{error.name}'
        except Exception:
            source['extraction_error'] = 'source_extraction_failed'
    matrix['document_registry'] = [{
        'key': row.source_key,
        'id': str(row.pk),
        'name': row.metadata.get('name', ''),
        'folder': row.metadata.get('folder', ''),
        'version': row.metadata.get('version'),
        'sha256': row.metadata.get('sha256', ''),
        'source_path': row.metadata.get('source_path') or row.metadata.get('name', ''),
    } for row in source_rows]
    if not proposal_source_coverage_is_complete(source_coverage) or not primary:
        raise ValidationError({'sources': 'Proposal generation requires complete mandatory source coverage.'})
    return matrix


def _signing_switched(content):
    signing = (content or {}).get('signing') or {}
    if not signing.get('by'):
        return None
    from django.contrib.auth import get_user_model

    person = get_user_model().objects.filter(pk=signing['by']).first()
    name = (person.get_full_name() or person.get_username()) if person else 'a former user'
    return {'by': name, 'at': signing.get('at')}


def _serialize_version(row, *, history=False):
    from .proposal_engine_service import signing_placed, version_config, with_generated_pages, with_resolved_dates
    from .proposal_evidence import evidence_section_keys, replacing_section_keys
    cfg = version_config(row.content)
    value = {
        'id': str(row.pk),
        'version': row.version,
        'content': row.content if history else with_resolved_dates(with_generated_pages(row.content, row.version)),
        # Sections that accept uploaded documents (evidence sections, and Specific HSE Requirements).
        'evidence_sections': evidence_section_keys(cfg),
        'evidence_replaces': replacing_section_keys(cfg),
        # Sections whose headings use the template's numbered Heading styles (shown as printed when editing).
        'numbered_sections': [section['key'] for section in cfg.get('sections') or [] if section.get('numbered_headings')],
        'content_sha256': row.content_sha256,
        # Signature and company stamp switch (OFF unless a person switched it ON), and who/when.
        'signing_place': signing_placed(row.content),
        'signing_switched': _signing_switched(row.content),
        'created_at': row.created_at.isoformat(),
        'reason': row.reason,
    }
    if history:
        value.pop('content')
    elif (row.content.get('requirement_coverage') or {}).get('schema') == 'tender_intelligence_v1':
        # The full, immutable audit remains available through the existing artifact route.
        value['content'] = {**value['content'], 'requirement_normalization': {
            'extraction': row.content['requirement_normalization']['extraction'],
            'artifact': 'tender-intelligence',
        }}
    return value


def workspace(actor, quote_id):
    quote = _quote(actor, quote_id)
    rows = quote.technical_proposal_versions.order_by('-version', '-created_at')
    latest = rows.first()
    from .proposal_engine_service import engine_enabled
    return {
        'quote_id': str(quote.pk),
        'builder': 'standard' if engine_enabled() else 'legacy',
        'current': _serialize_version(latest) if latest else None,
        'history': [_serialize_version(row, history=True) for row in rows[:25]],
    }


@transaction.atomic
def generate_workspace(actor, quote_id, payload):
    if payload not in ({}, None):
        raise ValidationError({'detail': 'Generate the proposal from the explicit saved source selection.'})
    quote = _quote(actor, quote_id, write=True, lock=True)
    matrix = _selected_matrix(quote, actor)
    content = compose_technical_proposal(quote, actor, matrix)
    next_version = (
        QuoteTechnicalProposalVersion.objects.filter(quote=quote)
        .aggregate(value=Max('version'))['value'] or 0
    ) + 1
    content['revision'] = next_version
    row = QuoteTechnicalProposalVersion.objects.create(
        quote=quote, version=next_version, content=content,
        content_sha256=_digest(content), created_by=actor,
        reason='deterministic generation',
    )
    _audit(
        quote.deal, actor, 'technical_proposal_workspace_generated',
        data={'quote_id': str(quote.pk), 'workspace_version': next_version},
    )
    return _serialize_version(row)


@transaction.atomic
def save_workspace(actor, quote_id, payload, *, section_review=False):
    if not isinstance(payload, dict) or set(payload) != {'expected_version', 'content', 'reason'}:
        raise ValidationError({'content': 'Provide expected_version, content and reason.'})
    quote = _quote(actor, quote_id, write=True, lock=True)
    latest = quote.technical_proposal_versions.order_by('-version').first()
    if (latest and (latest.content.get('build_meta') or {}).get('rft_structure') and not section_review):
        raise ValidationError({'content': 'Use the section edit or review action on a rendered RFT-driven proposal.'})
    if (latest is None and isinstance(payload.get('content'), dict)
            and isinstance(payload['content'].get('build_meta'), dict)
            and payload['content']['build_meta'].get('rft_structure')):
        raise ValidationError({'content': 'Generate a source-backed workspace first.'})
    current_version = latest.version if latest else 0
    if payload.get('expected_version') != current_version:
        raise ValidationError({'expected_version': 'The proposal workspace changed. Refresh before saving.'})
    reason = payload.get('reason')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValidationError({'reason': 'Provide a review reason of at most 500 characters.'})
    content = _validate_content(payload.get('content'), prior=latest.content if latest else None,
                                section_review=section_review)
    next_version = current_version + 1
    content['revision'] = next_version
    row = QuoteTechnicalProposalVersion.objects.create(
        quote=quote, version=next_version, content=content,
        content_sha256=_digest(content), created_by=actor, reason=reason.strip(),
    )
    _audit(
        quote.deal, actor, 'technical_proposal_workspace_saved',
        reason=reason.strip(),
        data={'quote_id': str(quote.pk), 'workspace_version': next_version},
    )
    return _serialize_version(row)


@transaction.atomic
def review_workspace(actor, quote_id, payload):
    fields = {
        'expected_version', 'section_key', 'approved', 'reason',
    }
    if not isinstance(payload, dict) or not fields <= set(payload) <= fields | {'compliance_matrix', 'requirement_reviews'}:
        raise ValidationError({
            'detail': 'Provide expected_version, section_key, approved, reason and compliance_matrix.',
        })
    quote = _quote(actor, quote_id, write=True, lock=True)
    latest = quote.technical_proposal_versions.order_by('-version').first()
    if latest is None:
        raise ValidationError({'workspace': 'Generate the proposal workspace before review.'})
    content = latest.content
    section_key = payload.get('section_key')
    sections = {item['key']: item for item in content.get('sections') or []}
    if section_key not in sections:
        raise ValidationError({'section_key': 'Choose an existing proposal section.'})
    if type(payload.get('approved')) is not bool:
        raise ValidationError({'approved': 'Approval must be true or false.'})
    modified = json.loads(json.dumps(content))
    modified_section = next(item for item in modified['sections'] if item['key'] == section_key)
    modified_section['approved'] = payload['approved']
    modified_section['status'] = 'approved' if payload['approved'] else 'draft'
    decisions = payload.get('requirement_reviews', [])
    if (content.get('requirement_coverage') or {}).get('schema') == 'tender_intelligence_v1':
        from uuid import uuid4

        from .tender_requirement_intelligence import update_matrix, valid_review

        if not isinstance(decisions, list) or len(decisions) > 100:
            raise ValidationError({'requirement_reviews': 'Provide up to 100 requirement decisions.'})
        modified_section['requirement_review_basis'] = (
            modified_section.get('requirement_review_basis') or str(uuid4())) if payload['approved'] else None
        if decisions and not payload['approved']:
            modified_section['requirement_review_basis'] = (
                None if sections[section_key].get('approved') else sections[section_key].get('requirement_review_basis')
            ) or str(uuid4())
        traceability = {row['requirement_id']: row.get('sections') or []
                        for row in content['traceability_matrix'] if row.get('result') == 'mapped'}
        requirements = {row['id']: row for row in content['requirement_matrix']}
        prior = {row['requirement_id']: row for row in content['compliance_matrix']}
        seen = set()
        for decision in decisions:
            if not isinstance(decision, dict) or set(decision) != {'requirement_id', 'disposition', 'basis', 'note'} or (
                any(not isinstance(value, str) for value in decision.values())
            ):
                raise ValidationError({'requirement_reviews': 'Provide a requirement ID, disposition, basis and note.'})
            rid = decision['requirement_id']
            note = decision['note'].strip()
            if rid in seen or rid not in requirements or not note or len(note) > 500 or len(decision['basis']) > 200:
                raise ValidationError({'requirement_reviews': 'Use a unique current requirement and a note of up to 500 characters.'})
            seen.add(rid)
            review = {**decision, 'note': note, 'reviewer_id': str(actor.pk), 'section_key': section_key,
                      'section_basis': modified_section['requirement_review_basis']}
            if not payload['approved']:
                if (review['disposition'] != 'confirmed_gap' or review['basis'] != rid
                        or modified_section.get('kind') != 'authored' or not prior[rid].get('can_confirm_gap')):
                    raise ValidationError({'requirement_reviews': 'Only a missing technical response can be confirmed on return.'})
            elif not valid_review(requirements[rid], review, {section_key: modified_section}):
                raise ValidationError({'requirement_reviews': 'Choose a supported disposition and evidence in this section.'})
            prior[rid] = {**prior[rid], 'review': review}
        update_matrix(modified, traceability, prior.values())
    elif decisions:
        raise ValidationError({'requirement_reviews': 'Generate a tender intelligence revision before reviewing requirements.'})
    else:
        modified['compliance_matrix'] = payload.get('compliance_matrix')
    return save_workspace(actor, quote_id, {
        'expected_version': payload.get('expected_version'),
        'content': modified,
        'reason': payload.get('reason'),
    }, section_review=True)


@transaction.atomic
def regenerate_section(actor, quote_id, section_key, payload):
    if not isinstance(payload, dict) or set(payload) != {'expected_version', 'reason'}:
        raise ValidationError({'detail': 'Provide expected_version and reason.'})
    latest = QuoteTechnicalProposalVersion.objects.filter(quote_id=quote_id).order_by('-version').first()
    if latest is None:
        raise ValidationError({'workspace': 'Generate the proposal workspace before regeneration.'})
    quote = _quote(actor, quote_id, write=True, lock=True)
    if section_key not in {item.get('key') for item in latest.content.get('sections') or []}:
        raise ValidationError({'section_key': 'Choose an existing proposal section.'})
    generated = compose_technical_proposal(quote, actor, _selected_matrix(quote, actor))
    replacement = next(item for item in generated['sections'] if item['key'] == section_key)
    content = json.loads(json.dumps(latest.content))
    prior_section = next(item for item in content['sections'] if item.get('key') == section_key)
    prior_paragraphs = {}
    for paragraph in prior_section.get('paragraphs') or []:
        for requirement_id in paragraph.get('requirement_ids') or []:
            prior_paragraphs.setdefault(requirement_id, paragraph)
    item_by_id = {item.get('id'): item for item in replacement.get('items') or []}
    for paragraph in replacement.get('paragraphs') or []:
        requirement_id = next(iter(paragraph.get('requirement_ids') or []), None)
        prior = prior_paragraphs.get(requirement_id)
        old_id = paragraph.get('id')
        if prior:
            paragraph['id'] = prior.get('id')
            paragraph['evidence_ids'] = list(prior.get('evidence_ids') or [])
        if old_id in item_by_id:
            item_by_id[old_id]['id'] = paragraph.get('id')
    content['sections'] = [
        replacement if item.get('key') == section_key else item for item in content['sections']
    ]
    replacement['approved'] = False
    replacement['status'] = 'draft'
    return save_workspace(actor, quote_id, {
        'expected_version': payload.get('expected_version'),
        'content': content,
        'reason': payload.get('reason'),
    })


def artifact(actor, quote_id, artifact_name, requested_version):
    if artifact_name not in {
        'proposal', 'registry', 'requirements', 'coverage', 'compliance',
        'traceability', 'preview', 'history', 'build-report', 'inventory', 'review-summary', 'tender-intelligence',
        'engineering-commitments', 'evidence-assembly',
    }:
        raise ValidationError({'artifact': 'Choose a supported proposal artifact.'})
    if artifact_name == 'review-summary':
        # Always the current state: the latest version and a live check of the proposal folder.
        from .proposal_review_summary import review_summary

        return review_summary(actor, quote_id)
    quote = _quote(actor, quote_id)
    rows = quote.technical_proposal_versions.order_by('-version')
    if requested_version is not None:
        try:
            requested_version = int(requested_version)
        except (TypeError, ValueError):
            raise ValidationError({'version': 'Use an integer workspace version.'})
        row = rows.filter(version=requested_version).first()
    else:
        row = rows.first()
    if row is None:
        raise ValidationError({'version': 'The requested proposal workspace version was not found.'})
    content = row.content
    build_meta = content.get('build_meta') or {}
    evidence_pages = build_meta.get('evidence_pages') or {}
    excluded_evidence = build_meta.get('excluded_evidence') or {}
    mapping = {
        'proposal': content,
        'registry': content.get('document_registry') or [],
        'requirements': content.get('requirement_matrix') or [],
        'coverage': content.get('requirement_coverage') or {},
        'engineering-commitments': content.get('engineering_commitments') or {},
        'evidence-assembly': [{'section': section['key'], 'title': section['title'],
                               'documents': [{**entry, 'pdf_pages': evidence_pages.get(entry['id']),
                                              'exclusion_reason': excluded_evidence.get(entry['id'])}
                                             for entry in section.get('attachments') or []]}
                              for section in content.get('sections') or []],
        'tender-intelligence': {'coverage': content.get('requirement_coverage') or {},
                                'candidate_audit': content.get('requirement_normalization') or {},
                                'requirements': content.get('requirement_matrix') or [],
                                'compliance': content.get('compliance_matrix') or [],
                                'amendments': content.get('amendments') or []},
        'compliance': content.get('compliance_matrix') or [],
        'traceability': content.get('traceability_matrix') or [],
        'build-report': content.get('build_findings') or [],
        'inventory': content.get('build_inventory') or [],
        'history': [_serialize_version(item, history=True) for item in rows[:100]],
    }
    if artifact_name == 'preview':
        mapping['preview'] = {
            'title': content.get('title'),
            'metadata': {
                key: content.get(key) for key in (
                    'client_name', 'opportunity_title', 'opportunity_reference',
                    'proposal_number', 'revision', 'issue_date',
                )
            },
            'sections': content.get('sections') or [],
            'publication_validation': content.get('publication_validation') or {},
        }
    return mapping[artifact_name]


def publication_status(actor, quote_id):
    quote = _quote(actor, quote_id)
    latest = quote.technical_proposal_versions.order_by('-version').first()
    if latest is None:
        return {'exists': False, 'ready': True, 'blockers': []}
    validation = dict(_validate_content(latest.content).get('publication_validation') or {})
    # The Technical Proposal folder is checked live (DEC-TP-001): no price in the unpriced
    # Schedule of Fees and no other bid's identification anywhere in the package.
    from .proposal_folder_update import folder_blockers

    live = folder_blockers(actor, quote)
    # Planning can change after a build: its duration and start date are checked again (DEC-TP-002).
    from .proposal_quality import live_blockers

    live += live_blockers(actor, quote, latest)
    meta = latest.content.get('build_meta') or {}
    rft = ((meta.get('facts') or {}).get('rft_number') or {}).get('value')
    from .proposal_engine_service import config

    if meta.get('tender_basis'):
        from .planning_setup import bid_plan_blockers

        live += bid_plan_blockers(quote, actor, latest.content)
    elif rft in (config().get('required_package_counts') or {}):
        live.append('tender_package_basis_regeneration_required')
    if (latest.content.get('build_meta') or {}).get('rft_structure'):
        from .proposal_evidence import pinned_evidence

        if (latest.content.get('requirement_coverage') or {}).get('schema') != 'tender_intelligence_v1':
            live.append('tender_intelligence_review_required')
        try:
            pinned_evidence(quote.deal, latest.content['sections'])
        except ValidationError:
            live.append('proposal_evidence_unavailable')
    if live:
        validation['blockers'] = list(validation.get('blockers') or []) + live
        validation['ready'] = False
    return {'exists': True, **validation, 'version': latest.version}
