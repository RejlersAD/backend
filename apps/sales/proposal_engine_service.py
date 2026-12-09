"""Technical proposal generation (DEC-TP-001) inside the Sales proposal workspace.

One proposal (Quote) has numbered versions (V1, V2, …). Each version is written from the selected
tender documents in the Rejlers standard and produces ONE deliverable: a PDF stored as the next
version of "<Q-ref> Technical Proposal.pdf" in the opportunity's Proposal folder and attached to
the proposal's review canvas. The Word file is kept privately and produced only on request.

Flow: request_build (durable job) → worker drafts sections from cited tender excerpts →
renders the PDF → stores and binds it → records an immutable workspace version for review.
Permissions are the existing proposal and workspace checks, re-evaluated in the worker.
"""
from __future__ import annotations

import hashlib
import logging
import re
import shutil
import tempfile
import uuid
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from .models import OpportunityProposalSourceSelection, ProposalBuildJob, QuoteTechnicalProposalVersion
from .proposal_quality import QUALITY_CODES, connected_planning, quality_findings

logger = logging.getLogger(__name__)

TEMPLATE_VERSION = 'rejlers_authored_v1'
LEASE_SECONDS = 1800
MAX_ATTEMPTS = 3
OUTPUT_FOLDER = 'proposal'
GENERATED_OUTPUT_NAME = re.compile(r'^.+ Technical Proposal\.pdf$')


def is_generated_output(folder_key, name, upload=None):
    """The proposal deliverable is an output, not tender evidence: document analysis ignores it,
    so storing a new version never makes the tender selection stale.

    With `upload`, the Technical Proposal folder is ignored too (DEC-TP-001): its documents are
    company templates that every build writes the proposal into, never tender evidence.
    """
    if folder_key != OUTPUT_FOLDER:
        return False
    if GENERATED_OUTPUT_NAME.match(str(name or '')):
        return True
    return upload is not None and in_technical_proposal_folder(upload)


def in_technical_proposal_folder(upload):
    """Whether a Proposal-folder upload sits in the Technical Proposal folder (subfolder or archive path)."""
    from .proposal_folder_update import ROOT_SEGMENT, _subfolder_names

    if upload.subfolder_id:
        parts = _subfolder_names(upload.subfolder)
    else:
        parts = (upload.source_path or '').replace('\\', '/').split('/')[:-1]
    return any(ROOT_SEGMENT.search(part) for part in parts)


def engine_enabled():
    return str(getattr(settings, 'SALES_PROPOSAL_ENGINE', 'legacy')).strip().lower() == 'standard'


@lru_cache(maxsize=4)
def _config(path=None):
    from proposal_engine.authored import load_authored_config
    return load_authored_config(path)


def config():
    return _config(getattr(settings, 'SALES_PROPOSAL_STANDARD_CONFIG', '') or None)


def standard_section_titles():
    """Controlled (key, title) review units of `rejlers_authored_v1` versions."""
    from proposal_engine.authored import review_units
    return tuple(review_units(config()))


# --- inputs -------------------------------------------------------------------------------

def _selection(quote, actor):
    from .proposal_workspace_service import _report, carry_selection

    selection = OpportunityProposalSourceSelection.objects.filter(opportunity=quote.deal, actor=actor).first()
    if selection is None or not selection.source_keys:
        raise ValidationError({'sources': 'Select the tender documents before generating.'})
    report = _report(quote.deal, actor)
    if not carry_selection(selection, report):
        raise ValidationError({'sources': 'The tender documents changed. Review the selection again.'})
    rows = list(report.sources.filter(source_key__in=selection.source_keys))
    if {row.source_key for row in rows} != set(selection.source_keys):
        raise ValidationError({'sources': 'One or more selected documents are no longer current.'})
    return selection, report, rows


def planning_excerpt(quote, actor):
    """The connected draft Planning project (Bid preparation) as a citable source, or (None, code).

    Read through the existing preparation connection, so Planning access rules apply; awarded
    portfolio projects are never created or changed here.
    """
    from .bid_preparation import _connection

    try:
        row, project = _connection(quote.deal, actor)
    except PermissionDenied:
        return None, 'PLANNING_NOT_ACCESSIBLE'
    except Exception:   # a lineage conflict or a removed workspace must not stop the build
        return None, 'PLANNING_NOT_ACCESSIBLE'
    if not row or not project:
        return None, 'PLANNING_NOT_CONNECTED'
    duration = project.duration_months.normalize() if project.duration_months is not None else None
    facts = [f'Planning project: {project.name}.']
    for label, value in (('Phase', project.phase), ('Location', project.location),
                         ('Planned duration', f'{duration} months' if duration else ''),
                         ('Planned start', project.effective_date.isoformat() if project.effective_date else ''),
                         ('Planned completion', project.planned_end_date.isoformat() if project.planned_end_date else ''),
                         ('Scope summary', ' '.join((project.scope_summary or '').split())[:900])):
        if value:
            facts.append(f'{label}: {value}.')
    return {'id': 'PLAN-1', 'kind': 'planning', 'source': f'Planning project: {project.name}',
            'location': 'Bid preparation', 'text': ' '.join(facts), 'categories': ['submission', 'technical'],
            'requirement': False, 'primary': True, 'name': project.name}, None


def _tender(quote, actor, selection):
    from .technical_proposal_authoring import excerpt_pool, gather_tender, standard_pool

    cfg = config()
    # Superseded requirements are already removed: drafting never sees a replaced clause as a requirement.
    requirements, sources, precedence = gather_tender(quote, actor, list(selection.source_keys))
    pool = excerpt_pool(requirements, sources, cfg['author']['max_excerpt_chars'])
    if not pool:
        raise ValidationError({'sources': 'The selected documents contain no readable tender text.'})
    return requirements, sources, pool, standard_pool(cfg['templates']['standard_content']), precedence


# --- API operations -----------------------------------------------------------------------

def _require_enabled():
    if not engine_enabled():
        raise ValidationError({'builder': 'The standard proposal builder is not enabled.'})


def preview_plan(actor, quote_id):
    """Check before generating: what each section will be written from. No AI calls, no writes."""
    from proposal_engine.authored import section_label
    from .proposal_workspace_service import _quote
    from .technical_proposal_authoring import finding, is_primary_requirement, proposal_facts, select_excerpts

    _require_enabled()
    quote = _quote(actor, quote_id)
    selection, report, _ = _selection(quote, actor)
    requirements, sources, pool, standard, precedence = _tender(quote, actor, selection)
    cfg = config()
    facts, provenance = proposal_facts(quote, pool, cfg, quote.technical_proposal_versions.count() + 1)
    plan, findings = [], [dict(item) for item in precedence['findings']]
    for section in cfg['sections']:
        if section['kind'] in ('toc', 'divider'):
            continue
        entry = {'key': section['key'], 'label': section_label(section), 'kind': section['kind'], 'documents': []}
        if section['kind'] == 'authored':
            names = {}
            for part in section['parts']:
                for item in select_excerpts(part, pool, standard, cfg['author']['excerpt_budget_bytes']):
                    if item['kind'] == 'tender':
                        names[item['source']] = names.get(item['source'], 0) + 1
            entry['documents'] = [name for name, _ in sorted(names.items(), key=lambda pair: -pair[1])][:5]
            if not names:
                findings.append(finding('ERROR', 'SECTION_NO_SOURCE', f'{entry["label"]}: no tender text relates to this section'))
        if section['kind'] == 'evidence':
            findings.append(finding('ERROR', 'EVIDENCE_REQUIRED',
                                    f"{section['title']}: company evidence required ({', '.join(section.get('evidence') or [])})"))
        plan.append(entry)
    if 'rft_number' not in facts:
        findings.append(finding('WARN', 'META_MISSING', 'Required fact `rft_number` could not be extracted'))
    return {
        'quote_id': str(quote.pk), 'quote_ref': quote.deal.deal_code, 'snapshot': report.snapshot,
        'template_version': TEMPLATE_VERSION, 'plan': plan, 'facts': provenance, 'findings': findings,
        'tender': {'documents': len(sources),
                   'requirements': sum(1 for item in requirements if is_primary_requirement(item)),
                   'bulletins': precedence['bulletins'],
                   'requirements_superseded': len(precedence['superseded'])},
    }


def _serialize_job(job):
    return {
        'id': str(job.pk), 'quote_id': str(job.quote_id), 'status': job.status,
        'section_key': job.section_key or None, 'attempts': job.attempts, 'error_code': job.error_code,
        'summary': {key: value for key, value in (job.summary or {}).items() if key != 'blocks'},
        'result_version': job.result_version.version if job.result_version_id else None,
        'created_at': job.created_at.isoformat(), 'updated_at': job.updated_at.isoformat(),
    }


def request_build(actor, quote_id, *, section_key='', reason='', author=''):
    """Commit a generation request (idempotent while one is active) and hand it to the worker.

    `author='deterministic'` drafts without AI (approved standard text and quoted tender clauses).
    """
    from .proposal_workspace_service import _quote
    from .workflow import _audit

    _require_enabled()
    with transaction.atomic():
        quote = _quote(actor, quote_id, write=True, lock=True)
        active = ProposalBuildJob.objects.filter(quote=quote, status__in=('queued', 'running')).first()
        if active:
            return _serialize_job(active), False
        selection, report, _ = _selection(quote, actor)
        if section_key:
            latest = quote.technical_proposal_versions.order_by('-version').first()
            if latest is None or section_key not in {s.get('key') for s in latest.content.get('sections') or []}:
                raise ValidationError({'section_key': 'Choose an existing proposal section.'})
        try:
            with transaction.atomic():
                job = ProposalBuildJob.objects.create(
                    quote=quote, requested_by=actor, source_keys=list(selection.source_keys),
                    source_snapshot=report.snapshot, section_key=section_key or '', reason=reason or '',
                    summary={'author': author} if author == 'deterministic' else {},
                )
        except IntegrityError:  # a concurrent request won the single active slot
            return _serialize_job(ProposalBuildJob.objects.get(quote=quote, status__in=('queued', 'running'))), False
        _audit(quote.deal, actor, 'technical_proposal_build_requested', reason=reason or '',
               data={'quote_id': str(quote.pk), 'job_id': str(job.pk), 'section_key': section_key or None})
        transaction.on_commit(lambda: _dispatch(job.pk))
    return _serialize_job(job), True


EDIT_MODE = 'edit'


def _edit_reason(payload):
    reason = payload.get('reason')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValidationError({'reason': 'Provide an edit reason of at most 500 characters.'})
    return reason.strip()


def _queue_edit(actor, quote_id, payload, prepare, audit_event, section_key=''):
    """Lock the proposal, check the version, validate via `prepare(latest)` and queue an edit job."""
    from .proposal_workspace_service import _quote
    from .workflow import _audit

    _require_enabled()
    reason = _edit_reason(payload)
    with transaction.atomic():
        quote = _quote(actor, quote_id, write=True, lock=True)
        latest = quote.technical_proposal_versions.order_by('-version').first()
        if latest is None or latest.content.get('template_version') != TEMPLATE_VERSION:
            raise ValidationError({'detail': 'Generate the Technical Proposal before editing it.'})
        if payload.get('expected_version') != latest.version:
            raise ValidationError({'expected_version': 'The proposal changed. Refresh before editing.'})
        change = prepare(latest)
        if ProposalBuildJob.objects.filter(quote=quote, status__in=('queued', 'running')).exists():
            raise ValidationError({'detail': 'The proposal is being updated. Try again when it finishes.'})
        try:
            with transaction.atomic():
                job = ProposalBuildJob.objects.create(
                    quote=quote, requested_by=actor, source_keys=list(latest.content.get('selected_source_keys') or []),
                    source_snapshot=latest.content.get('source_snapshot') or '', section_key=section_key,
                    reason=reason, summary={'mode': EDIT_MODE, 'base_version': latest.version, **change},
                )
        except IntegrityError:
            raise ValidationError({'detail': 'The proposal is being updated. Try again when it finishes.'}) from None
        _audit(quote.deal, actor, audit_event, reason=reason,
               data={'quote_id': str(quote.pk), 'job_id': str(job.pk), 'section_key': section_key or None,
                     'base_version': latest.version})
        transaction.on_commit(lambda: _dispatch(job.pk))
    return _serialize_job(job), True


def request_section_edit(actor, quote_id, section_key, payload):
    """Queue a reviewer's edit of one section: re-render the PDF from the edited blocks, no AI.

    Payload: expected_version, reason, and blocks and/or title. A generated page (cover, letter,
    compliance matrix) becomes a manual override; `reset: true` returns it to the generated page.
    """
    from .technical_proposal_authoring import EDITABLE_KINDS, GENERATED_KINDS, validate_section_blocks, validate_title

    if not isinstance(payload, dict) or not {'expected_version', 'reason'} <= set(payload) \
            or set(payload) - {'expected_version', 'reason', 'blocks', 'title', 'reset'}:
        raise ValidationError({'detail': 'Provide expected_version, reason and blocks, title or reset.'})
    reset = payload.get('reset') is True
    if not reset and 'blocks' not in payload and 'title' not in payload:
        raise ValidationError({'detail': 'Provide the edited blocks or title.'})

    def prepare(latest):
        shown = with_generated_pages(latest.content, latest.version)
        section = next((s for s in shown.get('sections') or [] if s.get('key') == section_key), None)
        if section is None or section.get('kind') not in EDITABLE_KINDS:
            raise ValidationError({'section_key': 'This section cannot be edited here.'})
        generated = section['kind'] in GENERATED_KINDS
        change = {}
        if reset:
            if not generated or not section.get('override'):
                raise ValidationError({'reset': 'Only an edited cover, letter or compliance matrix can be reset.'})
            change['reset'] = True
        elif 'blocks' in payload:
            change['blocks'] = validate_section_blocks(section.get('blocks') or [], payload['blocks'], generated=generated)
        if 'title' in payload:
            change['title'] = validate_title(payload['title'])
        return change

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_section_edited', section_key)


def request_layout_edit(actor, quote_id, payload):
    """Queue a reviewer's header/footer change; every page is re-rendered (no AI)."""
    from proposal_engine.authored import template_layout
    from .technical_proposal_authoring import validate_layout

    if not isinstance(payload, dict) or set(payload) != {'expected_version', 'reason', 'layout'}:
        raise ValidationError({'detail': 'Provide expected_version, reason and layout.'})
    return _queue_edit(actor, quote_id, payload,
                       lambda latest: {'layout': validate_layout(template_layout(config()), payload['layout'])},
                       'technical_proposal_layout_edited')


def _dispatch(job_id):
    try:
        from .tasks import build_technical_proposal
        build_technical_proposal.delay(str(job_id))
    except Exception:
        pass  # the durable row stays due; the Beat dispatcher retries


def job_status(actor, quote_id, job_id):
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id)
    try:
        job = ProposalBuildJob.objects.select_related('result_version').get(pk=uuid.UUID(str(job_id)), quote=quote)
    except (ValueError, ProposalBuildJob.DoesNotExist):
        raise ValidationError({'job': 'This generation is unavailable.'})
    return _serialize_job(job)


def due_build_ids(limit=20):
    now = timezone.now()
    # Exhausted jobs are included so the claim step can mark them failed and free the active slot.
    return list(ProposalBuildJob.objects.filter(status__in=('queued', 'running'))
                .exclude(lease_until__gt=now).order_by('created_at').values_list('pk', flat=True)[:limit])


# --- worker -------------------------------------------------------------------------------

def _claim(job_id):
    now = timezone.now()
    with transaction.atomic():
        job = ProposalBuildJob.objects.select_for_update().filter(pk=job_id).first()
        if job is None or job.status not in ('queued', 'running') or (job.lease_until and job.lease_until > now):
            return None
        if job.attempts >= MAX_ATTEMPTS:
            job.status, job.error_code = 'failed', 'attempts_exhausted'
            job.lease_token = job.lease_until = None
            job.save(update_fields=['status', 'error_code', 'lease_token', 'lease_until', 'updated_at'])
            return None
        job.status, job.attempts = 'running', job.attempts + 1
        job.lease_token, job.lease_until = uuid.uuid4(), now + timedelta(seconds=LEASE_SECONDS)
        job.save(update_fields=['status', 'attempts', 'lease_token', 'lease_until', 'updated_at'])
        return job


class AIProviderUnavailable(Exception):
    """Every AI drafting call of a build failed at the AI service (credential, credit, outage)."""


def _finish(job, status, *, error_code='', summary=None, version=None):
    with transaction.atomic():
        updated = ProposalBuildJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(
            status=status, error_code=error_code, summary=summary or job.summary,
            result_version=version, lease_token=None, lease_until=None, updated_at=timezone.now(),
        )
    return bool(updated)


def run_build_job(job_id):
    """Claim and execute one generation. Safe to call repeatedly (lease + idempotent uploads)."""
    job = _claim(job_id)
    if job is None:
        return {'processed': False}
    actor = job.requested_by
    try:
        from .proposal_workspace_service import _quote

        quote = _quote(actor, job.quote_id, write=True)
        if (job.summary or {}).get('mode') == EDIT_MODE:
            content, rendered = _render_edit(quote, job)   # reviewer edit: no tender access, no AI
            if content is None:
                _finish(job, 'failed', error_code='version_changed')
                return {'processed': True, 'status': 'failed'}
        else:
            selection, report, _ = _selection(quote, actor)
            if report.snapshot != job.source_snapshot or list(selection.source_keys) != list(job.source_keys):
                _finish(job, 'failed', error_code='selection_changed')
                return {'processed': True, 'status': 'failed'}
            content, rendered = _generate(quote, actor, job, report, selection)
        try:
            with open(rendered['pdf'], 'rb') as handle:
                deliverable = _store_deliverable(quote, actor, job, handle)
            content['build_meta']['deliverable'] = deliverable
            content['build_meta']['word'] = _store_word(quote, job, rendered['docx'])
        finally:
            shutil.rmtree(Path(rendered['pdf']).parent, ignore_errors=True)
        review = _attach_for_review(quote, actor, job, deliverable)
        if review:
            content['build_findings'].append(review)
        scope = content.pop('_tender_scope', None)
        version = _record_version(quote, actor, job, content, scope=scope)
    except AIProviderUnavailable:
        _finish(job, 'failed', error_code='ai_provider_unavailable')
        return {'processed': True, 'status': 'failed'}
    except (PermissionDenied, ValidationError) as error:
        code = 'authority_changed' if isinstance(error, PermissionDenied) else 'invalid_selection'
        _finish(job, 'failed', error_code=code)
        return {'processed': True, 'status': 'failed'}
    except Exception:
        # Leave the lease to expire; the dispatcher retries until MAX_ATTEMPTS.
        ProposalBuildJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(
            error_code='build_failed', lease_until=timezone.now(), updated_at=timezone.now())
        return {'processed': True, 'status': 'retry'}
    counts = {level: sum(1 for f in content['build_findings'] if f['severity'] == level) for level in ('ERROR', 'WARN', 'INFO')}
    summary = {'counts': counts, 'version': version.version}
    summary['folder'] = _update_folder_after_build(actor, quote, job)
    if (job.summary or {}).get('author'):
        summary['author'] = job.summary['author']
    if (job.summary or {}).get('mode') == EDIT_MODE:
        summary['mode'] = EDIT_MODE
    _finish(job, 'succeeded', summary=summary, version=version)
    return {'processed': True, 'status': 'succeeded', 'version': version.version}


def _update_folder_after_build(actor, quote, job):
    """Write the new version into the bid's Technical Proposal folder (DEC-TP-001).

    Each changed document becomes a new version; the proposal version itself never depends on
    it. Returns a short summary for the job; problems are reported, not raised.
    """
    from .proposal_folder_copy import create_default_folder
    from .proposal_folder_update import technical_proposal_files, update_technical_proposal_folder

    try:
        created = None
        if not technical_proposal_files(quote.deal):
            # No folder copied from a past bid: Thomas's documents from the Rejlers company template.
            created = create_default_folder(actor, quote, uuid.uuid5(uuid.NAMESPACE_URL, f'radai-build-template:{job.pk}'))
            if not technical_proposal_files(quote.deal):
                return {'status': 'no_folder'}
        report = update_technical_proposal_folder(actor, quote.pk, apply=True,
                                                  request_id=uuid.uuid5(uuid.NAMESPACE_URL, f'radai-build-folder:{job.pk}'))
    except Exception as error:   # the new proposal version stands; the folder can be updated again
        logger.warning('Technical Proposal folder update after build %s failed: %s', job.pk, type(error).__name__)
        return {'status': 'failed'}
    errors = sum(1 for item in report['findings'] if item['severity'] == 'ERROR')
    return {'status': 'updated', 'stored': len(report['stored']), 'errors': errors,
            'created_from': 'rejlers_template' if created else 'existing'}


# Findings a reviewer's edit settles for the edited section.
EDIT_SETTLES = {'OPEN_POINT', 'OPEN_POINTS_SUMMARISED', 'UNSUPPORTED_STATEMENT_REMOVED', 'SECTION_NOT_DRAFTED',
                'EDITORIAL_REVIEW_REQUIRED', 'TENDER_CLAUSE_NOT_FOUND'}


def _section_state(version, key):
    """What an edit is based on: a section's blocks, title and override, or the header/footer."""
    if not key:
        return version.content.get('layout_override')
    section = next((s for s in version.content.get('sections') or [] if s.get('key') == key), None)
    return section and (section.get('blocks'), section.get('custom_title'), bool(section.get('override')))


GENERATED_PAGE_KINDS = ('cover', 'letter', 'compliance')


def with_generated_pages(content, version_number):
    """A copy of stored content with the generated pages' text and the header/footer lines filled in.

    Versions rendered before generated pages were stored as blocks show an empty cover, letter and
    compliance matrix in the canvas editor; their text is rebuilt here from the version's facts,
    requirements and traceability (no rendering, no AI). Manual overrides are never touched.
    """
    import copy
    from datetime import datetime

    from proposal_engine.authored import compliance_content, cover_blocks, letter_blocks, review_units, template_layout
    from .technical_proposal_authoring import _ordinal

    if not isinstance(content, dict) or content.get('template_version') != TEMPLATE_VERSION:
        return content
    missing = [s for s in content.get('sections') or []
               if s.get('kind') in GENERATED_PAGE_KINDS and not s.get('override') and not s.get('blocks')]
    if not missing and content.get('layout'):
        return content
    cfg = config()
    result = copy.deepcopy(content)
    if not result.get('layout'):
        result['layout'] = template_layout(cfg)
    facts = {name: (item or {}).get('value') for name, item in ((result.get('build_meta') or {}).get('facts') or {}).items()}
    if not missing or not all(facts.get(name) for name in ('quote_ref', 'tender_title', 'client')):
        return result
    try:
        day = datetime.strptime(result.get('issue_date') or '', '%d %B %Y').date()
    except ValueError:
        day = timezone.now().date()
    revision = max(0, int(version_number or 1) - 1)
    facts.update({'company': cfg['company']['name'], 'revision': revision, 'date': day.strftime('%d %B %Y'),
                  'revision_line': f'REV {revision}, {_ordinal(day.day)} {day.strftime("%B %Y").upper()}'})
    traceability = {row['requirement_id']: set(row.get('sections') or [])
                    for row in result.get('traceability_matrix') or [] if row.get('requirement_id')}
    labels = dict(review_units(cfg))
    for section in result['sections']:
        if section not in missing and not (section.get('kind') in GENERATED_PAGE_KINDS and not section.get('override')
                                           and not section.get('blocks')):
            continue
        kind = section['kind']
        section['blocks'] = (cover_blocks(facts) if kind == 'cover' else letter_blocks(cfg, facts) if kind == 'letter'
                             else compliance_content(result.get('requirement_matrix') or [], traceability, labels)['blocks'])
    return result


def _reviewer_inputs(content):
    """Reviewer titles and generated-page overrides carried into the next render."""
    inputs = {}
    for section in content.get('sections') or []:
        entry = {}
        if section.get('custom_title'):
            entry['title'] = section['custom_title']
        if section.get('override'):
            entry.update(override=True, blocks=section.get('blocks') or [])
        if entry:
            inputs[section['key']] = entry
    return inputs


def _apply_reviewer_state(cfg, sections, inputs, rendered):
    """Record pages, generated blocks, overrides and titles on the stored sections."""
    for section in sections:
        key = section['key']
        entry = inputs.get(key) or {}
        section['override'] = bool(entry.get('override'))
        if key in rendered['generated'] and not section['override']:
            section['blocks'] = rendered['generated'][key]
        # The controlled title stays (approvals, traceability); the PDF uses the reviewer's title.
        section['custom_title'] = entry.get('title') or ''


def _render_edit(quote, job):
    """Re-render the latest version with one section replaced by the reviewer's blocks.

    Everything else (other sections and their approvals, requirements, facts, evidence) comes
    from the latest version; the edited section returns to draft. Returns (None, None) when the
    edited section changed after the edit was made.
    """
    import copy
    from datetime import date

    from proposal_engine.authored import render, review_units
    from proposal_engine.convert import Converter
    from .proposal_evidence import (covering_letter, evidence_section_keys, evidence_uploads, materialize,
                                    materialize_letter)
    from .technical_proposal_authoring import _ordinal, finding, paragraph_records

    cfg = config()
    key = job.section_key
    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    base = QuoteTechnicalProposalVersion.objects.filter(quote=quote, version=job.summary.get('base_version')).first()
    if latest is None or base is None or _section_state(latest, key) != _section_state(base, key):
        return None, None
    content = copy.deepcopy(latest.content)
    kinds = {s['key']: s['kind'] for s in cfg['sections']}
    inputs = _reviewer_inputs(content)
    current = next((s for s in content['sections'] if s['key'] == key), {}) if key else {}
    edited = job.summary.get('blocks', current.get('blocks') or [])
    if key:
        entry = inputs.setdefault(key, {})
        if 'title' in job.summary:
            entry['title'] = job.summary['title']
        if job.summary.get('reset'):
            entry.pop('override', None)
            entry.pop('blocks', None)
        elif 'blocks' in job.summary and kinds.get(key) in ('cover', 'letter', 'compliance'):
            entry.update(override=True, blocks=edited)
    layout = job.summary['layout'] if 'layout' in job.summary else content.get('layout_override')
    drafted = {s['key']: {'blocks': edited if s['key'] == key else s.get('blocks') or []} for s in content['sections']
               if kinds.get(s['key']) in ('authored', 'evidence', 'not_applicable')}
    for name, entry in inputs.items():
        drafted.setdefault(name, {'blocks': []}).update(entry)

    next_number = (QuoteTechnicalProposalVersion.objects.filter(quote=quote).aggregate(value=Max('version'))['value'] or 0) + 1
    today, revision = date.today(), max(0, next_number - 1)
    facts = {name: item.get('value') for name, item in (content['build_meta'].get('facts') or {}).items()}
    facts.update({'company': cfg['company']['name'], 'revision': revision, 'date': today.strftime('%d %B %Y'),
                  'revision_line': f'REV {revision}, {_ordinal(today.day)} {today.strftime("%B %Y").upper()}'})
    requirements = content.get('requirement_matrix') or []
    requirement_ids = {item['id'] for item in requirements}
    # Other sections keep their requirement links; the edited section keeps its links while its
    # blocks still cite tender sources, plus any requirement it cites directly.
    still_cited = {c for block in edited for c in block.get('citations') or []}
    traceability = {}
    for row in content.get('traceability_matrix') or []:
        for linked in row.get('sections') or []:
            if linked != key or still_cited:
                traceability.setdefault(row['requirement_id'], set()).add(linked)
    for citation in still_cited & requirement_ids:
        traceability.setdefault(citation, set()).add(key)

    evidence = evidence_uploads(quote.deal, evidence_section_keys(cfg))
    issued_letter = covering_letter(quote.deal)
    with tempfile.TemporaryDirectory(prefix='proposal_edit_') as workdir:
        from .proposal_figures import figure_images, with_images

        converter = Converter(Path(workdir) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
        drafted = with_images(drafted, figure_images(quote.deal, [v.get('blocks') for v in drafted.values()], workdir))
        attachments = {k: materialize(u, Path(workdir) / 'evidence' / k) for k, u in evidence.items() if u}
        letter = materialize_letter(issued_letter, Path(workdir) / 'letter') if issued_letter else None
        try:
            rendered = render(cfg, facts, drafted, requirements, traceability, converter, workdir,
                              attachments=attachments, layout=layout, letter=letter)
        finally:
            converter.close()
        keep = Path(tempfile.mkdtemp(prefix='proposal_out_'))
        pdf, docx = keep / 'proposal.pdf', keep / 'proposal.docx'
        pdf.write_bytes(Path(rendered['pdf']).read_bytes())
        docx.write_bytes(Path(rendered['docx']).read_bytes())

    findings = [f for f in content.get('build_findings') or []
                if not (f.get('section') == key and f.get('code') in EDIT_SETTLES)
                and not (f.get('severity') == 'INFO' and not f.get('section'))]
    findings.extend(finding(s, c, m) for s, c, m in rendered['findings'])
    if key:
        label = dict(review_units(cfg)).get(key, key)
        findings.append(finding('INFO', 'SECTION_EDITED', f'{label}: {job.reason}') | {'section': key})
    else:
        findings.append(finding('INFO', 'LAYOUT_EDITED', f'Header and footer: {job.reason}'))
    for section in content['sections']:
        section['pages'] = rendered['section_pages'].get(section['key'])
        if key and section['key'] == key:
            if 'blocks' in job.summary and not job.summary.get('reset'):
                section['blocks'] = edited
            section['findings'] = [f for f in findings if f.get('section') == key]
            section['approved'], section['status'] = False, 'draft'
    _apply_reviewer_state(cfg, content['sections'], inputs, rendered)
    for section in content['sections']:
        if key and section['key'] == key:
            if section.get('override') or kinds.get(key) not in ('cover', 'letter', 'compliance'):
                section['paragraphs'] = section['items'] = paragraph_records(key, section['blocks'], requirement_ids)
            else:
                section['paragraphs'] = section['items'] = [
                    {'id': f'PAR-{key}', 'kind': 'generated', 'text': f"{section['title']} (generated from the template)",
                     'requirement_ids': [], 'evidence_ids': []}]
    content['layout'], content['layout_override'] = rendered['layout'], layout
    content['traceability_matrix'] = [{'requirement_id': rid, 'sections': sorted(keys), 'result': 'mapped'}
                                      for rid, keys in traceability.items()]
    for row in content.get('compliance_matrix') or []:
        where = sorted(traceability.get(row.get('requirement_id')) or [])
        row.update({'proposal_section': where[0] if where else '', 'sections': where,
                    'compliance_status': 'Addressed' if where else 'To be confirmed',
                    'evidence_reference': [row['requirement_id']] if where else []})
    content['requirement_coverage'] = {**(content.get('requirement_coverage') or {}), 'addressed': len(traceability)}
    content['issue_date'] = facts['date']
    content['build_meta'] = {**content['build_meta'], 'job_id': str(job.pk), 'edited_section': key or 'layout'}
    content['build_findings'] = findings
    content['publication_validation'] = {'ready': False, 'blockers': []}
    return content, {'pdf': pdf, 'docx': docx}


def _generate(quote, actor, job, report, selection):
    """Draft (all sections, or one section reusing the latest version) and render the PDF."""
    from proposal_engine.authored import render, review_units
    from proposal_engine.convert import Converter
    from .technical_proposal_authoring import draft_section, finding, paragraph_records, proposal_facts

    cfg = config()
    if (job.summary or {}).get('author') == 'deterministic':
        import copy
        cfg = copy.deepcopy(cfg)
        cfg['author']['mode'] = 'deterministic'   # no AI for this build
    from .technical_proposal_authoring import MAX_COMPLIANCE_ROWS, compliance_requirements, is_primary_requirement

    requirements, sources, pool, standard, precedence = _tender(quote, actor, selection)
    # Compliance and traceability cover the primary tender documents (RFT, SOW, TOR, bulletins,
    # clarifications); referenced standards and specifications remain background excerpts only.
    # Requirements arrive in authority order (latest Tender Bulletin first, RFT last) with the
    # requirements a bulletin replaced already removed, so the row cap never drops a bulletin.
    requirements = compliance_requirements(item for item in requirements if is_primary_requirement(item))
    truncated = len(requirements) > MAX_COMPLIANCE_ROWS
    requirements = requirements[:MAX_COMPLIANCE_ROWS]
    requirement_ids = {item['id'] for item in requirements}
    next_number = (QuoteTechnicalProposalVersion.objects.filter(quote=quote).aggregate(value=Max('version'))['value'] or 0) + 1
    facts, provenance = proposal_facts(quote, pool, cfg, next_number)
    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    prior = {s['key']: s for s in (latest.content.get('sections') or [])} if (
        job.section_key and latest and latest.content.get('template_version') == TEMPLATE_VERSION) else {}
    # Reviewer titles, generated-page overrides and header/footer survive every regeneration.
    same_template = bool(latest and latest.content.get('template_version') == TEMPLATE_VERSION)
    inputs = _reviewer_inputs(latest.content) if same_template else {}
    layout = latest.content.get('layout_override') if same_template else None

    from .proposal_evidence import (covering_letter, evidence_section_keys, evidence_uploads, materialize,
                                    materialize_letter)

    duplicate_evidence = {}
    evidence = evidence_uploads(quote.deal, evidence_section_keys(cfg), duplicate_evidence)
    issued_letter = covering_letter(quote.deal)
    drafted, excerpts_used = {}, set()
    findings = [finding(item['severity'], item['code'], item['message']) for item in precedence['findings']]
    for key, skipped in duplicate_evidence.items():
        findings.append(finding('INFO', 'EVIDENCE_DUPLICATE_SKIPPED',
                                'Printed as PDF only (the Office version with the same name was left out): '
                                + ', '.join(upload.name for upload in skipped)) | {'section': key})
    for name, entry in provenance.items():
        if entry.get('supersedes'):
            findings.append(finding('INFO', 'TB_FACT_OVERRIDE',
                                    f"{name}: {entry['authority']} gives {entry['value']} ({entry['source']}); "
                                    f"it replaces {entry['supersedes']} from the earlier tender documents."))
    ai_parts = ai_failed = 0
    planning, planning_issue = planning_excerpt(quote, actor)
    if planning:
        pool.append(planning)   # its duration and dates feed the work schedule, with a citation
        findings.append(finding('INFO', 'PLANNING_CONNECTED', f"Planning project used: {planning['name']}"))
    else:
        findings.append(finding('WARN', planning_issue, (
            'No Planning project is connected to this opportunity; connect or create one under Preparation › '
            'Planning workspace so the work schedule uses its duration and dates.') if planning_issue == 'PLANNING_NOT_CONNECTED'
            else 'The connected Planning project could not be read with your access; the schedule uses the tender only.'))
    latest_sections = {s['key']: s for s in (latest.content.get('sections') or [])} if same_template else {}
    letter_key = next((s['key'] for s in cfg['sections'] if s['kind'] == 'letter'), None)
    if issued_letter and letter_key:
        newest = max(issued_letter.values(), key=lambda upload: upload.created_at)
        findings.append(finding('INFO', 'LETTER_FROM_EOI', f'Covering letter: {newest.name} version '
                                                          f'{newest.version_number} from Correspondence') | {'section': letter_key})
    for section in cfg['sections']:
        if section['kind'] not in ('authored', 'evidence', 'not_applicable'):
            continue
        if evidence.get(section['key']) and section['kind'] == 'authored' and section.get('evidence_mode') != 'replace':
            # Documents enclosed after the drafted text (e.g. HSE questionnaire response).
            names = ', '.join(upload.name for upload in evidence[section['key']])
            findings.append(finding('INFO', 'EVIDENCE_ATTACHED', f"{section['title']}: {names}") | {'section': section['key']})
        elif evidence.get(section['key']):
            # Enclosed company evidence replaces the placeholder; checked on every build.
            names = ', '.join(upload.name for upload in evidence[section['key']])
            drafted[section['key']] = {'blocks': []}
            findings.append(finding('INFO', 'EVIDENCE_ATTACHED', f"{section['title']}: {names}") | {'section': section['key']})
            continue
        previous = prior.get(section['key'])
        if previous and section['key'] != job.section_key and section['kind'] != 'evidence':
            drafted[section['key']] = {'blocks': previous.get('blocks') or []}
            # Quality findings (DEC-TP-002) are recomputed below for every section.
            findings.extend(f for f in previous.get('findings') or []
                            if f.get('code') != 'EVIDENCE_ATTACHED' and f.get('code') not in QUALITY_CODES)
            excerpts_used |= {c for b in previous.get('blocks') or [] for c in b.get('citations') or []}
            continue
        outcome = draft_section(section, pool, standard, facts, cfg,
                                reviewer_note=job.reason if section['key'] == job.section_key else '',
                                previous_blocks=(latest_sections.get(section['key']) or {}).get('blocks'))
        ai_parts += outcome.get('ai_parts', 0)
        ai_failed += outcome.get('ai_failed', 0)
        drafted[section['key']] = {'blocks': outcome['blocks']}
        section_findings = outcome['findings']
        for item in section_findings:
            item.setdefault('section', section['key'])
        findings.extend(section_findings)
        excerpts_used |= outcome['cited']

    if ai_parts and ai_failed == ai_parts:
        # Every AI call failed: storing a version would replace the proposal with empty sections.
        raise AIProviderUnavailable()

    # Tender figures (DEC-TP-001): placed when the method statement is drafted afresh; a kept
    # method statement keeps its figures (and the reviewer's removals).
    from proposal_engine.figures import place_figures
    from .proposal_figures import tender_figures

    method_key = next((s['key'] for s in cfg['sections'] if s['kind'] == 'authored' and any(
        part.get('key') == 'engineering_execution' for part in s.get('parts') or [])), None)
    figures = []
    if (method_key in drafted and job.section_key in ('', None, method_key)
            and not any(block.get('type') == 'figure' for block in drafted[method_key]['blocks'])):
        packages = (facts.get('_scope_packages') or (None, []))[1]
        figures, figure_findings = tender_figures(quote, actor, sources, packages)
        findings.extend(item | {'section': method_key} for item in figure_findings)
        if figures:
            drafted[method_key]['blocks'], figures = place_figures(drafted[method_key]['blocks'], figures, packages)

    # A requirement is addressed where a section cites it directly, or cites a tender excerpt
    # that contains the requirement's text.
    pool_text = {item['id']: ' '.join(item['text'].split()).casefold() for item in pool}
    requirement_text = {item['id']: ' '.join(item['requirement_text'].split()).casefold() for item in requirements}
    traceability = {}
    for key, value in drafted.items():
        for block in value['blocks']:
            for citation in block.get('citations') or []:
                if citation in requirement_ids:
                    traceability.setdefault(citation, set()).add(key)
                    continue
                window = pool_text.get(citation)
                if window:
                    for rid, text in requirement_text.items():
                        if text and text[:200] in window:
                            traceability.setdefault(rid, set()).add(key)
    unaddressed = len(requirement_ids - set(traceability))
    if unaddressed:
        findings.append(finding('WARN', 'REQUIREMENT_NOT_ADDRESSED',
                                f'{unaddressed} of {len(requirement_ids)} tender requirements are not referenced '
                                f'by any section; see the compliance matrix'))
    if facts.get('client_record') and facts['client_record'].casefold() != facts['client'].casefold():
        findings.append(finding('WARN', 'CLIENT_NAME_MISMATCH',
                                f"The tender names the client {facts['client']}; the opportunity's client record is "
                                f"{facts['client_record']}. The proposal uses the tender's name; correct the client "
                                f"record if it is wrong."))
    if 'rft_number' not in facts:
        findings.append(finding('WARN', 'META_MISSING', 'Required fact `rft_number` could not be extracted'))

    # Quality blockers from submitted-bid defects (DEC-TP-002): durations, start date, Appendix II, blank rows.
    planning_project, _ = connected_planning(quote, actor)
    drafted_sections = [{'key': s['key'], 'title': s['title'], 'blocks': drafted[s['key']]['blocks']}
                        for s in cfg['sections'] if s['key'] in drafted]
    findings.extend(quality_findings(provenance=provenance, sections=drafted_sections, project=planning_project,
                                     deal=quote.deal))

    render_input = {key: dict(value) for key, value in drafted.items()}
    for name, entry in inputs.items():
        render_input.setdefault(name, {'blocks': []}).update(entry)
    with tempfile.TemporaryDirectory(prefix='proposal_build_') as workdir:
        from .proposal_figures import figure_images, with_images

        converter = Converter(Path(workdir) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
        attachments = {key: materialize(uploads, Path(workdir) / 'evidence' / key)
                        for key, uploads in evidence.items() if uploads}
        render_input = with_images(render_input, figure_images(
            quote.deal, [value.get('blocks') for value in render_input.values()], workdir))
        letter = materialize_letter(issued_letter, Path(workdir) / 'letter') if issued_letter else None
        try:
            rendered = render(cfg, facts, render_input, requirements, traceability, converter, workdir,
                              attachments=attachments, layout=layout, letter=letter)
        finally:
            converter.close()
        findings.extend(finding(s, c, m) for s, c, m in rendered['findings'])
        # Keep the files beyond the temporary directory for storage.
        keep = Path(tempfile.mkdtemp(prefix='proposal_out_'))
        pdf, docx = keep / 'proposal.pdf', keep / 'proposal.docx'
        pdf.write_bytes(Path(rendered['pdf']).read_bytes())
        docx.write_bytes(Path(rendered['docx']).read_bytes())

    pool_by_id = {item['id']: item for item in pool + standard}
    labels = dict(review_units(cfg))
    sections = []
    for key, title in review_units(cfg):
        kind = next(s['kind'] for s in cfg['sections'] if s['key'] == key)
        override = (inputs.get(key) or {}).get('override')
        blocks = (inputs[key]['blocks'] if override else rendered['generated'].get(key)) if kind in (
            'cover', 'letter', 'compliance') else drafted.get(key, {}).get('blocks') or []
        paragraphs = paragraph_records(key, blocks, requirement_ids) if kind not in (
            'cover', 'letter', 'compliance') or override else []
        if kind in ('cover', 'letter', 'compliance') and not paragraphs:
            paragraphs = [{'id': f'PAR-{key}', 'kind': 'generated', 'text': f'{title} (generated from the template)',
                           'requirement_ids': [], 'evidence_ids': []}]
        previous = prior.get(key)
        sections.append({
            'key': key, 'title': title, 'kind': kind, 'blocks': blocks, 'paragraphs': paragraphs, 'items': paragraphs,
            'findings': [f for f in findings if f.get('section') == key],
            'pages': rendered['section_pages'].get(key), 'requirement_ids': [],
            'attachments': [{'id': f'radai-{u.pk}', 'name': u.name} for u in evidence.get(key) or []],
            'approved': bool(previous and previous.get('approved') and key != job.section_key),
            'status': 'approved' if previous and previous.get('approved') and key != job.section_key else 'draft',
        })
    registry = {cid: {'kind': pool_by_id[cid]['kind'], 'source': pool_by_id[cid]['source'],
                      'location': pool_by_id[cid]['location'], 'excerpt': pool_by_id[cid]['text'][:600]}
                for cid in excerpts_used if cid in pool_by_id}
    # Each tender figure is its own evidence: the tender file and page it was taken from.
    for section in sections:
        for block in section['blocks'] or []:
            if block.get('type') == 'figure':
                registry[block['figure_id']] = {'kind': 'tender_figure', 'source': block.get('source') or '',
                                                'location': f"page {block.get('page')}",
                                                'excerpt': str(block.get('caption') or '')[:600]}
    matrix = []
    for requirement in requirements:
        where = sorted(traceability.get(requirement['id']) or [])
        matrix.append({'requirement_id': requirement['id'], 'proposal_section': where[0] if where else '',
                       'sections': where, 'compliance_status': 'Addressed' if where else 'To be confirmed',
                       'evidence_reference': [requirement['id']] if where else [],
                       'authority': requirement.get('authority') or '',
                       'amended_by': requirement.get('amended_by_authority') or [],
                       'review_note': ('Amended by ' + ', '.join(requirement['amended_by_authority'])
                                       if requirement.get('amended_by_authority') else '')})
    content = {
        'title': f"{quote.deal.deal_code} Technical Proposal", 'template_version': TEMPLATE_VERSION,
        'client_name': quote.client.company_name, 'opportunity_title': quote.deal.deal_name,
        'opportunity_reference': quote.deal.deal_code, 'proposal_number': quote.quote_number,
        'revision': next_number, 'issue_date': facts['date'],
        'analysis_status': report.status, 'source_snapshot': job.source_snapshot,
        'selected_source_keys': list(job.source_keys),
        'requirement_coverage': {'requirements': len(requirement_ids), 'addressed': len(traceability),
                                 'documents': len(sources)},
        'requirement_matrix': requirements, 'normalized_requirement_matrix': [], 'requirement_normalization': {},
        'compliance_matrix': matrix,
        'traceability_matrix': [{'requirement_id': rid, 'sections': sorted(keys), 'result': 'mapped'}
                                for rid, keys in traceability.items()],
        'evidence_registry': registry, 'publication_validation': {'ready': False, 'blockers': []},
        'sections': sections, 'document_registry': [], 'amendments': precedence['amendments'],
        'tender_bulletins': precedence['bulletins'],
        'superseded_requirements': [{'requirement_id': item['id'], 'source_file': item.get('source_file') or '',
                                     'clause_location': item.get('clause_location') or '',
                                     'requirement_text': item['requirement_text'][:600],
                                     'superseded_by': item.get('superseded_by_authority') or []}
                                    for item in precedence['superseded']],
        'requirements_included': len(requirements), 'requirements_truncated': truncated,
        'build_meta': {'engine': 'proposal_engine', 'standard': TEMPLATE_VERSION, 'job_id': str(job.pk),
                       'facts': provenance, 'labels': labels, 'author_mode': cfg['author'].get('mode', 'ai')},
        'build_findings': [{k: v for k, v in f.items() if k != 'section'} | ({'section': f['section']} if f.get('section') else {})
                           for f in findings],
        'build_inventory': [],
        'layout': rendered['layout'], 'layout_override': layout,
    }
    _apply_reviewer_state(cfg, sections, inputs, rendered)
    # The tender scope of this generation (DEC-TP-002); recorded with the version, not stored in it.
    from .tender_scope import build_scope
    content['_tender_scope'] = build_scope(facts=facts, provenance=provenance, pool=pool, config=cfg,
                                           sections=drafted_sections, requirements=requirements,
                                           truncated=truncated, precedence=precedence)
    return content, {'pdf': pdf, 'docx': docx}


def _store_deliverable(quote, actor, job, handle):
    """Store the PDF as the next version of the proposal's single deliverable document.

    It is filed in the bid's "2. Technical Proposal" folder (Sales Proposal Engineering structure),
    which is created with the rest of the bid folders when missing.
    """
    from proposal_engine.config import load_config

    from .private_attachments import upload_private_file
    from .proposal_folder_copy import ensure_bid_structure

    name = config()['deliverable']['name'].format(quote_ref=quote.deal.deal_code)
    data = handle.read()
    handle.seek(0)
    digest = hashlib.sha256(data).hexdigest()
    request_id = uuid.uuid5(uuid.NAMESPACE_URL, f'proposal_build:{job.pk}:deliverable:{digest}')
    folder = ensure_bid_structure(actor, quote.deal).get(load_config(None)['thomas_layout']['folder'])
    item, _ = upload_private_file(quote.deal, actor, OUTPUT_FOLDER, File(handle, name=name), request_id,
                                  subfolder_id=folder)
    return {'file_id': item['id'], 'name': name, 'sha256': digest, 'size': len(data),
            'document_version': item.get('version')}


def _store_word(quote, job, path):
    """Keep the Word master privately (not in the Proposal folder); served only on request."""
    from .private_attachments import _storage

    storage, _ = _storage()
    data = Path(path).read_bytes()
    with open(path, 'rb') as handle:
        name = storage.save(f'proposal-word/{quote.pk}/{job.pk}.docx', File(handle))
    return {'storage_name': name, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}


def _attach_for_review(quote, actor, job, deliverable):
    """Attach the new PDF to the proposal's review canvas (comments, internal review)."""
    from .proposal_review import _current, review_command
    from .models import Quote
    from .technical_proposal_authoring import finding

    try:
        fresh = Quote.objects.get(pk=quote.pk)
        current = _current(fresh)
        review_command(fresh.pk, actor, 'bind', {
            'request_id': str(uuid.uuid5(uuid.NAMESPACE_URL, f'proposal_build:{job.pk}:review')),
            'file_id': deliverable['file_id'],
            'expected_document_id': str(current.pk) if current else None,
            'expected_quote_updated_at': fresh.updated_at.isoformat(),
        })
        return None
    except Exception as error:  # review stays possible manually; never fail the generation
        detail = getattr(error, 'detail', None) or str(error)
        return finding('WARN', 'REVIEW_NOT_ATTACHED', f'The PDF could not be attached for review automatically: {detail}')


def _record_version(quote, actor, job, content, scope=None):
    from .proposal_workspace import _validate_content
    from .tender_scope import record_scope
    from .proposal_workspace_service import _digest
    from .workflow import _audit

    with transaction.atomic():
        locked = type(quote).objects.select_for_update(of=('self',)).get(pk=quote.pk)
        next_version = (QuoteTechnicalProposalVersion.objects.filter(quote=locked)
                        .aggregate(value=Max('version'))['value'] or 0) + 1
        content['revision'] = next_version
        content = _validate_content(content)
        version = QuoteTechnicalProposalVersion.objects.create(
            quote=locked, version=next_version, content=content, content_sha256=_digest(content),
            created_by=actor, reason=job.reason or ('section rebuild' if job.section_key else 'generated from tender'),
        )
        if scope is not None:
            record_scope(locked, actor, job, version, scope)
        _audit(locked.deal, actor, 'technical_proposal_workspace_generated', data={
            'quote_id': str(locked.pk), 'workspace_version': next_version, 'job_id': str(job.pk),
            'template_version': TEMPLATE_VERSION, 'section_key': job.section_key or None,
            'errors': sum(1 for f in content['build_findings'] if f['severity'] == 'ERROR')})
    return version


def stored_output(actor, quote_id, version_row, kind):
    """Stream the version's PDF deliverable ('client_pdf') or its private Word file ('master_docx')."""
    from .opportunity_workspace import download_workspace_file
    from .private_attachments import _storage
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id)
    meta = version_row.content.get('build_meta') or {}
    if kind == 'client_pdf':
        deliverable = meta.get('deliverable')
        if not deliverable:
            raise ValidationError({'workspace': 'This version has no proposal PDF.'})
        stream, _ = download_workspace_file(quote.deal, actor, OUTPUT_FOLDER, deliverable['file_id'])
        return stream, f"{quote.deal.deal_code} Technical Proposal V{version_row.version}.pdf"
    word = meta.get('word')
    if not word:
        raise ValidationError({'workspace': 'This version has no Word file.'})
    from .opportunity_workspace import require_access
    require_access(actor, quote.deal, 'export')
    storage, _ = _storage()
    return storage.open(word['storage_name'], 'rb'), f"{quote.deal.deal_code} Technical Proposal V{version_row.version}.docx"
