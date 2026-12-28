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
ANALYSIS_LEASE_SECONDS = 3900   # above the analysis task's time limit (tasks.analyse_tender_for_proposal)
MAX_ATTEMPTS = 3
OUTPUT_FOLDER = 'proposal'
GENERATED_OUTPUT_NAME = re.compile(r'^.+ Technical Proposal\.pdf$')
KOM_MINUTES_FOLDER = 'internal'
KOM_MINUTES_NAME = re.compile(r'^.+-KOM-(?:Minutes-Rev\d+\.pdf|Presentation-Rev\d+\.pptx)$')
DISPATCH_RETRY_SECONDS = 30


def is_generated_output(folder_key, name, upload=None):
    """The proposal deliverable is an output, not tender evidence: document analysis ignores it,
    so storing a new version never makes the tender selection stale.

    With `upload`, the Technical Proposal folder is ignored too (DEC-TP-001): its documents are
    company templates that every build writes the proposal into, never tender evidence.
    Issued bid kick-off minutes and presentations (internal folder) are internal records, not tender
    evidence either.
    """
    if folder_key == KOM_MINUTES_FOLDER and KOM_MINUTES_NAME.match(str(name or '')):
        return True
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


def version_config(content=None):
    from .rft_structure import structure_config, with_upload_pages

    return with_upload_pages(structure_config(config(), ((content or {}).get('build_meta') or {}).get('rft_structure')),
                             content)


def _approved_text_version(quote, latest, structure, depth=20):
    """The version whose approved text a submission-order build carries: the latest one, or, when
    it holds none, the newest earlier version of the same template and tender outline that does
    (a regeneration never loses the approved text of an unchanged outline). None: draft again."""
    from proposal_engine.inputs import refuse

    from .rft_structure import same_outline

    refuse('Imported approved proposal text')

    def usable(version):
        content = version.content or {}
        return (content.get('template_version') == TEMPLATE_VERSION
                and same_outline(structure, (content.get('build_meta') or {}).get('rft_structure'), ignore_sources=True))

    if latest is None or not usable(latest):
        return None
    if any(s.get('approved_text') for s in latest.content.get('sections') or []):
        return latest
    earlier = QuoteTechnicalProposalVersion.objects.filter(quote=quote, version__lt=latest.version).order_by('-version')
    for version in earlier[:depth]:
        if usable(version) and any(s.get('approved_text') for s in version.content.get('sections') or []):
            return version
    return latest


def _tender_form_files(quote, actor, correction, cfg, workdir):
    """{section key: [PDF]}: the client's own blank forms cut from the governing tender file at the
    pages the reviewed correction records (submission-order tenders only). Printed until the
    completed form is uploaded; publication stays blocked meanwhile."""
    forms = (correction or {}).get('tender_forms') or []
    if not forms or not cfg.get('submission_form'):
        return {}
    import pymupdf

    from .models import OpportunityWorkspaceUpload
    from .private_attachments import download_private_file
    from .rft_structure import form_pages

    upload = OpportunityWorkspaceUpload.objects.filter(
        pk=str(correction['governing_source_key']).removeprefix('upload:'), workspace__opportunity=quote.deal,
        provider='radai', status='ready').first()
    if upload is None:
        return {}
    handle, _ = download_private_file(quote.deal, actor, upload.folder_key, f'radai-{upload.pk}')
    with handle:
        data = handle.read()
    by_number = {str(section.get('number')): section['key'] for section in cfg['sections'] if section.get('number')}
    result = {}
    with pymupdf.open(stream=data, filetype='pdf') as binder:
        for form in forms:
            key = by_number.get(form['number'])
            pages = [page for page in form_pages(form['pages']) if 1 <= page <= binder.page_count]
            if not key or not pages:
                continue
            out = pymupdf.open()
            for page in pages:
                out.insert_pdf(binder, from_page=page - 1, to_page=page - 1)
            path = Path(workdir) / f'tender-form-{key}.pdf'
            out.save(str(path))
            out.close()
            result.setdefault(key, []).append(str(path))
    return result


def _rft_structure(quote, actor, sources, snapshot, correction=None):
    from .private_attachments import download_private_file
    from .proposal_figures import MAX_TENDER_FILE_BYTES, _tender_uploads
    from .rft_structure import RFTStructureError, extract_structure

    uploads = {key: upload for upload, key, _ in _tender_uploads(quote.deal, sources)}
    # A Word RFT: its structure table is read from the document itself (Word list numbers are not in the text).
    word_uploads = {key: upload for upload, key, _ in _tender_uploads(quote.deal, sources, suffix='.docx')}

    def reader(found, kind):
        def read(source):
            upload = found.get(source['source_key'])
            if upload is None:
                return None
            if upload.size > MAX_TENDER_FILE_BYTES:
                raise RFTStructureError(f'The governing RFT {kind} exceeds the supported read size.')
            handle, _ = download_private_file(quote.deal, actor, upload.folder_key, f'radai-{upload.pk}')
            with handle:
                return handle.read()
        return read

    return extract_structure(sources, reader(uploads, 'PDF'), snapshot=snapshot, correction=correction,
                             read_docx=reader(word_uploads, 'Word file'))


def _proposal_structure(quote, actor, sources, snapshot, correction=None):
    """The proposal's order. Tailored engine (DEC-TP-004): with no known bid structure the build never
    stops; it follows the tender's own submission instructions, else the company standard order
    (RADAI_PROPOSAL_RULES §4), marked `derived` for the user to adjust."""
    from .rft_structure import RFTStructureError, derived_structure

    try:
        return _rft_structure(quote, actor, sources, snapshot, correction)
    except RFTStructureError as error:
        if correction or not tailored_engine_enabled():
            raise
        from .tender_analysis import current_analysis

        job = current_analysis(quote, snapshot, [source['source_key'] for source in sources])
        analysis = job.summary.get('analysis') if job else None
        excluded = set((analysis or {}).get('excluded_sources') or [])
        sources = [source for source in sources if source['source_key'] not in excluded]
        return derived_structure(sources, analysis, snapshot, error.message,
                                 config().get('standard_order') or [])


DERIVED_NOTICES = {
    'tender_instructions': 'No known bid structure was found ({reason}). The order below follows the items the '
                           "tender's submission instructions list. Check it and adjust it if needed.",
    'company_standard': 'No unambiguous submission order was read ({reason}). '
                        'The order below is the company standard order. Check it and adjust it if needed.',
    'reviewed': 'The order below is the order you adjusted ({reason}).',
}


def structure_notice(structure):
    """One sentence for the user about a derived order; '' for a tender's own bid structure."""
    derived = (structure or {}).get('derived')
    if not derived:
        return ''
    reason = str(structure.get('derived_reason') or '').rstrip('.')
    return DERIVED_NOTICES[derived].format(reason=reason or 'not stated')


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
                         ('Planned duration', f'{duration:f} months' if duration else ''),
                         ('Planned start', project.effective_date.isoformat() if project.effective_date else ''),
                         ('Planned completion', project.planned_end_date.isoformat() if project.planned_end_date else ''),
                         ('Scope summary', ' '.join((project.scope_summary or '').split())[:900])):
        if value:
            facts.append(f'{label}: {value}.')
    return {'id': 'PLAN-1', 'kind': 'planning', 'source': f'Planning project: {project.name}',
            'location': 'Bid preparation', 'text': ' '.join(facts), 'categories': ['submission', 'technical'],
            'duration_months': f'{duration:f}' if duration else None,
            'requirement': False, 'primary': True, 'name': project.name}, None


KOM_CATEGORIES = {
    'technical_qualification': ['qualification', 'technical'],
    'commercial_qualification': ['qualification', 'commercial'],
    'scope_assumption': ['technical', 'qualification'],
    'schedule': ['submission', 'technical'],
    'win_theme': ['technical'],
}


def kom_excerpts(quote):
    """Approved bid kick-off decisions as citable company facts: (excerpts, meta, finding code).

    Only the latest approved KOM revision is read; a draft is never used. The build already
    enforces access to the proposal and its opportunity.
    """
    from .kom import QUALIFICATION_TABLE, kick_off_state, proposal_decisions

    approved, draft = kick_off_state(quote.deal)
    if approved is None:
        return [], None, 'KOM_NOT_APPROVED' if draft else 'KOM_NOT_HELD'
    source = f'Bid kick-off meeting Rev {approved.revision}'
    excerpts = []
    for number, decision in enumerate(proposal_decisions(approved), 1):
        category = decision['category']
        excerpts.append({
            'id': f'KOM-{number}', 'kind': 'kom', 'source': source, 'location': f'Decision {number}',
            'text': decision['text'], 'categories': list(KOM_CATEGORIES.get(category, [])),
            'requirement': False, 'primary': True, 'name': source, 'kom_category': category,
            'kom_table': QUALIFICATION_TABLE.get(category, ''), 'reference': decision.get('reference') or '',
            'justification': decision.get('justification') or ''})
    meta = {'id': str(approved.pk), 'revision': approved.revision, 'decisions_used': len(excerpts),
            'draft_pending': draft}
    return excerpts, meta, 'KOM_DECISIONS_USED' if excerpts else 'KOM_NO_DECISIONS'


def _tender(quote, actor, selection, included=None, standard=True):
    """Tender requirements, sources and excerpts of the selection plus the governing partial sources.

    `included`, when given, receives the partly read bulletins and package TOR/SOW files added to
    the selection (see governing_partial_sources), so the build can report them.
    """
    from .proposal_workspace_service import Report, governing_partial_sources
    from .technical_proposal_authoring import excerpt_pool, gather_tender, standard_pool

    cfg = config()
    # gather_tender validates the analysis (access, freshness); this only reads its partly read files.
    report = Report.objects.filter(opportunity=quote.deal, requested_by=actor).first()
    added = governing_partial_sources(report, selection.source_keys) if report is not None else []
    if included is not None:
        included.extend(added)
    # Superseded requirements are already removed: drafting never sees a replaced clause as a requirement.
    requirements, sources, precedence = gather_tender(
        quote, actor, list(selection.source_keys) + [row['source_key'] for row in added])
    pool = excerpt_pool(requirements, sources, cfg['author']['max_excerpt_chars'])
    if not pool:
        raise ValidationError({'sources': 'The selected documents contain no readable tender text.'})
    return (requirements, sources, pool, standard_pool(cfg['templates']['standard_content']) if standard else [],
            precedence)


# --- API operations -----------------------------------------------------------------------

def _library_findings(issues):
    """Company Evidence Library findings (DEC-TP-003) in the build-finding format."""
    from .technical_proposal_authoring import finding

    return [finding(item['severity'], item['code'], item['message'])
            | ({'section': item['section']} if item.get('section') else {}) for item in issues]


def _require_enabled():
    if not engine_enabled():
        raise ValidationError({'builder': 'The standard proposal builder is not enabled.'})


def bid_evidence(quote, cfg, *, tailored, state=None, duplicates=None, issues=None):
    """(evidence {section key: [uploads]}, left out [uploads]): the files each section encloses.

    The build and Check before generating both use it, so both show the same files. Tailored builds
    (DEC-TP-004) add the approved Company Evidence Library documents at the tender items that ask for
    them and leave out every file made for another bid (RADAI_PROPOSAL_RULES §6); the item then gets
    its upload page. `duplicates` (dict) receives Office files skipped for their PDF, `issues` (list)
    the library findings.
    """
    from .proposal_evidence import evidence_uploads

    left_out = []
    if not tailored:
        return evidence_uploads(quote.deal, cfg, duplicates, issues), left_out
    from .proposal_supporting_documents import made_for_another_bid
    from .tailored_authoring import new_state

    state = new_state() if state is None else state
    evidence = evidence_uploads(quote.deal, cfg, duplicates, issues, tailored_state=state)
    # A shared item refers to its owner's documents instead of printing them again.
    for section in cfg['sections']:
        if section.get('shared_from') and section['key'] in evidence:
            owned = {row.sha256 for owner in section['shared_from'] for row in evidence.get(owner, [])}
            evidence[section['key']] = [row for row in evidence[section['key']] if row.sha256 not in owned]
    for key, rows in evidence.items():
        kept = []
        for row in rows:
            (left_out if made_for_another_bid(row, quote.deal) else kept).append(row)
        evidence[key] = kept
    return evidence, left_out


def past_bid_finding(left_out):
    from .technical_proposal_authoring import finding

    names = ', '.join(sorted({row.name for row in left_out}))
    return finding('WARN', 'PAST_BID_DOCUMENT_LEFT_OUT',
                   f"Not enclosed, because it was made for another bid: {names}. Upload this bid's "
                   f"version, or add the company document to the Company Evidence Library.")


def preview_plan(actor, quote_id):
    """Check before generating: what each section will be written from and which files it encloses,
    with the build's own file filter. No AI calls; only approved library files are added to the folders."""
    from proposal_engine.authored import section_label
    from .rft_structure import RFTStructureError, correction_sources, structure_config
    from .proposal_workspace_service import _quote
    from .technical_proposal_authoring import finding, is_primary_requirement, proposal_facts, select_excerpts

    _require_enabled()
    quote = _quote(actor, quote_id)
    selection, report, _ = _selection(quote, actor)
    from .proposal_supporting_documents import ensure_defaults

    # Only approved Company Evidence Library documents: no past-bid defaults (RADAI_PROPOSAL_RULES §6).
    ensure_defaults(quote.deal, actor, library_only=True)
    requirements, sources, pool, standard, precedence = _tender(quote, actor, selection)
    latest = quote.technical_proposal_versions.order_by('-version').first()
    meta = latest.content.get('build_meta', {}) if latest else {}
    correction = meta.get('rft_correction')
    if correction and correction['snapshot'] != report.snapshot:
        correction = None
    try:
        structure = _proposal_structure(quote, actor, sources, report.snapshot, correction)
    except RFTStructureError as error:
        return {'snapshot': report.snapshot, 'plan': [], 'findings': [
            finding('ERROR', 'RFT_STRUCTURE_UNRESOLVED', error.message)],
            'structure_error': error.message,
            'structure_sources': correction_sources(sources)}
    cfg = structure_config(config(), structure)
    library_issues = []
    from .tailored_authoring import UPLOAD_LINE, document_requests, new_state, required_documents

    state = new_state()
    tailored = tailored_engine_enabled()
    evidence, left_out = bid_evidence(quote, cfg, tailored=tailored, state=state, issues=library_issues)
    facts, provenance = proposal_facts(quote, pool, cfg, quote.technical_proposal_versions.count() + 1)
    plan, findings = [], [dict(item) for item in precedence['findings']]
    notice = structure_notice(structure)
    if notice:
        findings.append(finding('WARN', 'RFT_STRUCTURE_DERIVED', notice))
    if left_out:
        findings.append(past_bid_finding(left_out))
    findings += _library_findings(library_issues)
    for section in cfg['sections']:
        if section['kind'] == 'toc':
            continue
        entry = {'key': section['key'], 'label': section_label(section), 'kind': section['kind'], 'documents': [],
                 'parent': section.get('parent'), 'depth': section.get('depth', 1), 'rft': section.get('rft'),
                 'enclosed': [row.name for row in evidence.get(section['key'], [])]}
        if section['kind'] == 'authored':
            names = {}
            for part in section['parts']:
                for item in select_excerpts(part, pool, standard, cfg['author']['excerpt_budget_bytes']):
                    if item['kind'] == 'tender':
                        names[item['source']] = names.get(item['source'], 0) + 1
            entry['documents'] = [name for name, _ in sorted(names.items(), key=lambda pair: -pair[1])][:5]
            if not names and not section.get('shared_from'):   # a shared section prints its owners' text
                findings.append(finding('ERROR', 'SECTION_NO_SOURCE', f'{entry["label"]}: no tender text relates to this section'))
        if tailored and not section.get('shared_from') and section.get('handler') != 'tender_forms':
            requests = document_requests(section, required_documents(section), state)
            missing = [m[1] for b in requests if (m := UPLOAD_LINE.fullmatch(b['text']))]
            if missing and all(((row.result or {}).get('proposal_default') or {}).get('kind') == 'library'
                               for row in evidence.get(section['key'], [])):
                findings.append(finding('ERROR', 'EVIDENCE_REQUIRED',
                                        f"{section['title']}: {', '.join(missing)}") | {'section': section['key']})
        elif not tailored and section['kind'] == 'evidence' and not evidence.get(section['key']):
            findings.append(finding('ERROR', 'EVIDENCE_REQUIRED',
                                    f"{section['title']}: company evidence required "
                                    f"({', '.join(section.get('evidence') or [])})") | {'section': section['key']})
        plan.append(entry)
    if 'rft_number' not in facts:
        findings.append(finding('WARN', 'META_MISSING', 'Required fact `rft_number` could not be extracted'))
    return {
        'quote_id': str(quote.pk), 'quote_ref': (correction or {}).get('display_reference') or quote.deal.deal_code,
        'snapshot': report.snapshot,
        'template_version': TEMPLATE_VERSION, 'plan': plan, 'facts': provenance, 'findings': findings,
        'rft_structure': structure, 'structure_sources': correction_sources(sources),
        **({'structure_notice': notice, 'structure_sources': [
            {'key': source['source_key'], 'name': source.get('source_name') or source.get('source_path') or ''}
            for source in sources]} if notice else {}),
        'left_out': sorted({row.name for row in left_out}),
        'tender': {'documents': len(sources),
                   'requirements': sum(1 for item in requirements if is_primary_requirement(item)),
                   'bulletins': precedence['bulletins'],
                   'requirements_superseded': len(precedence['superseded'])},
    }


def _serialize_job(job):
    return {
        'id': str(job.pk), 'quote_id': str(job.quote_id), 'status': job.status,
        'section_key': job.section_key or None, 'attempts': job.attempts, 'error_code': job.error_code,
        'summary': {key: value for key, value in (job.summary or {}).items()
                    if key not in ('blocks', 'package_notes', 'approved_reference', 'field_values', 'analysis',
                                   'catalogued_requirements', 'precedence', 'read_sources', 'next_build',
                                   'dispatch_attempt_at', 'dispatch_error')},
        'result_version': job.result_version.version if job.result_version_id else None,
        'created_at': job.created_at.isoformat(), 'updated_at': job.updated_at.isoformat(),
    }


def _incomplete_sections(latest, report, selection):
    """Sections the AI provider left undrafted in the latest version because the account had no
    credit. Retrying them keeps every other section, its text and its approval."""
    meta = (latest.content.get('build_meta') or {}) if latest else {}
    incomplete = meta.get('ai_incomplete') or {}
    if not incomplete.get('sections') or latest.content.get('template_version') != TEMPLATE_VERSION:
        raise ValidationError({'retry_incomplete': 'The latest version has no sections left incomplete by the AI provider.'})
    if (latest.content.get('source_snapshot') != report.snapshot
            or set(latest.content.get('selected_source_keys') or []) != set(selection.source_keys)):
        raise ValidationError({'retry_incomplete': 'The tender selection changed. Generate a full new version.'})
    keys = {s.get('key') for s in latest.content.get('sections') or []}
    return [key for key in incomplete['sections'] if key in keys]


TAILORED_ON = {'1', 'true', 'yes', 'on'}


def tailored_engine_enabled():
    """The tailored proposal engine (DEC-TP-004) serves the Generate button.

    On when RADAI_TAILORED_PROPOSALS is not set, so a deployment never falls back to the older
    RFT-outline writer for lack of a variable. A set value turns it on only when it reads 1, true,
    yes or on (case and stray quotes ignored); any other value, the empty one included, turns it off.
    """
    import os

    value = os.environ.get('RADAI_TAILORED_PROPOSALS')
    if value is None:
        return True
    return value.strip().strip('"\'').strip().lower() in TAILORED_ON


def request_build(actor, quote_id, *, section_key='', reason='', author='', correction=None, package_notes=None,
                  retry_incomplete=False):
    """Commit a generation request (idempotent while one is active) and hand it to the worker.

    `author='deterministic'` drafts without AI (approved standard text and quoted tender clauses).
    `retry_incomplete` re-drafts only the sections the AI provider left incomplete for lack of
    credit; every other section keeps its text and approval.
    """
    from .proposal_workspace_service import _quote
    from .workflow import _audit

    _require_enabled()
    with transaction.atomic():
        quote = _quote(actor, quote_id, write=True, lock=True)
        active = ProposalBuildJob.objects.filter(quote=quote, status__in=('queued', 'running')).first()
        if active:
            return _serialize_job(active), False
        if quote.deal_id:
            from .request_routing import require_new_go
            require_new_go(quote.deal)   # EOI -> tender: a new Go before any build
        if quote.deal_id and not quote.technical_proposal_versions.exists():
            # A technical proposal only for requests that ask for one (request_routing.py);
            # a proposal already started keeps working.
            from .request_routing import require_technical_proposal
            require_technical_proposal(quote.deal)
        selection, report, _ = _selection(quote, actor)
        summary = {'author': author} if author == 'deterministic' else {}
        if tailored_engine_enabled():
            # DEC-TP-004: the Generate button writes the proposal from the tender (no copying), with
            # the AI writer unless the user chose "Generate without AI" (RADAI_PROPOSAL_RULES §11).
            summary.update({'tailored': True, 'author': 'deterministic' if author == 'deterministic' else 'ai'})
        if package_notes is not None:
            if section_key or not isinstance(package_notes, dict) or not reason:
                raise ValidationError({'package_notes': 'Supply a full-build reason for tender package corrections.'})
            summary['package_notes'] = package_notes
        if correction is not None:
            from .rft_structure import validate_correction

            summary['rft_correction'] = validate_correction(correction, report.snapshot)
            reason = correction['reason'].strip()
        if section_key:
            latest = quote.technical_proposal_versions.order_by('-version').first()
            if latest is None or section_key not in {s.get('key') for s in latest.content.get('sections') or []}:
                raise ValidationError({'section_key': 'Choose an existing proposal section.'})
        if retry_incomplete:
            if section_key or correction is not None or package_notes is not None:
                raise ValidationError({'retry_incomplete': 'Retry incomplete sections on its own.'})
            summary['retry_sections'] = _incomplete_sections(
                quote.technical_proposal_versions.order_by('-version').first(), report, selection)
            if not summary['retry_sections']:
                raise ValidationError({'retry_incomplete': 'The incomplete sections are no longer in the proposal.'})
            reason = reason or 'Retry of sections left incomplete by the AI provider'
        build = {'source_keys': list(selection.source_keys), 'source_snapshot': report.snapshot,
                 'section_key': section_key or '', 'reason': reason or '', 'summary': summary}
        analysis_first = False
        if summary.get('tailored'):
            from .tender_analysis import ANALYSIS_MODE, current_analysis

            # A large tender's analysis takes most of a job's time: it runs as its own job, saves its
            # result, then starts this build as a second job (each with its own lease and time limit).
            analysis_first = current_analysis(quote, report.snapshot, selection.source_keys) is None
        try:
            with transaction.atomic():
                if analysis_first:
                    job = ProposalBuildJob.objects.create(
                        quote=quote, requested_by=actor, source_keys=build['source_keys'],
                        source_snapshot=build['source_snapshot'], reason='Tender analysis (Generate)',
                        summary={'mode': ANALYSIS_MODE, 'confirmed_sources': [], 'next_build': build},
                    )
                else:
                    job = ProposalBuildJob.objects.create(quote=quote, requested_by=actor, **build)
        except IntegrityError:  # a concurrent request won the single active slot
            return _serialize_job(ProposalBuildJob.objects.get(quote=quote, status__in=('queued', 'running'))), False
        _audit(quote.deal, actor, 'technical_proposal_build_requested', reason=reason or '',
               data={'quote_id': str(quote.pk), 'job_id': str(job.pk), 'section_key': section_key or None,
                     **({'analysis_first': True} if analysis_first else {}),
                     **({'retry_sections': summary['retry_sections']} if retry_incomplete else {})})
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


def _evidence_additions(quote, content, key):
    from .proposal_evidence import EVIDENCE_PREFIX, attachment_record, evidence_section_keys

    cfg = version_config(content)
    if key not in evidence_section_keys(cfg) or not any(s['key'] == key for s in content['sections']):
        raise ValidationError({'section_key': 'Choose a section that accepts evidence.'})
    selected, _ = bid_evidence(quote, cfg, tailored=bool(content['build_meta'].get('tailored')))
    enclosed = {a.get('sha256') for s in content['sections'] for a in s.get('attachments') or []}
    additions = []
    for upload in selected.get(key, []):
        if upload.sha256 in enclosed or not str(upload.source_path or '').startswith(f'{EVIDENCE_PREFIX}{key}/'):
            continue
        record = attachment_record(upload)
        if not record.get('reuse_status') and not record.get('library'):
            additions.append(record)
    if not additions:
        raise ValidationError({'evidence': 'No new eligible section uploads. Check duplicates and document approval.'})
    return additions


def request_evidence_edit(actor, quote_id, section_key, payload):
    def prepare(latest):
        additions = _evidence_additions(latest.quote, latest.content, section_key)
        return {'evidence_additions': {item['id']: item['sha256'] for item in additions}}

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_section_edited', section_key)


def request_section_edit(actor, quote_id, section_key, payload):
    """Queue a reviewer's edit of one section: re-render the PDF from the edited blocks, no AI.

    Payload: expected_version, reason, and blocks and/or title. A generated page (cover, letter,
    compliance matrix) becomes a manual override; `reset: true` returns it to the generated page.
    """
    from .technical_proposal_authoring import GENERATED_KINDS, editable_section, validate_section_blocks, validate_title

    if not isinstance(payload, dict) or not {'expected_version', 'reason'} <= set(payload) \
            or set(payload) - {'expected_version', 'reason', 'blocks', 'title', 'reset'}:
        raise ValidationError({'detail': 'Provide expected_version, reason and blocks, title or reset.'})
    reset = payload.get('reset') is True
    if not reset and 'blocks' not in payload and 'title' not in payload:
        raise ValidationError({'detail': 'Provide the edited blocks or title.'})

    def prepare(latest):
        shown = with_generated_pages(latest.content, latest.version)
        section = next((s for s in shown.get('sections') or [] if s.get('key') == section_key), None)
        if section is None or (not editable_section(section) and not section.get('approved_text')):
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
            if section.get('rft'):
                raise ValidationError({'title': 'Use a reviewed RFT structure correction to change a tender title.'})
            change['title'] = validate_title(payload['title'])
        return change

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_section_edited', section_key)


def _issue_meta(issue, rendered):
    """The version's issue stage and its client-form state, as recorded in build_meta."""
    return {'issue': issue or {'stage': 'draft'},
            'open_forms': rendered.get('open_forms') or [],
            'signed_forms': [name for name, _ in rendered.get('signed_forms') or []]}


def _check_technical_output(content, pdf, docx):
    from proposal_engine.client_content import file_text
    from .tailored_authoring import technical_output_issues
    from .technical_proposal_authoring import finding

    requirements = content.get('requirement_matrix') or []
    meta = content['build_meta']
    issues = [f'{source}: client responses could not be separated from bidder questions.'
              for source in meta.get('unreadable_clarifications') or []]
    if any(r.get('client_answer') for r in requirements) or meta.get('missing_sections') or meta.get('open_forms'):
        import re
        outputs = {'PDF': file_text(pdf), 'Word': file_text(docx)}
        issues.extend(technical_output_issues(requirements, outputs))
        for label, text in outputs.items():
            text = ' '.join(text.lower().split())
            if meta.get('open_forms') and re.search(r'\b(?:the completed client forms|all forms are complete)\b', text):
                issues.append(f'{label}: completion claim conflicts with unanswered client forms.')
            if any('reference' in row.get('title', '').lower() for row in meta.get('missing_sections') or []):
                if re.search(r'\breference list (?:is )?(?:enclosed|attached)\b', text):
                    issues.append(f'{label}: reference list claimed as enclosed but still required.')
    meta['technical_issues'] = issues
    content['build_findings'] = [f for f in content['build_findings'] if f.get('code') != 'TECHNICAL_CONFLICT']
    content['build_findings'].extend(finding('ERROR', 'TECHNICAL_CONFLICT', issue) for issue in issues)
    _check_tender_fit(content)


FIT_CODES = {'INTERNAL_FILE_NAME_PRINTED', 'TENDER_WORDING_PASTED', 'CLIENT_NAME_INCONSISTENT'}


def _check_tender_fit(content):
    """The written text checked against the tender (proposal_engine.tender_fit): internal file names,
    pasted tender clauses, a client name the tender never uses. Each finding is on its section."""
    from proposal_engine.tender_fit import section_fit
    from .technical_proposal_authoring import finding

    context = (content.get('build_meta') or {}).get('fit_context')
    if not context:
        return
    found = section_fit(content.get('sections') or [], context)
    content['build_findings'] = [f for f in content['build_findings'] if f.get('code') not in FIT_CODES]
    for section in content.get('sections') or []:
        section['findings'] = [f for f in section.get('findings') or [] if f.get('code') not in FIT_CODES]
        for severity, code, message in found.get(section['key'], []):
            item = finding(severity, code, f"{section['title']}: {message}") | {'section': section['key']}
            section['findings'].append(item)
            content['build_findings'].append(item)


def finalize_blockers(content):
    """What stops "Finalize": every open field except those Finalize fills itself (stamp, signing
    date), every "Upload the …" page still printed, and every client form still open."""
    from proposal_engine.submission_document import field_settings
    from .company_evidence import invalid_enclosures

    meta = content.get('build_meta') or {}
    cfg = version_config(content)
    settings = field_settings(cfg)
    filled_at_finalize = {settings['stamp'], settings['issue_date']} - {None}
    placed = signing_placed(content)
    if not placed:   # placement OFF: the signing places are signed by hand after issue
        filled_at_finalize |= {settings['signature']} - {None}
    blockers = [f"Field {f.get('number') or ''} {f.get('section')}: {f['field']}".replace('  ', ' ')
                for f in meta.get('open_fields') or [] if f.get('field') not in filled_at_finalize]
    blockers += [f"Upload {m.get('title')} (item {', '.join(m.get('items') or [m.get('number') or ''])})"
                 for m in meta.get('missing_sections') or []]
    blockers += [f"Client form {f['form']}: {f['reason']}" for f in meta.get('open_forms') or []]
    blockers += meta.get('technical_issues') or []
    if meta.get('tailored'):
        blockers += [f"Review requirement {row['requirement_id']}: {row.get('compliance_status') or 'unresolved'}"
                     for row in content.get('compliance_matrix') or []
                     if row.get('release_required') and not row.get('release_resolved')]
    blockers += [f'Regenerate with current approved evidence: {title}'
                 for title in invalid_enclosures(content.get('sections') or [])]
    if placed and (settings['signature'] or settings['stamp']):   # switch ON: the stored assets are placed
        with tempfile.TemporaryDirectory() as workdir:
            signature, stamp = _signatory_artwork(cfg, workdir)
        if settings['signature'] and not signature:
            blockers.append(f"No signature is stored for {cfg['company'].get('signatory')} (switch ON)")
        if settings['stamp'] and not stamp:
            blockers.append(f"No company stamp is stored for {cfg['company'].get('signatory')} (switch ON)")
    return blockers


def request_finalize(actor, quote_id, payload):
    """Finalize a submission-order proposal: re-render it as "Rev. N" with the issue date on the
    cover, headers, letter and signing dates, and the stored company stamp. Refused while any
    other field, upload or client form is open. Payload: expected_version, reason, optional
    issue_date (YYYY-MM-DD, default today)."""
    from datetime import date

    if not isinstance(payload, dict) or not {'expected_version', 'reason'} <= set(payload) \
            or set(payload) - {'expected_version', 'reason', 'issue_date'}:
        raise ValidationError({'detail': 'Provide expected_version, reason and optionally issue_date.'})
    try:
        issue_date = date.fromisoformat(payload['issue_date']) if payload.get('issue_date') else date.today()
    except (TypeError, ValueError):
        raise ValidationError({'issue_date': 'Give the issue date as YYYY-MM-DD.'}) from None
    if abs((issue_date - date.today()).days) > 30:
        raise ValidationError({'issue_date': 'The issue date must be within 30 days of today.'})

    def prepare(latest):
        if not version_config(latest.content).get('submission_form'):
            raise ValidationError({'detail': 'Finalize applies to submission-order proposals.'})
        blockers = finalize_blockers(latest.content)
        if blockers:
            raise ValidationError({'detail': f'{len(blockers)} item(s) are still open; complete them before '
                                             f'finalizing.', 'open_items': blockers[:200]})
        previous = [value for value in QuoteTechnicalProposalVersion.objects.filter(
            quote_id=latest.quote_id, content__build_meta__issue__stage='final').values_list(
            'content__build_meta__issue__revision', flat=True) if isinstance(value, int)]
        revision = max(previous) + 1 if previous else 0
        return {'issue': {'stage': 'final', 'revision': revision, 'date': issue_date.isoformat(),
                          'finalized_by': str(actor.pk), 'finalized_at': timezone.now().isoformat()}}

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_finalized')


MAX_REFERENCE_BYTES = 30 * 1024 * 1024


def request_approved_reference(actor, quote_id, payload, data, name):
    """Queue the import of the bid team's approved draft (Word) as each section's approved text.

    Submission-order tenders only. The draft is split at its item dividers and matched to the
    current outline by number or title (proposal_engine.reference_import); every block is checked
    before anything is queued. The text is stored on the new version per section, where reviewers
    edit it; the layout (cover, contents, dividers, header, footer) stays the Rejlers template's.
    No AI, no tender access. Payload: expected_version, reason."""
    import hashlib

    from proposal_engine.reference_import import ReferenceImportError, split_reference
    from proposal_engine.rich_blocks import RichBlockError, validate_block

    if not isinstance(payload, dict) or set(payload) != {'expected_version', 'reason'}:
        raise ValidationError({'detail': 'Provide expected_version and reason.'})
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_REFERENCE_BYTES \
            or not str(name or '').casefold().endswith('.docx'):
        raise ValidationError({'file': 'Provide the approved draft as a Word (.docx) file of at most 30 MB.'})

    def prepare(latest):
        cfg = version_config(latest.content)
        if not cfg.get('submission_form'):
            raise ValidationError({'detail': 'Approved text is imported for submission-order tenders only.'})
        with tempfile.NamedTemporaryFile(suffix='.docx') as handle:
            handle.write(data)
            handle.flush()
            try:
                found, report = split_reference(handle.name, cfg['sections'])
                sections = {key: {'blocks': [validate_block(block) for block in value['blocks']],
                                  'divider': value['divider']} for key, value in found.items()}
            except (ReferenceImportError, RichBlockError, ValueError) as error:
                raise ValidationError({'file': f'The approved draft cannot be read: {error}'}) from None
        return {'approved_reference': {'sections': sections, 'source': {
                    'name': Path(str(name)).name[:200], 'sha256': hashlib.sha256(data).hexdigest()}},
                'import_report': [list(row) for row in report]}

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_text_imported')


def request_layout_edit(actor, quote_id, payload):
    """Queue a reviewer's header/footer change; every page is re-rendered (no AI)."""
    from proposal_engine.authored import template_layout
    from .technical_proposal_authoring import validate_layout

    if not isinstance(payload, dict) or set(payload) != {'expected_version', 'reason', 'layout'}:
        raise ValidationError({'detail': 'Provide expected_version, reason and layout.'})
    return _queue_edit(actor, quote_id, payload,
                       lambda latest: {'layout': validate_layout(template_layout(config()), payload['layout'])},
                       'technical_proposal_layout_edited')


def request_signing_setting(actor, quote_id, payload):
    """Switch signature and company stamp placement ON or OFF for the proposal (default OFF); every
    page is re-rendered (no AI) and later versions keep the setting. ON places only the signature
    and stamp stored in RADAI; OFF leaves the same spaces empty. Who switched it and when is kept
    with the setting. Payload: expected_version, reason, place (true/false)."""
    if not isinstance(payload, dict) or set(payload) != {'expected_version', 'reason', 'place'} \
            or not isinstance(payload['place'], bool):
        raise ValidationError({'detail': 'Provide expected_version, reason and place (true or false).'})

    def prepare(latest):
        if signing_placed(latest.content) == payload['place']:
            raise ValidationError({'place': f"Signature and stamp placement is already {'ON' if payload['place'] else 'OFF'}."})
        return {'signing': {'place': payload['place'], 'by': str(actor.pk), 'at': timezone.now().isoformat()}}

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_signing_changed')


def proposal_task(job_id):
    """The worker task for a job: a tender analysis has its own, longer time limit."""
    from .tasks import analyse_tender_for_proposal, build_technical_proposal

    mode = ProposalBuildJob.objects.filter(pk=job_id).values_list('summary__mode', flat=True).first()
    return analyse_tender_for_proposal if mode == 'tender_analysis' else build_technical_proposal


def _dispatch(job_id):
    now = timezone.now()
    with transaction.atomic():
        job = ProposalBuildJob.objects.select_for_update().filter(
            pk=job_id, status='queued', lease_until__isnull=True).first()
        if job is None:
            return False
        summary = dict(job.summary or {})
        previous = summary.get('dispatch_attempt_at')
        try:
            previous = timezone.datetime.fromisoformat(str(previous))
        except (TypeError, ValueError):
            previous = None
        if previous is not None and previous.tzinfo is None:
            previous = timezone.make_aware(previous)
        if previous is not None and (now - previous).total_seconds() < DISPATCH_RETRY_SECONDS:
            return False
        summary.update({
            'dispatch_attempt_at': now.isoformat(),
            'stage': 'dispatching',
            'message': 'Sending the proposal job to the worker queue',
        })
        summary.pop('dispatch_error', None)
        job.summary = summary
        job.save(update_fields=['summary', 'updated_at'])
    try:
        proposal_task(job_id).delay(str(job_id))
    except Exception as error:
        logger.warning(
            'Proposal job %s could not be dispatched (%s); the durable job remains retryable.',
            job_id, type(error).__name__,
        )
        with transaction.atomic():
            retry = ProposalBuildJob.objects.select_for_update().filter(
                pk=job_id, status='queued', lease_until__isnull=True).first()
            if retry is not None:
                retry.summary = {
                    **(retry.summary or {}),
                    'dispatch_error': type(error).__name__,
                    'stage': 'dispatch_retry',
                    'message': 'Worker queue unavailable; retrying automatically',
                }
                retry.save(update_fields=['summary', 'updated_at'])
        return False
    with transaction.atomic():
        dispatched = ProposalBuildJob.objects.select_for_update().filter(
            pk=job_id, status='queued', lease_until__isnull=True).first()
        if dispatched is not None:
            dispatched.summary = {
                **(dispatched.summary or {}),
                'stage': 'queued_for_worker',
                'message': 'Waiting for the proposal worker',
            }
            dispatched.summary.pop('dispatch_error', None)
            dispatched.save(update_fields=['summary', 'updated_at'])
    return True


def job_status(actor, quote_id, job_id):
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id)
    try:
        job = ProposalBuildJob.objects.select_related('result_version').get(pk=uuid.UUID(str(job_id)), quote=quote)
    except (ValueError, ProposalBuildJob.DoesNotExist):
        raise ValidationError({'job': 'This generation is unavailable.'})
    # Generate's analysis job leads to the build it started: a page following the job it was given
    # sees the build through to its version.
    following = (job.summary or {}).get('next_build_job')
    if job.status == 'succeeded' and following:
        job = ProposalBuildJob.objects.select_related('result_version').filter(pk=following, quote=quote).first() or job
    if (job.status == 'queued' and job.lease_until is None
            and not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False)):
        _dispatch(job.pk)
        job.refresh_from_db()
    elif (job.status == 'running' and job.lease_until is not None and job.lease_until <= timezone.now()
            and not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False)):
        _redispatch_expired(job.pk)
        job.refresh_from_db()
    return _serialize_job(job)


def _redispatch_expired(job_id):
    """A running job whose lease ran out (its attempt failed, or its worker stopped) goes back to the
    worker from the status poll, as dispatch_proposal_builds does on each Beat tick: the worker's
    claim retries it, or marks it failed once MAX_ATTEMPTS are spent. Without this, a server with
    no Beat process shows the last stage of a dead attempt for ever."""
    now = timezone.now()
    with transaction.atomic():
        job = ProposalBuildJob.objects.select_for_update().filter(
            pk=job_id, status='running', lease_until__lte=now).first()
        if job is None:
            return False
        summary = dict(job.summary or {})
        try:
            previous = timezone.datetime.fromisoformat(str(summary.get('dispatch_attempt_at')))
        except (TypeError, ValueError):
            previous = None
        if previous is not None and previous.tzinfo is None:
            previous = timezone.make_aware(previous)
        if previous is not None and (now - previous).total_seconds() < DISPATCH_RETRY_SECONDS:
            return False
        summary['dispatch_attempt_at'] = now.isoformat()
        job.summary = summary
        job.save(update_fields=['summary', 'updated_at'])
    try:
        proposal_task(job_id).delay(str(job_id))
    except Exception as error:
        logger.warning('Proposal job %s could not be re-dispatched (%s); Beat or the next poll retries it.',
                       job_id, type(error).__name__)
        return False
    return True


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
        seconds = ANALYSIS_LEASE_SECONDS if (job.summary or {}).get('mode') == 'tender_analysis' else LEASE_SECONDS
        job.lease_token, job.lease_until = uuid.uuid4(), now + timedelta(seconds=seconds)
        job.save(update_fields=['status', 'attempts', 'lease_token', 'lease_until', 'updated_at'])
        return job


class AIProviderUnavailable(Exception):
    """Every AI drafting call of a build failed at the AI service (credential, credit, outage)."""

    def __init__(self, error_code='ai_provider_unavailable'):
        super().__init__(error_code)
        self.error_code = error_code


AI_BILLING_JOB_ERROR = 'ai_provider_billing'
AI_BILLING_MESSAGE = ('Error: AI provider account has insufficient credit. '
                      'Action: Contact your administrator to add credits, then retry generation.')


def _finish(job, status, *, error_code='', summary=None, version=None):
    with transaction.atomic():
        updated = ProposalBuildJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(
            status=status, error_code=error_code, summary=summary or job.summary,
            result_version=version, lease_token=None, lease_until=None, updated_at=timezone.now(),
        )
    return bool(updated)


def _job_progress(job, stage, message):
    summary = {**(job.summary or {}), 'stage': stage, 'message': message}
    ProposalBuildJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(summary=summary)
    job.summary = summary


def run_build_job(job_id):
    """Claim and execute one generation. Safe to call repeatedly (lease + idempotent uploads)."""
    job = _claim(job_id)
    if job is None:
        return {'processed': False}
    from .rft_structure import RFTStructureError
    from .proposal_package_mapping import PackageMappingError
    from .tender_scope import TenderScopeIncomplete

    actor = job.requested_by
    from .tender_analysis import ANALYSIS_MODE

    if (job.summary or {}).get('mode') == ANALYSIS_MODE:
        return _run_analysis_job(job, actor)
    try:
        from .proposal_workspace_service import _quote

        quote = _quote(actor, job.quote_id, write=True)
        if (job.summary or {}).get('mode') == EDIT_MODE:
            content, rendered = _render_edit(quote, job)   # reviewer edit: no tender access, no AI
            if content is None:
                _finish(job, 'failed', error_code='version_changed')
                return {'processed': True, 'status': 'failed'}
        else:
            from .opportunity_analysis import refresh_legacy_docx

            selection, report, rows = _selection(quote, actor)
            if report.snapshot != job.source_snapshot or list(selection.source_keys) != list(job.source_keys):
                _finish(job, 'failed', error_code='selection_changed')
                return {'processed': True, 'status': 'failed'}
            refresh_legacy_docx(report, rows, actor)
            if (job.summary or {}).get('tailored'):
                # DEC-TP-004: written from the tender analysis; every copy channel refuses.
                from proposal_engine.inputs import tailored_run

                from .tender_analysis import ensure_analysis

                ensure_analysis(quote, actor, job)   # analysed once per tender selection, before writing
                _job_progress(job, 'write_sections', 'Writing source-linked proposal sections')
                with tailored_run():
                    content, rendered = _generate(quote, actor, job, report, selection)
            else:
                content, rendered = _generate(quote, actor, job, report, selection)
        _acceptance(content, rendered['pdf'])
        _rules_check(quote, content, rendered['pdf'], rendered.get('docx'))
        try:
            version_cfg = version_config(content)
            if version_cfg.get('submission_form'):
                # Separate submission files first, then the combined binder becomes the internal copy.
                content['build_meta']['sections_archive'] = _store_sections_archive(
                    quote, actor, job, content, rendered, version_cfg)
            with open(rendered['pdf'], 'rb') as handle:
                deliverable = _store_deliverable(quote, actor, job, handle, content)
            content['build_meta']['deliverable'] = deliverable
            content['build_meta']['word'] = _store_word(quote, job, rendered['docx'])
        finally:
            shutil.rmtree(Path(rendered['pdf']).parent, ignore_errors=True)
        review = _attach_for_review(quote, actor, job, deliverable)
        if review:
            content['build_findings'].append(review)
        if (job.summary or {}).get('mode') != EDIT_MODE:
            _push_planning_draft(quote, actor, content)
        scope = content.pop('_tender_scope', None)
        version = _record_version(quote, actor, job, content, scope=scope)
    except AIProviderUnavailable as error:
        _finish(job, 'failed', error_code=error.error_code)
        return {'processed': True, 'status': 'failed'}
    except PackageMappingError as error:
        _finish(job, 'failed', error_code='package_mapping_unresolved', summary={'message': str(error)})
        return {'processed': True, 'status': 'failed'}
    except TenderScopeIncomplete as error:
        _finish(job, 'failed', error_code='tender_package_basis_incomplete', summary={'message': str(error)})
        return {'processed': True, 'status': 'failed'}
    except RFTStructureError as error:
        _finish(job, 'failed', error_code='rft_structure_unresolved', summary={'message': error.message})
        return {'processed': True, 'status': 'failed'}
    except (PermissionDenied, ValidationError) as error:
        code = 'authority_changed' if isinstance(error, PermissionDenied) else 'invalid_selection'
        _finish(job, 'failed', error_code=code)
        return {'processed': True, 'status': 'failed'}
    except Exception:
        logger.exception('Technical proposal build %s failed; it will be retried', job.pk)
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
    if (job.summary or {}).get('retry_sections'):
        summary['retry_sections'] = job.summary['retry_sections']
    incomplete = (content.get('build_meta') or {}).get('ai_incomplete')
    if incomplete:
        # A version was saved (drafted and deterministic content is kept), but the AI provider
        # stopped the build: the job reports why so the page can show the administrator action.
        summary['incomplete'] = {'reason': incomplete['reason'], 'sections': len(incomplete['sections'])}
        _finish(job, 'succeeded', error_code=AI_BILLING_JOB_ERROR, summary=summary, version=version)
        return {'processed': True, 'status': 'succeeded', 'incomplete': incomplete['reason'], 'version': version.version}
    _finish(job, 'succeeded', summary=summary, version=version)
    return {'processed': True, 'status': 'succeeded', 'version': version.version}


def _run_analysis_job(job, actor):
    """A tender analysis (DEC-TP-004): stored in the job summary; no version, no folder update."""
    from proposal_engine.inputs import ProhibitedInput
    from .tender_analysis import AnalysisStageTimeout

    from .proposal_workspace_service import _quote
    from .tender_analysis import run_analysis

    try:
        quote = _quote(actor, job.quote_id, write=True)
        selection, report, _ = _selection(quote, actor)
        if report.snapshot != job.source_snapshot or list(selection.source_keys) != list(job.source_keys):
            _finish(job, 'failed', error_code='selection_changed')
            return {'processed': True, 'status': 'failed'}
        summary = run_analysis(quote, actor, job)
    except ProhibitedInput as error:   # a copy source was reached: a defect, never retried
        logger.error('Tender analysis %s reached a prohibited input: %s', job.pk, error)
        _finish(job, 'failed', error_code='prohibited_input', summary={**(job.summary or {}), 'message': str(error)})
        return {'processed': True, 'status': 'failed'}
    except (PermissionDenied, ValidationError) as error:
        code = 'authority_changed' if isinstance(error, PermissionDenied) else 'invalid_selection'
        _finish(job, 'failed', error_code=code)
        return {'processed': True, 'status': 'failed'}
    except AnalysisStageTimeout as error:
        _finish(job, 'failed', error_code='analysis_stage_timeout',
                summary={**(job.summary or {}), 'message': str(error), 'stage': error.stage})
        return {'processed': True, 'status': 'failed'}
    except Exception:
        logger.exception('Tender analysis %s failed; it will be retried', job.pk)
        ProposalBuildJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(
            error_code='analysis_failed', lease_until=timezone.now(), updated_at=timezone.now())
        return {'processed': True, 'status': 'retry'}
    build = (job.summary or {}).get('next_build')
    if not build:
        _finish(job, 'succeeded', summary=summary)
        return {'processed': True, 'status': 'succeeded'}
    return _start_build_after_analysis(job, actor, quote, summary, build)


def _start_build_after_analysis(job, actor, quote, summary, build):
    """Generate on a tender not yet analysed: the analysis job saves its result and starts the build
    as a second job in the same transaction (one active job per proposal). Following the analysis job
    leads to the build (job_status)."""
    from .workflow import _audit

    build_id = uuid.uuid4()
    summary = {**summary, 'next_build': build, 'next_build_job': str(build_id)}
    with transaction.atomic():
        if not _finish(job, 'succeeded', summary=summary):
            return {'processed': True, 'status': 'lost_lease'}
        ProposalBuildJob.objects.create(
            id=build_id, quote_id=job.quote_id, requested_by=actor, source_keys=build['source_keys'],
            source_snapshot=build['source_snapshot'], section_key=build['section_key'], reason=build['reason'],
            summary=build['summary'])
        _audit(quote.deal, actor, 'technical_proposal_build_after_analysis', reason=build['reason'],
               data={'quote_id': str(quote.pk), 'analysis_job_id': str(job.pk), 'job_id': str(build_id)})
        transaction.on_commit(lambda: _dispatch(build_id))
    return {'processed': True, 'status': 'succeeded', 'next_build_job': str(build_id)}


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
ARTIFACT_CHECKS = {'LEGACY_REFERENCE', 'UNRESOLVED_PROPOSAL_FIELD', 'INTERNAL_CONTENT_IN_PROPOSAL',
                   'PROPOSAL_RFT_MISMATCH', 'PROPOSAL_TITLE_MISMATCH', 'PROPOSAL_REVISION_MISMATCH',
                   'PROPOSAL_DATE_MISMATCH', 'PROPOSAL_MASTER_PROTECTED', 'PROPOSAL_MASTER_NOT_EDITABLE',
                   'PROPOSAL_FIGURE_MISSING', 'AUTHORED_OBJECT_LOST', 'TOC_PAGE_REFERENCE_UNVERIFIED',
                   'UNAPPROVED_HISTORICAL_ANNEX', 'UNAPPROVED_SIGNATURE_OR_STAMP', 'DUPLICATE_SUBMISSION_LETTER',
                   'PROPOSAL_IDENTITY_MISMATCH', 'PDF_ACCEPTANCE_FAILED',
                   # submission-order layout: re-reported by every render
                   'EVIDENCE_NOT_PLACED', 'SIGNATURE_NOT_STORED', 'STAMP_NOT_STORED', 'CLIENT_FORM_OPEN',
                   'SIGNING_REQUIRED', 'SIGNING_OFF'}


def _section_state(version, key):
    """What an edit is based on: a section's blocks, title and override, or the header/footer."""
    if not key:
        return version.content.get('layout_override')
    section = next((s for s in version.content.get('sections') or [] if s.get('key') == key), None)
    return section and (section.get('blocks'), section.get('custom_title'), bool(section.get('override')))


GENERATED_PAGE_KINDS = ('cover', 'letter', 'compliance')


def with_resolved_dates(content):
    """The workspace shows an open date field as the PDF prints it (proposal_engine.submission_document
    .build_fills): the version's date, its generation date or, once finalized, its issue date. The
    stored text keeps the field, so a later build dates it again."""
    import copy

    from proposal_engine.authored import fill_plain_blocks
    from proposal_engine.rich_blocks import fill_blocks, is_rich
    from proposal_engine.submission_document import field_settings

    if not isinstance(content, dict) or not (content.get('build_meta') or {}).get('tailored'):
        return content
    field = field_settings(version_config(content))['issue_date']
    day = content.get('issue_date') or (((content.get('build_meta') or {}).get('facts') or {}).get('date') or {}).get('value')
    if not field or not day:
        return content
    result = copy.copy(content)
    sections = []
    for section in content.get('sections') or []:
        blocks = section.get('blocks') or []
        if field in str(blocks):
            blocks = fill_blocks(blocks, {field: day}) if is_rich(blocks) else fill_plain_blocks(blocks, {field: day}, {})[0]
            section = {**section, 'blocks': blocks}
        sections.append(section)
    result['sections'] = sections
    return result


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
    cfg = version_config(content)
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
        elif section['override'] and key in (rendered.get('filled') or {}):
            section['blocks'] = rendered['filled'][key]   # placeholders filled from the letter's source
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
    from .proposal_evidence import evidence_uploads, materialize, pinned_evidence
    from .technical_proposal_authoring import finding, paragraph_records, revision_facts

    key = job.section_key
    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    base = QuoteTechnicalProposalVersion.objects.filter(quote=quote, version=job.summary.get('base_version')).first()
    if latest is None or base is None or _section_state(latest, key) != _section_state(base, key):
        return None, None
    content = copy.deepcopy(latest.content)
    from .company_evidence import invalid_enclosures

    issue = job.summary.get('issue') or {}
    issue_date = date.fromisoformat(issue['date']) if issue.get('date') else None
    if invalid_enclosures(content['sections'], max(timezone.localdate(), issue_date) if issue_date else None):
        raise ValidationError({'evidence': 'Company evidence is no longer valid. Generate a new proposal revision.'})
    cfg = version_config(content)
    kinds = {s['key']: s['kind'] for s in cfg['sections']}
    # Filled "[Insert …]" fields (apps.sales.proposal_fields): the item text of each section touched.
    filled = (job.summary.get('field_values') or {}).get('sections') or {}
    for section in content['sections']:
        if section['key'] in filled:
            section['blocks'] = filled[section['key']]
    inputs = _reviewer_inputs(content)
    current = next((s for s in content['sections'] if s['key'] == key), {}) if key else {}
    evidence_edit = job.summary.get('evidence_additions')
    if evidence_edit:
        if latest.pk != base.pk:
            return None, None
        additions = _evidence_additions(quote, content, key)
        if {item['id']: item['sha256'] for item in additions} != evidence_edit:
            raise ValidationError({'evidence': 'The selected evidence changed. Refresh before inserting it.'})
        current['attachments'] = [*(current.get('attachments') or []), *additions]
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
    signing = job.summary['signing'] if 'signing' in job.summary else content.get('signing') or {'place': False}
    drafted = {s['key']: {'blocks': edited if s['key'] == key else s.get('blocks') or []} for s in content['sections']
               if kinds.get(s['key']) in ('authored', 'evidence', 'not_applicable') or s.get('approved_text')}
    for name, entry in inputs.items():
        drafted.setdefault(name, {'blocks': []}).update(entry)
    for section in content['sections']:
        if section.get('approved_text') and section['key'] in drafted:
            drafted[section['key']]['approved'] = {'divider': section['approved_text'].get('divider')}
    imported = (job.summary.get('approved_reference') or {}).get('sections') or {}
    for name, value in imported.items():   # the bid team's approved draft, split per section
        drafted[name] = {'blocks': value['blocks'], 'approved': {'divider': value['divider']}}

    next_number = (QuoteTechnicalProposalVersion.objects.filter(quote=quote).aggregate(value=Max('version'))['value'] or 0) + 1
    facts = {name: item.get('value') for name, item in (content['build_meta'].get('facts') or {}).items()}
    current_revision = revision_facts(next_number, date.today(), rft_driven=bool(cfg.get('rft_driven')))
    facts.update(company=cfg['company']['name'], **current_revision)
    addressee_provenance = {}
    if cfg.get('rft_driven'):   # the letter's addressee follows the current EOI letter / CRM contact
        from .technical_proposal_authoring import letter_addressee

        addressee, addressee_provenance = letter_addressee(quote.deal)
        facts.update(addressee)
    tailored = bool(content['build_meta'].get('tailored'))
    if tailored:
        cfg = _tailored_render_setup(quote, cfg, facts, content)
    requirements = content.get('requirement_matrix') or []
    requirement_ids = {item['id'] for item in requirements}
    intelligence = (content.get('requirement_coverage') or {}).get('schema') == 'tender_intelligence_v1'
    # Other sections keep their requirement links; the edited section keeps its links while its
    # blocks still cite tender sources, plus any requirement it cites directly.
    still_cited = {c for block in edited for c in block.get('citations') or []}
    traceability, links = {}, {}
    for row in content.get('traceability_matrix') or []:
        for linked in row.get('sections') or []:
            rid = row['requirement_id']
            citations = set((row.get('section_citations') or {}).get(linked) or [])
            if linked == key and not evidence_edit:
                citations &= still_cited
            if evidence_edit or linked != key or (citations if intelligence else still_cited):
                traceability.setdefault(rid, set()).add(linked)
                links.setdefault(rid, {})[linked] = citations
    for citation in still_cited & requirement_ids:
        traceability.setdefault(citation, set()).add(key)
        links.setdefault(citation, {}).setdefault(key, set()).add(citation)
    responses = None
    if tailored:   # the edited text is checked again: answered only where it really responds (§14)
        from .tailored_authoring import check_responses

        responses = check_responses(requirements, drafted, cfg,
                                    {s['key']: s.get('attachments') or [] for s in content['sections']},
                                    facts.get('client'))
        traceability = {rid: set(row['sections']) for rid, row in responses.items() if row['sections']}
        links = {rid: {k: set() for k in keys} for rid, keys in traceability.items()}

    evidence = (pinned_evidence(quote.deal, content['sections']) if cfg.get('rft_driven') or evidence_edit
                else evidence_uploads(quote.deal, cfg))
    evidence_manifest = {s['key']: s.get('attachments') or [] for s in content['sections']}
    facts['archive_draft'] = any(item.get('reuse_status') == 'pending_approval'
                                 for items in evidence_manifest.values() for item in items)
    with tempfile.TemporaryDirectory(prefix='proposal_edit_') as workdir:
        from .proposal_figures import figure_images, with_images

        converter = Converter(Path(workdir) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
        drafted = with_images(drafted, figure_images(quote.deal, [v.get('blocks') for v in drafted.values()], workdir))
        attachments = {k: materialize(u, Path(workdir) / 'evidence' / k) for k, u in evidence.items() if u}
        from .proposal_company_templates import with_templates
        attachments = with_templates(cfg, evidence_manifest, attachments, workdir, facts)
        tender_forms = _tender_form_files(quote, job.requested_by, content['build_meta'].get('rft_correction'),
                                          cfg, workdir)
        facts.update(_issue_facts(cfg, workdir, job.summary.get('issue'), tailored=tailored,
                                  place=signing_placed({'signing': signing})))
        converter.allow_open_font_fallbacks = facts.get('issue_stage') != 'final'
        if tailored and facts.get('draft_status') and facts.get('issue_stage') != 'final':
            facts['status'] = facts['draft_status']
        try:
            rendered = render(cfg, facts, drafted, requirements, traceability, converter, workdir,
                              attachments=attachments, layout=layout, evidence_manifest=evidence_manifest,
                              tender_forms=tender_forms)
        finally:
            converter.close()
        rendered['findings'].extend(converter.font_findings())
        if issue.get('stage') == 'final' and rendered.get('missing'):
            raise ValidationError({'evidence': 'Required documents are missing. Complete the draft before finalizing.'})
        keep = Path(tempfile.mkdtemp(prefix='proposal_out_'))
        pdf, docx = keep / 'proposal.pdf', keep / 'proposal.docx'
        pdf.write_bytes(Path(rendered['pdf']).read_bytes())
        docx.write_bytes(Path(rendered['docx']).read_bytes())

    settled = EDIT_SETTLES
    if evidence_edit:
        settled = set() if rendered['excluded_evidence'] or any(
            item.get('key') == key for item in rendered.get('missing') or []) else {'EVIDENCE_REQUIRED'}
    findings = [f for f in content.get('build_findings') or []
                if not (f.get('section') == key and f.get('code') in settled)
                and not (f.get('severity') == 'INFO' and not f.get('section'))
                and f.get('code') not in ('LETTER_FROM_EOI', 'REQUIRED_SECTION_MISSING')   # re-reported below
                and not (cfg.get('rft_driven') and f.get('code') in ARTIFACT_CHECKS)]
    findings.extend(finding(s, c, m) for s, c, m in rendered['findings'])
    reference = (job.summary.get('approved_reference') or {}).get('source') or {}
    if key:
        label = dict(review_units(cfg)).get(key, key)
        findings.append(finding('INFO', 'SECTION_EDITED', f'{label}: {job.reason}') | {'section': key})
    elif imported:
        findings.append(finding('INFO', 'APPROVED_TEXT_IMPORTED',
                                f"Approved text for {len(imported)} sections from {reference.get('name')}: {job.reason}"))
    elif job.summary.get('issue'):
        issue = job.summary['issue']
        findings.append(finding('INFO', 'PROPOSAL_FINALIZED',
                                f"Issued as Rev. {issue['revision']} dated {issue['date']}: {job.reason}"))
    elif filled:
        record = job.summary['field_values']
        who = f" from {record['person']['name']} (Employee Master Data)" if record.get('person') else ''
        findings.append(finding('INFO', 'FIELDS_FILLED',
                                f"{len(record.get('filled') or [])} field(s) filled{who}: {job.reason}"))
    elif 'signing' in job.summary:
        findings.append(finding('INFO', 'SIGNING_SETTING_CHANGED',
                                f"Signature and stamp placement {'ON' if signing_placed(job.summary) else 'OFF'}: "
                                f"{job.reason}"))
    else:
        findings.append(finding('INFO', 'LAYOUT_EDITED', f'Header and footer: {job.reason}'))
    for section in content['sections']:
        section['pages'] = rendered['section_pages'].get(section['key'])
        previous_exclusions = content['build_meta'].get('excluded_evidence') or {}
        if any(previous_exclusions.get(item['id']) != rendered['excluded_evidence'].get(item['id'])
               for item in section.get('attachments') or []):
            section['approved'], section['status'] = False, 'draft'
            section['requirement_review_basis'] = None
        if section['key'] in filled:
            section['approved'], section['status'], section['requirement_review_basis'] = False, 'draft', None
            section['reviewer_edited'] = True   # the filled values are kept by later full rebuilds
            section['paragraphs'] = section['items'] = paragraph_records(section['key'], section['blocks'],
                                                                         requirement_ids)
        if section['key'] in imported:
            section['blocks'] = imported[section['key']]['blocks']
            section['approved_text'] = {**reference, 'divider': imported[section['key']]['divider'],
                                        'imported_by': job.requested_by_id and str(job.requested_by_id),
                                        'imported_at': timezone.now().isoformat(), 'job_id': str(job.pk)}
            section['approved'], section['status'], section['requirement_review_basis'] = False, 'draft', None
            section['paragraphs'] = section['items'] = paragraph_records(section['key'], section['blocks'],
                                                                         requirement_ids)
        if key and section['key'] == key:
            if 'blocks' in job.summary and not job.summary.get('reset'):
                section['blocks'] = edited
                section['reviewer_edited'] = True   # kept by later full rebuilds
            elif job.summary.get('reset'):
                section.pop('reviewer_edited', None)
            section['findings'] = [f for f in findings if f.get('section') == key]
            section['approved'], section['status'] = False, 'draft'
            section['requirement_review_basis'] = None
            if intelligence:
                section['requirement_ids'] = sorted(rid for rid, keys in traceability.items() if key in keys)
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
    content['signing'] = signing
    content['traceability_matrix'] = _mapping_records(traceability, links)
    if intelligence:
        from .tender_requirement_intelligence import update_matrix

        update_matrix(content, traceability, content['compliance_matrix'], responses=responses)
    else:
        for row in content.get('compliance_matrix') or []:
            where = sorted(traceability.get(row.get('requirement_id')) or [])
            row.update({'proposal_section': where[0] if where else '', 'sections': where,
                        'compliance_status': 'Addressed' if where else 'To be confirmed',
                        'evidence_reference': [row['requirement_id']] if where else []})
        content['requirement_coverage'] = {**(content.get('requirement_coverage') or {}), 'addressed': len(traceability)}
    content['issue_date'] = facts['date']
    if cfg.get('rft_driven'):
        content['build_meta']['facts'].update({key: {'value': value, 'source': 'Proposal workspace revision'}
                                               for key, value in current_revision.items()})
        content['build_meta']['facts'].update(addressee_provenance)
    content['build_meta'] = {**content['build_meta'], 'job_id': str(job.pk),
                             'edited_section': key or ('finalize' if job.summary.get('issue') else
                                                       'fields' if filled else 'layout'),
                             'evidence_pages': rendered['evidence_pages'],
                             'excluded_evidence': rendered['excluded_evidence'],
                             'missing_sections': rendered.get('missing') or [],
                             'open_fields': rendered.get('open_fields') or [],
                             **_issue_meta(job.summary.get('issue'), rendered)}
    content['build_findings'] = findings
    if tailored:
        from .tailored_authoring import requirement_trace

        content['build_meta']['requirement_trace'] = requirement_trace(
            cfg, drafted, evidence_manifest, content['build_meta']['missing_sections'])
        _check_technical_output(content, pdf, docx)
    content['publication_validation'] = {'ready': False, 'blockers': []}
    return content, {'pdf': pdf, 'docx': docx, 'original_forms': rendered.get('original_forms') or [],
                     'signed_forms': rendered.get('signed_forms') or [], 'word_pdf': 'open_fields' in rendered}


REFERENCE_DIR = Path(__file__).resolve().parents[2] / 'private' / 'proposal-references'


def _reference_texts(quote):
    """The originality references (RADAI_PROPOSAL_RULES §12, §14): the approved sample and real old
    Rejlers proposals kept privately on the server (never committed, never a source). Comparison only.
    Proposals RADAI generated itself are not references: they share the company's own method wording
    by design, so comparing with them reports the method, not copied text (generic wording is found by
    the language check instead)."""
    from proposal_engine.readers import file_text

    references = []
    for path in sorted(REFERENCE_DIR.glob('*')) if REFERENCE_DIR.is_dir() else []:
        if path.suffix.lower() not in ('.pdf', '.docx'):
            continue
        cache = path.with_name(path.name + '.cache.txt')
        if not cache.exists() or cache.stat().st_mtime < path.stat().st_mtime:
            try:
                cache.write_text(str((file_text(str(path)) or {}).get('text') or ''), encoding='utf-8')
            except Exception:   # an unreadable reference is skipped, never fatal to a build
                continue
        references.append((path.stem, cache.read_text(encoding='utf-8')))
    return references


def _rules_check(quote, content, pdf_path, docx_path=None):
    """RADAI_PROPOSAL_RULES §14 on the delivered PDF; the result and one finding per area go on the
    review screen. A failure never stops the draft: it is listed for people and fixed by rebuilding."""
    from docx import Document

    from proposal_engine import rules_check
    from proposal_engine.authored import other_client_names
    from proposal_engine.convert import requested_fonts

    from .technical_proposal_authoring import finding

    try:
        cfg = version_config(content)
        templates = cfg.get('templates') or {}
        names = [templates.get(key) for key in ('submission_layout', 'body', 'cover', 'divider', 'letter')]
        fonts = set()
        for name in names:
            if name and Path(name).is_file():
                fonts |= requested_fonts(name)
        layout = templates.get('submission_layout') if cfg.get('submission_form') else templates.get('body')
        margins = None
        if layout and Path(layout).is_file():
            section = Document(layout).sections[0]
            margins = (section.left_margin.pt, section.right_margin.pt)
        body_pages = sorted({page for s in content.get('sections') or []
                             if s.get('kind') in ('authored', 'not_applicable') and not s.get('attachments')
                             and s.get('pages') for page in range(s['pages'][0], s['pages'][1] + 1)})
        page_map = [{'page': page, 'editable': True} for page in body_pages]
        facts = {key: (value or {}).get('value') for key, value in
                 ((content.get('build_meta') or {}).get('facts') or {}).items() if isinstance(value, dict)}
        facts['client'] = facts.get('client') or content.get('client_name')
        # What the tender itself gives: requirements, title, facts and its package register.
        packages = (content.get('build_meta') or {}).get('packages') or []
        tender = ' '.join([str(r.get('requirement_text') or '') for r in content.get('requirement_matrix') or []]
                          + [str(value or '') for value in facts.values()]
                          + [str(content.get('opportunity_title') or '')]
                          + [f"{p.get('code') or ''} {p.get('title') or ''}" for p in packages if isinstance(p, dict)])
        from .tailored_authoring import METHODS

        method_text = ' '.join(path.read_text(encoding='utf-8') for path in sorted(METHODS.glob('*.json')))
        result = rules_check.run(content, cfg, pdf_path, docx_path=docx_path, page_map=page_map, template_fonts=fonts, margins_pt=margins,
                                 references=_reference_texts(quote), tender_text=tender,
                                 other_clients=other_client_names(facts, cfg), findings=content.get('build_findings') or [],
                                 method_text=method_text, client=facts.get('client') or '')
    except Exception as error:   # the check never stops a draft; its failure is shown
        logger.exception('Rules check failed')
        result = {'label': rules_check.LABEL, 'passed': False,
                  'checks': {area: {'pass': False, 'detail': f'not run: {type(error).__name__}', 'items': []}
                             for area in rules_check.AREAS}}
    content['rules_check'] = rules_check.summary_json(result)
    content['build_findings'] = [f for f in content.get('build_findings') or []
                                 if not str(f.get('code') or '').startswith('RULES_')] + [
        finding(severity, code, message) for severity, code, message in rules_check.findings_of(result)]


def _mapping_records(traceability, links):
    return [{'requirement_id': rid, 'sections': sorted(keys), 'result': 'mapped',
             'section_citations': {key: sorted(citations) for key, citations in links.get(rid, {}).items()}}
            for rid, keys in sorted(traceability.items())]


def _company_template_findings(cfg, manifest, enclosed):
    """Organization chart: Check (not blocking, user decision 2026-12-14) that the template's
    nominated persons are still to be assigned; INFO: which other-bid copy a template stands in for."""
    from .proposal_company_templates import HSE_QUESTIONNAIRE_TEMPLATE, ORG_CHART_TEMPLATE, section_key, unassigned_positions
    from .technical_proposal_authoring import finding

    found = []
    key = section_key(cfg, HSE_QUESTIONNAIRE_TEMPLATE.role)
    if HSE_QUESTIONNAIRE_TEMPLATE.id in enclosed and key is not None:
        title = next(section['title'] for section in cfg['sections'] if section['key'] == key)
        replaced = enclosed[HSE_QUESTIONNAIRE_TEMPLATE.id]
        found.append(finding('INFO', 'HSE_QUESTIONNAIRE_TEMPLATE_USED',
                             f"{title}: the company HSE Bid Technical Evaluation Questionnaire is enclosed with the "
                             f"Contract Title set to this tender's title; its other entries are as signed"
                             f"{' (in place of ' + ', '.join(replaced) + ' from another bid)' if replaced else ''}. "
                             f"Upload this bid's own questionnaire in the Proposal folder to replace it.")
                     | {'section': key})
    key = section_key(cfg, ORG_CHART_TEMPLATE.role)
    if ORG_CHART_TEMPLATE.id not in enclosed or key is None:
        return found
    replaced = enclosed[ORG_CHART_TEMPLATE.id]
    title = next(section['title'] for section in cfg['sections'] if section['key'] == key)
    positions = unassigned_positions(cfg)
    if positions:
        found.append(finding('WARN', 'ORG_CHART_NOMINATIONS_PENDING',
                             f"{title}: the Project Organization Chart (company template) lists {len(positions)} "
                             f"positions as \"To be assigned\" ({', '.join(positions[:4])}{', …' if len(positions) > 4 else ''}). "
                             f"Nominate the persons, or upload this bid's own chart in the Proposal folder.")
                     | {'section': key})
    if replaced:
        found.append(finding('INFO', 'ORG_CHART_TEMPLATE_USED',
                             f"{title}: the company Project Organization Chart template is enclosed in place of "
                             f"{', '.join(replaced)} (from another bid).") | {'section': key})
    return found


def _replace_instruction(items):
    """What clears a document from another bid: there is no reuse approval, only replacement.
    A default supporting document lives in its topic folder of the Proposal folder (a new version
    of the file there is this bid's own); a historical copy was uploaded in the section (removable)."""
    defaults = [item['name'] for item in items if str(item.get('origin') or '').startswith('Default supporting documents')]
    archived = [item['name'] for item in items if item['name'] not in defaults]
    parts = []
    if defaults:
        parts.append(f"{', '.join(defaults)} {'is' if len(defaults) == 1 else 'are'} from another bid. Upload this "
                     f"bid's version as a new version of the file in the Proposal folder (2. Technical Proposal).")
    if archived:
        parts.append(f"{', '.join(archived)} {'is a historical copy' if len(archived) == 1 else 'are historical copies'}"
                     f" from another bid. Remove {'it' if len(archived) == 1 else 'them'} here and upload this bid's document.")
    return ' '.join(parts)


AI_SPEND_SOURCE = 'technical-proposal'


def _record_ai_spend(calls, actor, job):
    """Each provider request of the build that reported tokens becomes one AISpend row (source
    `technical-proposal`, request id = build job), with no enterprise project. Never stops a build."""
    try:
        from apps.ai_budget.services import record

        for row in calls:
            if not (row['input_tokens'] or row['output_tokens']):
                continue
            record(project=None, user=actor, provider=row['provider'], model=row['model'],
                   usage={'input_tokens': row['input_tokens'], 'output_tokens': row['output_tokens'],
                          'cost_usd': row['cost_usd']},
                   source=AI_SPEND_SOURCE, request_id=str(job.pk))
    except Exception:  # noqa: BLE001 - accounting must never break a build
        logger.exception('AI spend could not be recorded for proposal build %s', job.pk)


def _generate(quote, actor, job, report, selection):
    """Draft (all sections, or one section reusing the latest version) and render the PDF."""
    from proposal_engine.authored import render, review_units
    from proposal_engine.convert import Converter
    from .technical_proposal_authoring import draft_section, finding, paragraph_records, proposal_facts

    from .rft_structure import RFTStructureError, structure_config
    from .technical_proposal_authoring import excerpt_pool, is_primary_requirement, package_register
    from .tender_requirement_intelligence import catalogue, source_coverage, update_matrix
    from .proposal_supporting_documents import ensure_defaults

    tailored = bool((job.summary or {}).get('tailored'))
    analysis_job = None
    if tailored:
        _job_progress(job, 'prepare_build', 'Preparing proposal structure, methods and evidence')
        from .tender_analysis import current_analysis

        analysis_job = current_analysis(quote, job.source_snapshot, job.source_keys)
        if not analysis_job:
            from .rft_structure import RFTStructureError

            raise RFTStructureError('The tender analysis has changed. Analyse the selected sources again.')
    # Tailored builds (DEC-TP-004): only the approved Company Evidence Library, never past-bid defaults.
    ensure_defaults(quote.deal, actor, library_only=tailored)
    included_partial = []
    cached = (analysis_job.summary or {}) if tailored and analysis_job else {}
    if cached.get('catalogued_requirements') and cached.get('read_sources') and cached.get('precedence'):
        requirements = cached['catalogued_requirements']
        sources = cached['read_sources']
        precedence = cached['precedence']
        pool = excerpt_pool(requirements, sources, config()['author']['max_excerpt_chars'])
        standard = []
        _job_progress(job, 'reuse_analysis', 'Reusing the completed source catalogue')
    else:
        requirements, sources, pool, standard, precedence = _tender(
            quote, actor, selection, included_partial, standard=not tailored)
    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    prior_meta = (latest.content.get('build_meta') or {}) if latest else {}
    correction = (job.summary or {}).get('rft_correction') or prior_meta.get('rft_correction')
    if correction and correction['snapshot'] != job.source_snapshot:
        correction = None
    structure = _proposal_structure(quote, actor, sources, job.source_snapshot, correction) if tailored else \
        _rft_structure(quote, actor, sources, job.source_snapshot, correction)
    from .rft_structure import same_outline

    # Sections this build re-drafts; every other section is copied from the latest version
    # (empty: a full build re-drafts everything).
    targets = set((job.summary or {}).get('retry_sections') or ([job.section_key] if job.section_key else []))
    if targets and not same_outline(structure, prior_meta.get('rft_structure')):
        raise RFTStructureError('The governing technical bid structure changed. Generate a full new version.')
    cfg = structure_config(config(), structure)
    carried = _approved_text_version(quote, latest, structure) if cfg.get('submission_form') and not tailored else None
    if carried is not None:
        from .rft_structure import with_upload_pages

        cfg = with_upload_pages(cfg, carried.content)   # the approved text is carried (see below)
    if (job.summary or {}).get('author') == 'deterministic' or tailored:
        import copy
        cfg = copy.deepcopy(cfg)
        cfg['author']['mode'] = 'deterministic'   # no AI for this build
    letter_scope_text = None   # tailored AI mode: the AI writer's letter paragraph (below), kept for re-renders
    if tailored:
        from .tailored_authoring import new_state
        tailored_analysis = analysis_job.summary['analysis']
        # The approved Rejlers letter wording (company configuration) with this tender's paragraph.
        approved_letter = list(cfg['letter']['paragraphs'])
        _tailored_letter_texts(cfg, tailored_analysis, approved_letter, quote.client.company_name)
        tailored_state = new_state()   # one upload request per document; library placements
    requirements, audit = catalogue(requirements, precedence['superseded'], cfg, package_register(pool),
                                    is_primary_requirement)
    if tailored:
        from .tender_requirement_intelligence import reconcile_analysis

        reconcile_analysis(requirements, tailored_analysis, cfg['sections'], quote.client.company_name)
    source_ledger = source_coverage(sources)
    pool = excerpt_pool([row for row in requirements if row['candidate_outcome'] == 'validated'], sources,
                        cfg['author']['max_excerpt_chars'])
    requirement_ids = {item['id'] for item in requirements}
    next_number = (QuoteTechnicalProposalVersion.objects.filter(quote=quote).aggregate(value=Max('version'))['value'] or 0) + 1
    facts, provenance = proposal_facts(quote, pool, cfg, next_number)
    if tailored:
        from .tailored_authoring import tailored_facts

        crm_title = facts.get('tender_title')
        facts.update(tailored_facts(quote, tailored_analysis, facts))   # addressee and the draft's revision
        facts['_tailored'] = True   # renderer: dividers for main items, each subject printed once
        facts['_reference_list'] = (cfg.get('company') or {}).get('reference_list') or ''
        # The tender's own wording: method lines naming work it never mentions are left out (§14).
        facts['_tender_text'] = ' '.join([str(row.get('requirement_text') or row.get('text') or '')
                                          for row in requirements] + [str(facts.get('tender_title') or '')])
        if facts.get('tender_title') != crm_title:   # the tender's own title, as the analysis verified it
            title = (tailored_analysis.get('governing') or {}).get('title') or {}
            provenance['tender_title'] = {'value': facts['tender_title'],
                                          'source': title.get('source') or 'Tender documents (verified tender analysis title)',
                                          'location': title.get('location') or ''}
        _governing_duration(tailored_analysis, facts, provenance)
    if (correction or {}).get('display_reference'):
        # The bid team's printed bid number (cover, letters, headers, file names); the RADAI
        # opportunity code stays the internal identifier.
        facts['quote_ref'] = correction['display_reference']
        provenance['quote_ref'] = {'value': facts['quote_ref'],
                                   'source': f'Reviewed RFT correction (internal RADAI code {quote.deal.deal_code})'}
    if (correction or {}).get('tender_title'):
        # The full title as the tender states it (cover, letter subject), recorded by the reviewer.
        facts['tender_title'] = correction['tender_title']
        provenance['tender_title'] = {'value': facts['tender_title'], 'source': 'Reviewed RFT correction (tender title)'}
    if (correction or {}).get('tender_reference'):
        facts['tender_reference'] = correction['tender_reference']
        provenance['tender_reference'] = {'value': facts['tender_reference'],
                                          'source': 'Reviewed RFT correction (printed tender reference)'}
    # Cover logos: the ICV logo is printed for UAE tenders only.
    facts['client_country'] = str(getattr(quote.client, 'country', '') or '')
    facts['_submission_form'] = bool(cfg.get('submission_form'))
    facts['_requirements'] = requirements
    from .technical_proposal_authoring import ProviderStop

    facts['_provider_stop'] = ProviderStop()   # AI provider out of credit: no further calls this build
    from proposal_engine.build_info import code_identity

    # Which code builds this version: written into the PDF metadata and the version record.
    facts['_build_identity'] = identity = code_identity()
    if identity['stale_files']:
        build_code_findings = [finding('ERROR', 'ENGINE_CODE_STALE',
                                       f"The generator changed after this worker started ({identity['process_started']}): "
                                       f"{', '.join(identity['stale_files'][:5])}. Restart the worker and generate again.")]
    else:
        build_code_findings = []
    from .proposal_package_mapping import governing_packages, resolve_package_notes

    package_notes = (job.summary or {}).get('package_notes')
    same_tender = (latest and latest.content.get('source_snapshot') == job.source_snapshot
                   and set(latest.content.get('selected_source_keys') or []) == set(job.source_keys))
    if prior_meta.get('package_notes') and not same_tender and targets:
        raise RFTStructureError('The tender sources for the package mapping changed. Generate a full new version.')
    if package_notes is None and same_tender:
        package_notes = prior_meta.get('package_notes')
    facts['_governing_packages'] = governing_packages(pool, package_notes or ())
    from .tender_scope import build_scope, tender_package_basis

    facts['_tender_basis'] = tender_package_basis(facts, provenance, facts['_governing_packages'], cfg)
    if package_notes:
        facts['_package_mapping'] = resolve_package_notes(package_notes, facts['_governing_packages'])
    if tailored:
        from .tailored_authoring import tailored_packages

        # Each package read from its own scope document: the scope and deliverables writers use it.
        facts['_tailored_packages'] = tailored_packages(sources, tailored_analysis, facts,
                                                        register=facts['_governing_packages'])
        _job_progress(job, 'write_sections', f'Writing {len(cfg["sections"])} proposal section(s)')
    prior = {s['key']: s for s in (latest.content.get('sections') or [])} if (
        targets and latest and latest.content.get('template_version') == TEMPLATE_VERSION) else {}
    # Reviewer titles, generated-page overrides and header/footer survive every regeneration.
    same_template = bool(latest and latest.content.get('template_version') == TEMPLATE_VERSION)
    # A section the reviewer edited keeps the reviewer's text on every rebuild of the same tender
    # structure; only a rebuild of that section itself (Regenerate) drafts it again.
    reviewer_edited = {s['key']: s for s in (latest.content.get('sections') or [])
                       if s.get('reviewer_edited') and s['key'] not in targets} if (
        same_template and structure == prior_meta.get('rft_structure')) else {}
    # A section the reviewer approved keeps its text and approval the same way (a new version
    # drafts only what is not settled).
    approved_kept = {s['key']: s for s in (latest.content.get('sections') or [])
                     if s.get('approved') and s.get('kind') not in GENERATED_PAGE_KINDS and s['key'] not in targets
                     and s['key'] not in reviewer_edited} if (
        same_template and structure == prior_meta.get('rft_structure')) else {}
    inputs = _reviewer_inputs(latest.content) if same_template else {}
    # The RFT controls document titles. Carry only existing cover/letter overrides and
    # inputs from the identical structure.
    inputs = {key: value for key, value in inputs.items()
              if key in {'cover', 'letter'} or structure == prior_meta.get('rft_structure')}
    edited_pages = set()
    if tailored:
        # DEC-TP-004: a cover or letter override is kept only when a reviewer edited it in this
        # proposal; an imported one (approved-draft import) gives way to the Rejlers letter template.
        edited_pages = {s['key'] for s in ((latest.content.get('sections') or []) if latest else [])
                        if s['key'] in {'cover', 'letter'} and s.get('override') and s.get('reviewer_edited')}
        inputs = {key: value for key, value in inputs.items() if key not in {'cover', 'letter'} or key in edited_pages}
    for key, value in inputs.items():
        if key not in {'cover', 'letter'}:
            value.pop('title', None)
    layout = latest.content.get('layout_override') if same_template else None
    signing = (latest.content.get('signing') if latest else None) or {'place': False}   # a person's ON/OFF switch

    from .proposal_evidence import attachment_record, materialize
    from .proposal_supporting_documents import company_personnel_disciplines

    duplicate_evidence, library_issues = {}, []
    evidence, past_bid = bid_evidence(quote, cfg, tailored=tailored, state=tailored_state if tailored else None,
                                      duplicates=duplicate_evidence, issues=library_issues)
    evidence_manifest = {key: [attachment_record(upload) for upload in uploads] for key, uploads in evidence.items()}
    # Company templates (organization chart, HSE questionnaire) stand in for another bid's copy (2026-12-14).
    from .proposal_company_templates import apply_templates
    # Tailored builds enclose no earlier bid's filled-in templates (another project's HSE plan, names).
    enclosed_templates = {} if tailored else apply_templates(cfg, evidence, evidence_manifest)
    facts['archive_draft'] = any(item.get('reuse_status') == 'pending_approval'
                                 for items in evidence_manifest.values() for item in items)
    drafted, excerpts_used = {}, set()
    findings = [finding(item['severity'], item['code'], item['message']) for item in precedence['findings']]
    findings += build_code_findings
    if past_bid:
        findings.append(past_bid_finding(past_bid))
    if structure_notice(structure):   # no known bid structure: the derived order, for the user to check
        findings.append(finding('WARN', 'RFT_STRUCTURE_DERIVED', structure_notice(structure)))
    findings += _library_findings(library_issues)
    findings += _company_template_findings(cfg, evidence_manifest, enclosed_templates)
    if prior_meta.get('package_notes') and not same_tender and not package_notes:
        findings.append(finding('WARN', 'PACKAGE_MAPPING_SOURCE_CHANGED',
                                'The tender selection changed. Recheck the package wording and deliverable mappings.'))
    if correction:
        findings.append(finding('INFO', 'RFT_STRUCTURE_CORRECTED', correction['reason']))
    for section in cfg['sections']:
        key = section['key']
        section_evidence = evidence_manifest.get(key, [])
        pending_items = [item for item in section_evidence if item.get('reuse_status') == 'pending_approval']
        pending = [item['name'] for item in pending_items]
        if (section.get('evidence_role') in {'resources', 'hse'}
                and any(item.get('reuse_status') == 'company_reference' for item in section_evidence)
                and not any(not item.get('reuse_status') for item in section_evidence)):
            findings.append(finding('ERROR', 'PROJECT_EVIDENCE_REQUIRED',
                                    f"{section['title']}: current-bid supporting evidence is required alongside the company references.")
                            | {'section': key})
        if pending and section['kind'] != 'letter':
            findings.append(finding('ERROR', 'HISTORICAL_EVIDENCE_APPROVAL_REQUIRED',
                                    f"{section['title']}: {_replace_instruction(pending_items)}")
                            | {'section': key})
            if section.get('evidence_role') == 'schedule':
                period = (provenance.get('completion_period') or {}).get('value') or 'unconfirmed'
                findings.append(finding('ERROR', 'HISTORICAL_SCHEDULE_BASELINE_UNRESOLVED',
                                        f'Tender completion period: {period}. Reconcile the enclosed archived schedule with the governing tender and current dates.')
                                | {'section': key})
    readable = {source['source_key'] for source in source_ledger if source['outcome'] == 'complete'}
    if set(selection.source_keys) - readable:
        findings.append(finding('ERROR', 'TENDER_SOURCE_COVERAGE_INCOMPLETE',
                                'One or more selected sources were only partially read or could not be processed.'))
    for row in included_partial:
        name = row['path'].rsplit('/', 1)[-1]
        if row['pages_failed']:
            # Pages without a text layer may hold requirements (drawings, scanned tables): a reviewer checks them.
            findings.append(finding('ERROR', 'TENDER_SOURCE_COVERAGE_INCOMPLETE',
                                    f'{name} governs the bid and was used, but pages '
                                    f'{", ".join(map(str, row["pages_failed"]))} have no readable text. '
                                    f'Check them for requirements.'))
        else:
            findings.append(finding('WARN', 'GOVERNING_SOURCE_PARTLY_READ',
                                    f'{name} governs the bid and was used although it is marked partly read '
                                    f'({row["diagnostic"] or "partial"}); its body text was read in full.'))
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
    provider_gaps = []   # sections with at least one part the AI service did not draft
    ai_fallback = []     # tailored AI mode: sections (or parts) written in no-AI mode instead (§11)
    ai_context = None
    if tailored and (job.summary or {}).get('author') == 'ai':
        from .tailored_ai_writer import context_for

        ai_context = context_for(requirements, pool, facts, cfg, tailored_analysis, facts['_provider_stop'])
        if 'letter' not in edited_pages:   # a reviewer's own letter text is kept as it is
            from .tailored_ai_writer import ai_letter_paragraph
            from .tailored_authoring import letter_scope

            draft = letter_scope(tailored_analysis, cfg.get('sections'), quote.client.company_name)
            letter_scope_text, letter_status = ai_letter_paragraph(ai_context, draft, facts['tender_title'],
                                                                   cfg.get('sections'))
            ai_parts += 1
            ai_failed += letter_status == 'provider_failed'
            if letter_status != 'ai':
                ai_fallback.append('Covering letter')
            _tailored_letter_texts(cfg, tailored_analysis, approved_letter, quote.client.company_name,
                                   letter_scope_text)
    planning, planning_issue = planning_excerpt(quote, actor)
    if planning:
        from proposal_engine.quality import duration_months

        governing = duration_months(facts.get('completion_period'))
        planned = duration_months(f"{planning['duration_months']} months")
        if governing is not None and planned == governing:
            pool.append(planning)
        else:
            findings.append(finding('ERROR', 'PLANNING_DURATION_MISMATCH',
                                    f"Connected Planning duration: {planning['duration_months'] or 'unconfirmed'} months. "
                                    f"Governing tender duration: {facts.get('completion_period') or 'unconfirmed'}."))
    else:
        findings.append(finding('WARN', planning_issue, (
            'No Planning project is connected to this opportunity; connect or create one under Preparation › '
            'Planning workspace so the work schedule uses its duration and dates.') if planning_issue == 'PLANNING_NOT_CONNECTED'
            else 'The connected Planning project could not be read with your access; the schedule uses the tender only.'))
    # Approved bid kick-off decisions are company facts for drafting and the Qualification Statement.
    kom_pool, kom_meta, kom_code = kom_excerpts(quote)
    pool.extend(kom_pool)
    findings.append(finding('WARN' if kom_code == 'KOM_NOT_APPROVED' else 'INFO', kom_code, {
        'KOM_DECISIONS_USED': f"Bid kick-off meeting Rev {(kom_meta or {}).get('revision')}: "
                              f"{len(kom_pool)} approved decision(s) used.",
        'KOM_NO_DECISIONS': f"Bid kick-off meeting Rev {(kom_meta or {}).get('revision')} has no decisions for "
                            'the proposal.',
        'KOM_NOT_APPROVED': 'The bid kick-off meeting is still a draft; its decisions are not used until it is '
                            'approved.',
        'KOM_NOT_HELD': 'No bid kick-off meeting is recorded for this opportunity.',
    }[kom_code]))
    latest_sections = {s['key']: s for s in (latest.content.get('sections') or [])} if same_template else {}
    for section in cfg['sections']:
        if section['kind'] not in ('authored', 'evidence', 'not_applicable'):
            continue
        if tailored and section.get('shared_from'):
            drafted[section['key']] = {'blocks': []}   # answered at its owner; the renderer prints the pointer
            continue
        if evidence.get(section['key']) and section['kind'] == 'authored' and section.get('evidence_mode') != 'replace':
            # Documents enclosed after the drafted text (e.g. HSE questionnaire response).
            names = ', '.join(upload.name for upload in evidence[section['key']])
            findings.append(finding('INFO', 'EVIDENCE_ATTACHED', f"{section['title']}: {names}") | {'section': section['key']})
        elif not tailored and evidence.get(section['key']) and not any(row.get('reuse_status') == 'pending_approval'
                                                                       for row in evidence_manifest[section['key']]):
            # Enclosed company evidence replaces the placeholder; checked on every build.
            names = ', '.join(upload.name for upload in evidence[section['key']])
            drafted[section['key']] = {'blocks': []}
            findings.append(finding('INFO', 'EVIDENCE_ATTACHED', f"{section['title']}: {names}") | {'section': section['key']})
            continue
        if section['kind'] == 'evidence' and evidence.get(section['key']) and not tailored:
            blocks = []
            if section.get('evidence_role') == 'personnel':
                disciplines, roster = company_personnel_disciplines(evidence_manifest[section['key']])
                if disciplines:
                    blocks = [{'type': 'heading', 'level': 1, 'text': 'Engineering personnel disciplines'},
                              {'type': 'bullets', 'text': 'The Rejlers company personnel register lists the following disciplines.',
                               'items': disciplines, 'source': 'generated', 'citations': [roster]}]
            drafted[section['key']] = {'blocks': blocks}
            continue
        if section['key'] in reviewer_edited or section['key'] in approved_kept:
            kept = reviewer_edited.get(section['key']) or approved_kept[section['key']]
            drafted[section['key']] = {'blocks': kept.get('blocks') or []}
            code, what = (('REVIEWER_EDIT_KEPT', "the reviewer's edited text") if section['key'] in reviewer_edited
                          else ('APPROVED_SECTION_KEPT', 'the approved text'))
            findings.append(finding('INFO', code, f"{section['title']}: {what} is kept; use Regenerate on this "
                                                  f"section to draft it again.") | {'section': section['key']})
            excerpts_used |= {c for b in drafted[section['key']]['blocks'] for c in b.get('citations') or []}
            continue
        previous = prior.get(section['key'])
        if previous and section['key'] not in targets and section['kind'] != 'evidence':
            drafted[section['key']] = {'blocks': previous.get('blocks') or []}
            # Quality findings (DEC-TP-002) are recomputed below for every section.
            findings.extend(f for f in previous.get('findings') or []
                            if f.get('code') != 'EVIDENCE_ATTACHED' and f.get('code') not in QUALITY_CODES)
            excerpts_used |= {c for b in previous.get('blocks') or [] for c in b.get('citations') or []}
            continue
        from .tailored_authoring import form_section

        # The Qualification Statement always keeps the company layout (RADAI_PROPOSAL_RULES §2): never the
        # tender's own form text with its options and printing instructions (§8).
        company_form = any(part.get('mode') == 'qualification' for part in section.get('parts') or [])
        form = form_section(section, tailored_analysis, facts, cfg) if tailored and not company_form else None
        if form:   # the client's form, rebuilt from the tender and completed
            outcome = {'blocks': form['blocks'], 'cited': set(), 'findings': form['findings']}
        elif tailored and section['kind'] == 'authored' and not company_form:
            from .tailored_authoring import tailored_section

            outcome = tailored_section(section, tailored_analysis, facts, cfg, tailored_state)
            if ai_context is not None:
                from .tailored_ai_writer import ai_section

                outcome = ai_section(section, outcome, ai_context)
                if outcome.get('ai_fallback'):
                    ai_fallback.append(f"{section.get('number') or ''} {section['title']}".strip())
        else:
            outcome = draft_section(section, pool, standard, facts, cfg,
                                    reviewer_note=job.reason if section['key'] == job.section_key else '',
                                    previous_blocks=(latest_sections.get(section['key']) or {}).get('blocks'))
            if tailored and section['kind'] == 'evidence':
                from .tailored_authoring import upload_pages

                outcome['blocks'] = upload_pages(section, outcome['blocks'], tailored_state, facts)
                # Both renderers report the remaining requests after matching attachments.
                outcome['findings'] = [item for item in outcome['findings'] if item['code'] != 'EVIDENCE_REQUIRED']
        if tailored and cfg.get('submission_form') and section['kind'] == 'authored' and not form:
            from .tailored_authoring import document_requests, required_documents

            outcome['blocks'].extend(document_requests(section, required_documents(section), tailored_state))
        from .proposal_commitments import engineering_responses

        role = None if tailored else section.get('evidence_role')   # tailored: no quoted commitments
        if role in {'hse', 'quality', 'schedule'}:
            responses = engineering_responses([row for row in requirements if section['key'] in row['suggested_sections']], 6)
            if responses:
                outcome['blocks'] += [{'type': 'heading', 'level': 2, 'text': 'Tender-specific commitments'}, *responses]
                outcome['cited'].update(identifier for block in responses for identifier in block['citations'])
        if role == 'quality':
            refs = list(dict.fromkeys(c for block in outcome['blocks'] for c in block.get('citations') or []))
            outcome['blocks'] += [{'type': 'heading', 'level': 2, 'text': 'Value improvement and design verification'},
                                   {'type': 'paragraph', 'citations': refs, 'text': (
                                       'Rejlers will record design alternatives and value-improvement proposals in the design '
                                       'review register. Rejlers will assess each option against technical performance, safety, '
                                       'constructability, operations, schedule and cost, record the selected option, the decision '
                                       'authority and any actions, and verify close-out before the affected deliverable is issued.')}]
        rft = section.get('rft') or {}
        instruction = str(rft.get('instructions') or '').strip()
        if role == section['key'] and role.startswith('rft-') and instruction and all(
                b.get('type') == 'part' or b.get('text', '').startswith('[To be written') for b in outcome['blocks']):
            if instruction.casefold().strip('.') in {'n/a', 'not applicable'}:
                narrative = 'Not Applicable'
            else:
                narrative = (f'Tender instruction: {instruction}\n\n'
                             'The bidder’s applicability declaration and any supporting documents require authorized confirmation.')
                outcome['findings'].append(finding('ERROR', 'RFT_APPLICABILITY_DECLARATION_REQUIRED',
                                                   f"{section['title']}: confirm the current-bid declaration and evidence."))
            outcome['blocks'] = [b for b in outcome['blocks'] if b['type'] == 'part'] + [
                {'type': 'paragraph', 'text': narrative, 'source': 'generated', 'citations': [],
                 'internal_only': narrative != 'Not Applicable'}]
        ai_parts += outcome.get('ai_parts', 0)
        ai_failed += outcome.get('ai_failed', 0)
        # A tailored part the AI writer could not write keeps its no-AI draft: nothing is left undrafted.
        if not tailored and (outcome.get('ai_failed') or any(
                item['code'] == 'SECTION_NOT_DRAFTED' and '(provider_' in item['message'] for item in outcome['findings'])):
            provider_gaps.append(section['key'])
        drafted[section['key']] = {'blocks': outcome['blocks']}
        section_findings = outcome['findings']
        for item in section_findings:
            item.setdefault('section', section['key'])
        findings.extend(section_findings)
        excerpts_used |= outcome['cited']

    from .technical_proposal_authoring import BILLING_ERROR, ai_usage_summary

    stop = facts.pop('_provider_stop')
    # AI usage evidence: kept in the version and charged to the AI budget ledger before anything
    # below can stop the build, so every request sent is accounted for.
    ai_usage = ai_usage_summary(stop.calls)
    _record_ai_spend(stop.calls, actor, job)
    billing = stop.tripped and stop.reason == BILLING_ERROR
    if ai_parts and ai_failed == ai_parts and not tailored:
        # Every AI call failed: storing a version would replace the proposal with empty sections.
        raise AIProviderUnavailable(AI_BILLING_JOB_ERROR if billing else 'ai_provider_unavailable')
    # Out of credit part-way: drafted and deterministic content is kept, the version records the
    # sections still to draft, and the ERROR finding blocks publication until they are drafted.
    # (Tailored builds leave nothing undrafted: a failed part keeps its no-AI draft.)
    ai_incomplete = {'reason': 'provider_billing', 'sections': provider_gaps} if billing and not tailored else None
    if billing and not tailored:
        findings.append(finding('ERROR', 'AI_PROVIDER_BILLING', AI_BILLING_MESSAGE))
    elif stop.tripped:
        # A blocked source (no credit, rejected credential, not configured): the build stopped every
        # later AI call at the first refusal, without retrying, and reports it once.
        findings.append(finding('ERROR' if not tailored else 'WARN', 'AI_PROVIDER_BLOCKED', stop.message))
    if ai_fallback:
        findings.append(finding('WARN', 'AI_FALLBACK_NO_AI',
                                f"Written in no-AI mode because the AI writer {'was stopped' if stop.tripped else 'failed or its text failed the checks'}: "
                                + '; '.join(ai_fallback[:20]) + ('…' if len(ai_fallback) > 20 else '') + '.'))

    if prior and '_deliverable_audit' not in facts:
        facts['_deliverable_audit'] = (latest.content.get('requirement_coverage') or {}).get('deliverable_register') or {}

    # Tender figures (DEC-TP-001): placed when the method statement is drafted afresh; a kept
    # method statement keeps its figures (and the reviewer's removals).
    from proposal_engine.figures import place_figures
    from .proposal_figures import tender_figures

    method_key = next((s['key'] for s in cfg['sections'] if s['kind'] == 'authored' and any(
        part.get('key') == 'engineering_execution' for part in s.get('parts') or [])), None)
    figures = []
    if (method_key in drafted and (not targets or method_key in targets)
            and not any(block.get('type') == 'figure' for block in drafted[method_key]['blocks'])):
        packages = (facts.get('_scope_packages') or (None, []))[1]
        figures, figure_findings = tender_figures(quote, actor, sources, packages)
        findings.extend(item | {'section': method_key} for item in figure_findings)
        if figures:
            drafted[method_key]['blocks'], figures = place_figures(drafted[method_key]['blocks'], figures, packages)

    # Citations establish a candidate mapping. Approval of the cited content is a separate decision.
    pool_text = {item['id']: (' '.join(item['text'].split()).casefold(), item.get('source_path') or item['source'])
                 for item in pool}
    by_source = {}
    for item in requirements:
        for ref in item['source_references']:
            source = ref.get('source_path') or ref.get('source_file')
            by_source.setdefault(source, set()).add((item['id'], ' '.join(ref['requirement_text'].split()).casefold()))
    traceability, links = {}, {}
    for key, value in drafted.items():
        for block in value['blocks']:
            for citation in block.get('citations') or []:
                if citation in requirement_ids:
                    traceability.setdefault(citation, set()).add(key)
                    links.setdefault(citation, {}).setdefault(key, set()).add(citation)
                    continue
                if citation in pool_text:
                    window, source = pool_text[citation]
                    for rid, text in by_source.get(source, ()):
                        if text and text in window:
                            traceability.setdefault(rid, set()).add(key)
                            links.setdefault(rid, {}).setdefault(key, set()).add(citation)
    responses = {}
    if tailored:
        # Tailored text carries no citations: a requirement is answered only where a section's text
        # really responds to it (RADAI_PROPOSAL_RULES §14); shared words are not proof.
        from .tailored_authoring import check_responses

        responses = check_responses(requirements, drafted, cfg, evidence_manifest, facts.get('client'))
        for rid, row in responses.items():
            for key in row['sections']:
                traceability.setdefault(rid, set()).add(key)
    unaddressed = len(requirement_ids - set(traceability))
    if tailored and unaddressed:
        findings.append(finding('WARN', 'REQUIREMENT_NEEDS_CHECKING',
                                f'{unaddressed} of {len(requirement_ids)} catalogue entries have no matched section. '
                                'Review applicability and response categories in the compliance matrix.'))
    elif unaddressed:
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

    # Approved text (imported from the bid team's approved draft, then reviewer-edited) is kept by
    # every regeneration of the same outline; the drafts above are used only where there is none.
    approved_text = {}
    if carried is not None:
        known = {s['key'] for s in cfg['sections']}
        approved_text = {s['key']: s for s in carried.content.get('sections') or []
                         if s.get('approved_text') and s['key'] in known}
        if carried.version != latest.version:
            findings.append(finding('INFO', 'APPROVED_TEXT_RESTORED',
                                    f'Approved text carried from V{carried.version} (V{latest.version} held none for '
                                    'this outline).'))
    elif same_template and any(s.get('approved_text') for s in latest.content.get('sections') or []):
        findings.append(finding('WARN', 'APPROVED_TEXT_NOT_CARRIED', (
            'Imported approved text is not carried into a version written from the tender; it stays in the '
            'earlier versions. Approved and reviewer-edited sections are kept.') if tailored else (
            'The tender outline changed since the approved text was imported; the sections were drafted again. '
            'Import the approved text again for the new outline.')))
    for name, section in approved_text.items():
        drafted[name] = {'blocks': section.get('blocks') or []}   # the quality checks read the printed text

    # Quality blockers from submitted-bid defects (DEC-TP-002): durations, start date, Appendix II, blank rows.
    planning_project, _ = connected_planning(quote, actor)
    drafted_sections = [{'key': s['key'], 'title': s['title'], 'blocks': drafted[s['key']]['blocks']}
                        for s in cfg['sections'] if s['key'] in drafted]
    findings.extend(quality_findings(provenance=provenance, sections=drafted_sections, project=planning_project,
                                     deal=quote.deal))

    render_input = {key: dict(value) for key, value in drafted.items()}
    for name, entry in inputs.items():
        render_input.setdefault(name, {'blocks': []}).update(entry)
    for name, section in approved_text.items():
        render_input[name] = {'blocks': section.get('blocks') or [],
                              'approved': {'divider': section['approved_text'].get('divider')}}
    with tempfile.TemporaryDirectory(prefix='proposal_build_') as workdir:
        from .proposal_figures import figure_images, with_images

        converter = Converter(Path(workdir) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
        attachments = {key: materialize(uploads, Path(workdir) / 'evidence' / key)
                        for key, uploads in evidence.items() if uploads}
        from .proposal_company_templates import with_templates
        attachments = with_templates(cfg, evidence_manifest, attachments, workdir, facts)
        render_input = with_images(render_input, figure_images(
            quote.deal, [value.get('blocks') for value in render_input.values()], workdir))
        tender_forms = _tender_form_files(quote, actor, correction, cfg, workdir)
        facts.update(_issue_facts(cfg, workdir, tailored=tailored, place=signing_placed({'signing': signing})))
        converter.allow_open_font_fallbacks = facts.get('issue_stage') != 'final'
        if tailored and facts.get('draft_status') and facts.get('issue_stage') != 'final':
            facts['status'] = facts['draft_status']   # "Rev. N Draft": the revision this draft will be issued as
        _job_progress(job, 'render_documents', 'Rendering the controlled Word and PDF proposal')
        try:
            rendered = render(cfg, facts, render_input, requirements, traceability, converter, workdir,
                              attachments=attachments, layout=layout, evidence_manifest=evidence_manifest,
                              tender_forms=tender_forms)
        finally:
            converter.close()
        rendered['findings'].extend(converter.font_findings())
        findings.extend(finding(s, c, m) for s, c, m in rendered['findings'])
        # Keep the files beyond the temporary directory for storage.
        keep = Path(tempfile.mkdtemp(prefix='proposal_out_'))
        pdf, docx = keep / 'proposal.pdf', keep / 'proposal.docx'
        pdf.write_bytes(Path(rendered['pdf']).read_bytes())
        docx.write_bytes(Path(rendered['docx']).read_bytes())

    pool_by_id = {item['id']: item for item in pool + standard}
    findings = [f for f in findings if f.get('code') != 'EVIDENCE_ATTACHED'] + [
        finding('INFO', 'EVIDENCE_ATTACHED', f"{s['title']}: {', '.join(enclosed)}") | {'section': s['key']}
        for s in cfg['sections'] if (enclosed := [item['name'] for item in evidence_manifest.get(s['key'], [])
                                                 if item['id'] in rendered['evidence_pages']])]
    labels = dict(review_units(cfg))
    sections = []
    for key, title in review_units(cfg):
        spec = next(s for s in cfg['sections'] if s['key'] == key)
        kind = spec['kind']
        override = (inputs.get(key) or {}).get('override')
        blocks = (((rendered.get('filled') or {}).get(key) or inputs[key]['blocks']) if override
                  else rendered['generated'].get(key)) if kind in (
            'cover', 'letter', 'compliance') else drafted.get(key, {}).get('blocks') or []
        if key in approved_text:
            blocks = approved_text[key].get('blocks') or []
        paragraphs = paragraph_records(key, blocks, requirement_ids) if kind not in (
            'cover', 'letter', 'compliance') or override or key in approved_text else []
        if kind in ('cover', 'letter', 'compliance') and not paragraphs:
            paragraphs = [{'id': f'PAR-{key}', 'kind': 'generated', 'text': f'{title} (generated from the template)',
                           'requirement_ids': [], 'evidence_ids': []}]
        previous = prior.get(key)
        attachments = evidence_manifest.get(key, [])
        if previous is None and key in approved_kept:
            previous = approved_kept[key]   # a full rebuild keeps the approval of an unchanged section
        approved = bool(previous and previous.get('approved') and key not in targets
                        and previous.get('attachments', []) == attachments)
        sections.append({
            'key': key, 'title': title, 'kind': kind, 'blocks': blocks, 'paragraphs': paragraphs, 'items': paragraphs,
            'findings': [f for f in findings if f.get('section') == key],
            'pages': rendered['section_pages'].get(key),
            'requirement_ids': sorted(rid for rid, keys in traceability.items() if key in keys),
            'attachments': attachments,
            'approved': approved, 'status': 'approved' if approved else 'draft',
            'parent': spec.get('parent'), 'depth': spec.get('depth', 1), 'rft': spec.get('rft'),
            'requirement_review_basis': previous.get('requirement_review_basis') if approved else None,
            **({'approved_text': approved_text[key]['approved_text']} if key in approved_text else {}),
            **({'reviewer_edited': True} if key in reviewer_edited or key in edited_pages else {}),
        })
    registry = {cid: {'kind': pool_by_id[cid]['kind'], 'source': pool_by_id[cid]['source'],
                      'location': pool_by_id[cid]['location'], 'excerpt': pool_by_id[cid]['text'][:600]}
                for cid in excerpts_used if cid in pool_by_id}
    from .tailored_authoring import requirement_trace

    # Each tender figure is its own evidence: the tender file and page it was taken from.
    for section in sections:
        for block in section['blocks'] or []:
            if block.get('type') == 'figure':
                registry[block['figure_id']] = {'kind': 'tender_figure', 'source': block.get('source') or '',
                                                'location': f"page {block.get('page')}",
                                                'excerpt': str(block.get('caption') or '')[:600]}
    content = {
        'title': f"{facts['quote_ref']} Technical Proposal", 'template_version': TEMPLATE_VERSION,
        'client_name': quote.client.company_name, 'opportunity_title': quote.deal.deal_name,
        'opportunity_reference': quote.deal.deal_code, 'proposal_number': quote.quote_number,
        'revision': next_number, 'issue_date': facts['date'],
        'analysis_status': report.status, 'source_snapshot': job.source_snapshot,
        'selected_source_keys': list(job.source_keys),
        'requirement_coverage': {'schema': 'tender_intelligence_v1', 'documents': len(sources),
                                 'complete_documents': len(readable), 'source_processing': source_ledger,
                                 'deliverable_register': facts.get('_deliverable_audit') or {},
                                 'semantic_completeness_verified': False},
        'requirement_matrix': requirements, 'normalized_requirement_matrix': [],
        'requirement_normalization': {'audit': audit, 'extraction': precedence.get('extraction') or {}},
        'traceability_matrix': _mapping_records(traceability, links),
        'evidence_registry': registry, 'publication_validation': {'ready': False, 'blockers': []},
        'sections': sections, 'document_registry': [], 'amendments': precedence['amendments'],
        'tender_bulletins': precedence['bulletins'],
        'superseded_requirements': [{'requirement_id': item['id'], 'source_file': item.get('source_file') or '',
                                     'clause_location': item.get('clause_location') or '',
                                     'requirement_text': item['requirement_text'][:600],
                                     'superseded_by': item.get('superseded_by_authority') or []}
                                    for item in precedence['superseded']],
        'requirements_included': len(requirements), 'requirements_truncated': False,
        'build_meta': {'engine': 'proposal_engine', 'standard': TEMPLATE_VERSION, 'job_id': str(job.pk),
                       'facts': provenance, 'labels': labels,
                       'author_mode': 'ai' if ai_context is not None else cfg['author'].get('mode', 'ai'),
                       'ai_usage': ai_usage,
                       **({'letter_scope': letter_scope_text} if letter_scope_text else {}),
                       **({'kick_off': kom_meta} if kom_meta else {}),
                       **({'planning_draft': _planning_draft(tailored_analysis, facts)} if tailored else {}),
                       **({'ai_writer': {'parts': ai_parts, 'failed_parts': ai_failed, 'no_ai_sections': ai_fallback,
                                         'stopped': stop.message if stop.tripped else ''}}
                          if ai_context is not None else {}),
                       'rft_structure': structure, 'rft_correction': correction, 'evidence_pages': rendered['evidence_pages'],
                       'package_notes': package_notes or {}, 'excluded_evidence': rendered['excluded_evidence'],
                       'missing_sections': rendered.get('missing') or [],
                       **({'open_fields': rendered['open_fields'], **_issue_meta(None, rendered)}
                          if 'open_fields' in rendered else {}),
                       'code':facts.get('_build_identity') or {},
                       # Every tender package in order, as the PDF acceptance check expects them.
                       'tender_basis': facts['_tender_basis'],
                       'packages': (facts['_tender_basis'] or {}).get('packages') or [
                                    {'number': number, 'code': package.get('key') or '', 'title': package.get('title') or ''}
                                    for number, package in enumerate((facts.get('_scope_packages') or (None, []))[1], 1)],
                       'governing_partial_sources': [row['path'] for row in included_partial],
                       **({'tailored': True, 'analysis_job': str(analysis_job.pk), 'unreadable_clarifications': [
                           s['source_path'] for s in sources if s.get('unresolved_clarification')],
                           'requirement_trace': requirement_trace(
                           cfg, drafted, evidence_manifest, rendered.get('missing') or [])}
                          if tailored else {}),
                       **({'ai_incomplete': ai_incomplete} if ai_incomplete else {})},
        'build_findings': [{k: v for k, v in f.items() if k != 'section'} | ({'section': f['section']} if f.get('section') else {})
                           for f in findings],
        'build_inventory': [],
        'layout': rendered['layout'], 'layout_override': layout, 'signing': signing,
    }
    _apply_reviewer_state(cfg, sections, inputs, rendered)
    update_matrix(content, traceability, (latest.content.get('compliance_matrix') or []) if prior else [],
                  responses=responses)
    if tailored:
        client_entry = next((item for item in (tailored_analysis.get('fields') or {}).get('client') or []
                             if item.get('tier', 0) < 0), {})
        content['build_meta']['fit_context'] = {
            'company': ((cfg.get('company') or {}).get('short_name') or 'Rejlers'),
            'source_paths': [s.get('source_path') or s.get('source_name') or '' for s in sources],
            'crm_client': client_entry.get('value') or '',
            'crm_mentions': client_entry.get('tender_mentions'),
            'tender_client': ((tailored_analysis.get('client_contact') or {}).get('legal_name') or ''),
        }
        _check_technical_output(content, pdf, docx)
    # The tender scope of this generation (DEC-TP-002); recorded with the version, not stored in it.
    content['_tender_scope'] = build_scope(facts=facts, provenance=provenance, pool=pool, config=cfg,
                                           sections=drafted_sections, requirements=requirements,
                                           truncated=False, precedence=precedence)
    return content, {'pdf': pdf, 'docx': docx, 'original_forms': rendered.get('original_forms') or [],
                     'signed_forms': rendered.get('signed_forms') or [], 'word_pdf': 'open_fields' in rendered}


def printed_reference(quote, content):
    """The bid number printed on the proposal and its file names: the reviewed bid-folder number
    when the version records one, else the opportunity code."""
    fact = ((content or {}).get('build_meta') or {}).get('facts', {}).get('quote_ref') or {}
    return fact.get('value') or quote.deal.deal_code


def output_names(reference):
    """File names of a submission-order build's outputs beside the proposal PDF."""
    return {'word': f'{reference} Technical Proposal.docx',
            'sections': f'{reference} Technical Proposal - Sections.zip',
            'missing': f'{reference} Technical Proposal - Missing Items.txt',
            'internal': f'{reference} Technical Proposal - INTERNAL REVIEW ONLY.pdf'}


def _signatory_artwork(cfg, workdir):
    """The signatory's stored signature and stamp (their RADAI profile) as image files, or None.

    Used only when the profile belongs to the configured signatory. Nothing is copied from another
    document; without a stored image the field stays open and blocks publication."""
    from apps.procurement.services.purchase_order_approval_artwork import approval_image_stream
    from apps.users.digital_stamps import digital_stamp_profile

    profile = digital_stamp_profile()
    if profile is None:
        return None, None
    user = profile.user
    signatory = ' '.join(str(cfg['company'].get('signatory') or '').split()).casefold()
    full = ' '.join(f'{user.first_name} {user.last_name}'.split()).casefold()
    if not full or full not in signatory:
        return None, None
    paths = []
    for name, value in (('signature', profile.signature_image), ('stamp', profile.stamp_image)):
        stream = approval_image_stream(value)
        if stream is None:
            paths.append(None)
            continue
        path = Path(workdir) / f'signatory-{name}.png'
        path.write_bytes(stream.read())
        paths.append(str(path))
    return paths[0], paths[1]


def _tailored_render_setup(quote, cfg, facts, content):
    """A tailored version re-rendered after an edit gets what its build had: the tailored letter
    text and the tailored facts (addressee, revision, reference label). Returns the config."""
    import copy

    from .tailored_authoring import tailored_facts
    from .tender_analysis import current_analysis

    job = current_analysis(quote, content.get('source_snapshot'), content.get('selected_source_keys') or [],
                           job_id=content['build_meta'].get('analysis_job'))
    analysis = (job.summary.get('analysis') or {}) if job else {}
    cfg = copy.deepcopy(cfg)
    # The build's own letter paragraph (AI mode) is kept; otherwise the no-AI one is written again.
    _tailored_letter_texts(cfg, analysis, list(cfg['letter']['paragraphs']), quote.client.company_name,
                           content['build_meta'].get('letter_scope'))
    facts.update(tailored_facts(quote, analysis, facts))
    facts['_tailored'] = True
    return cfg


def _governing_duration(analysis, facts, provenance):
    """The contract period the tender analysis confirmed ("3 Years Contract for ..."), with its file and
    page, when the completion-period wording found none. A recorded conflict is kept for the reviewer."""
    from proposal_engine.quality import duration_months

    period = provenance.get('completion_period') or {}
    governing = (analysis.get('governing') or {}).get('duration') or {}
    if (period.get('value') or period.get('conflict') or 'duration' in (analysis.get('needs_confirmation') or [])
            or not duration_months(governing.get('value'))):
        return
    facts['completion_period'] = governing['value']
    provenance['completion_period'] = {
        **period, 'value': governing['value'], 'source': governing.get('source') or 'Tender documents',
        'location': f"page {governing['page']}" if governing.get('page') else '',
        'authority': 'Tender analysis (governing duration)', 'excerpt': str(governing.get('excerpt') or '')[:300]}


def _planning_draft(analysis, facts):
    """The work schedule for Planning, from the same method and tender values as the Schedule section."""
    from .tailored_authoring import method_for, planning_draft, tender_values

    return planning_draft(method_for(analysis), tender_values(analysis, facts), analysis)


PLANNING_DRAFT_SKIPPED = {
    'not_connected': 'no Planning project is connected to this opportunity',
    'not_permitted': 'your access does not allow changes to the connected Planning project',
    'connection_conflict': 'the Planning connection needs review (the opportunity client changed)',
    'planner_schedule': 'a planner has already started the schedule there; it is not changed',
    'removed_in_planning': 'a planner removed this same draft in Planning',
    'failed': 'the draft could not be saved; try generating again',
}


def _push_planning_draft(quote, actor, content):
    """Put the proposal schedule into the connected Planning project; a failure never fails the build."""
    from .planning_setup import push_proposal_schedule
    from .technical_proposal_authoring import finding

    meta = content.get('build_meta') or {}
    if not meta.get('planning_draft'):
        return
    try:
        result = push_proposal_schedule(quote, actor, meta['planning_draft'], proposal_version=content.get('revision'))
    except Exception:
        logger.exception('Planning draft for quote %s was not pushed', quote.pk)
        result = {'status': 'skipped', 'reason': 'failed'}
    meta['planning_draft_result'] = result
    status = result['status']
    if status == 'created':
        content['build_findings'].append(finding('INFO', 'PLANNING_DRAFT_CREATED', (
            f"Draft schedule version {result['schedule_version']} created in the connected Planning project from "
            f"this proposal's work schedule, for the planner to review.")))
    elif status == 'saved_not_calculated':
        content['build_findings'].append(finding('WARN', 'PLANNING_DRAFT_NOT_CALCULATED', (
            f"Draft schedule saved in Planning but not calculated: no duration for "
            f"{', '.join(result['missing_durations'])}.")))
    elif status == 'skipped' and result.get('reason') in PLANNING_DRAFT_SKIPPED:
        if result['reason'] != 'not_connected':   # the build already warns when nothing is connected
            content['build_findings'].append(finding('WARN', 'PLANNING_DRAFT_SKIPPED', (
                f"Planning schedule not updated: {PLANNING_DRAFT_SKIPPED[result['reason']]}.")))


def _tailored_letter_texts(cfg, analysis, approved, client, scope=None):
    """The tailored covering letter in the configuration: the approved Rejlers wording with this
    tender's paragraph, plus its compact form for a tall letter heading (proposal_engine.authored
    chooses when it renders, from the real addressee and subject)."""
    from .tailored_authoring import tailored_letter

    for key, compact in (('paragraphs', False), ('compact_paragraphs', True)):
        cfg['letter'][key] = tailored_letter(analysis, cfg.get('company'), cfg.get('sections'), approved, client,
                                             scope=scope, compact=compact)


def signing_placed(content):
    """The proposal's signature and stamp switch: OFF unless a person switched it ON
    (RADAI_PROPOSAL_RULES section 10)."""
    return ((content or {}).get('signing') or {}).get('place') is True


def _issue_facts(cfg, workdir, issue=None, *, tailored=False, place=True):
    """The one status/date setting of a submission-order build: a draft prints "Draft" and the build
    date; a finalized version prints "Rev. N" and its issue date (cover, headers, letter and the
    signing dates). Plus the stored signature and company stamp for every build, also for a
    tailored proposal in another layout (ADNOC), while placement is ON (`place`); OFF places none
    and keeps the signing places open for signing by hand."""
    if not cfg.get('submission_form') and not tailored:
        return {}
    signature, stamp = _signatory_artwork(cfg, workdir) if place else (None, None)
    facts = {'signature_image': signature, 'stamp_image': stamp, **({} if place else {'signing_off': True})}
    if not cfg.get('submission_form'):
        return facts
    facts.update(issue_stage='draft', status='Draft')
    if (issue or {}).get('stage') == 'final':
        from datetime import date

        from .technical_proposal_authoring import _ordinal

        day = date.fromisoformat(issue['date'])
        revision = int(issue['revision'])
        facts.update(issue_stage='final', status=f'Rev. {revision}', revision=revision, date=day.strftime('%d %B %Y'),
                     revision_line=f'REV {revision}, {_ordinal(day.day)} {day.strftime("%B %Y").upper()}')
    return facts


def _store_deliverable(quote, actor, job, handle, content=None):
    """Store the PDF as the next version of the proposal's single deliverable document.

    It is filed in the bid's "2. Technical Proposal" folder (Sales Proposal Engineering structure),
    which is created with the rest of the bid folders when missing.
    """
    from proposal_engine.config import load_config

    from .private_attachments import upload_private_file
    from .proposal_folder_copy import ensure_bid_structure

    name = config()['deliverable']['name'].format(quote_ref=printed_reference(quote, content))
    data = handle.read()
    handle.seek(0)
    digest = hashlib.sha256(data).hexdigest()
    request_id = uuid.uuid5(uuid.NAMESPACE_URL, f'proposal_build:{job.pk}:deliverable:{digest}')
    folder = ensure_bid_structure(actor, quote.deal).get(load_config(None)['thomas_layout']['folder'])
    item, _ = upload_private_file(quote.deal, actor, OUTPUT_FOLDER, File(handle, name=name), request_id,
                                  subfolder_id=folder)
    return {'file_id': item['id'], 'name': name, 'sha256': digest, 'size': len(data),
            'document_version': item.get('version')}


def _store_output(quote, actor, job, name, data, purpose):
    """File one more build output in the bid's "2. Technical Proposal" folder (idempotent per job)."""
    from django.core.files.base import ContentFile
    from proposal_engine.config import load_config

    from .private_attachments import upload_private_file
    from .proposal_folder_copy import ensure_bid_structure

    digest = hashlib.sha256(data).hexdigest()
    request_id = uuid.uuid5(uuid.NAMESPACE_URL, f'proposal_build:{job.pk}:{purpose}:{digest}')
    folder = ensure_bid_structure(actor, quote.deal).get(load_config(None)['thomas_layout']['folder'])
    item, _ = upload_private_file(quote.deal, actor, OUTPUT_FOLDER, ContentFile(data, name=name), request_id,
                                  subfolder_id=folder)
    return {'file_id': item['id'], 'name': name, 'sha256': digest, 'size': len(data),
            'document_version': item.get('version')}


def _store_sections_archive(quote, actor, job, content, rendered, cfg):
    """Submission-order tender: one PDF per tender item in a zip, the missing-items report beside
    it, and the combined binder stamped as the internal review copy."""
    from .proposal_sections_archive import build_archive, missing_report, stamp_internal

    reference = printed_reference(quote, content)
    # The page range of every printed section, as recorded on the version (same as the binder).
    section_pages = {section['key']: section['pages'] for section in content.get('sections') or []
                     if section.get('pages')}
    client = ((content.get('build_meta') or {}).get('facts', {}).get('client') or {}).get('value') or 'Client'
    names = output_names(reference)
    data, manifest = build_archive(cfg, rendered['pdf'], section_pages, originals=rendered.get('original_forms'),
                                   originals_folder=f'{client} Original Forms for Signing',
                                   signed=rendered.get('signed_forms'),
                                   signed_folder=f'{client} Original Forms - Signed Copies')
    archive = _store_output(quote, actor, job, names['sections'], data, 'sections')
    missing = content['build_meta'].get('missing_sections') or []
    report = missing_report(reference, quote.deal.deal_code, missing, content.get('build_findings') or [],
                            open_fields=content['build_meta'].get('open_fields'))
    stored_report = _store_output(quote, actor, job, names['missing'], report.encode('utf-8'), 'missing')
    stored = {'archive': archive, 'files': manifest, 'missing_report': stored_report}
    if rendered.get('word_pdf'):
        # The submission files (proposal PDF, zip) stay clean, as converted from the Word file; the
        # editable Word file and a separate combined copy marked for internal review go beside them.
        stored['word'] = _store_output(quote, actor, job, names['word'], Path(rendered['docx']).read_bytes(), 'word')
        internal = Path(rendered['pdf']).with_name('internal-review.pdf')
        stored['internal_review'] = _store_output(quote, actor, job, names['internal'],
                                                  stamp_internal(rendered['pdf'], internal), 'internal')
    else:
        stamp_internal(rendered['pdf'])   # a binder build is itself the internal review copy
    return stored


def acceptance_expectations(content):
    """What the printed PDF must show, from the version's own build record."""
    meta = content.get('build_meta') or {}
    company = config()['company']
    return {'packages': meta.get('packages') or [],
            'require_package_codes': bool(meta.get('tender_basis')),
            'overall_duration': ((meta.get('facts') or {}).get('completion_period') or {}).get('value'),
            'signatory': [company['signatory'], *company['signatory_title']],
            'client': content.get('client_name') or '',
            # Tailored builds enclose the reference list as page pictures (if the tender asks for it).
            'reference_list': not meta.get('tailored')}


def _acceptance(content, pdf_path):
    """Run the PDF acceptance check (proposal_engine.acceptance) on an RFT-outline (revision 2+)
    build; a failure is recorded on the version and blocks publication."""
    from proposal_engine.acceptance import check_pdf
    from .technical_proposal_authoring import finding

    meta = content.get('build_meta') or {}
    if (meta.get('rft_structure') or {}).get('outline', 1) < 2:
        return None   # versions built before the RFT-outline revision keep their original reading
    expect = acceptance_expectations(content)
    result = check_pdf(pdf_path, expect)
    meta['acceptance'] = {key: result[key] for key in ('passed', 'rules', 'failures', 'insert_fields_only', 'pages')}
    for failure in result['failures'][:40]:
        pages = f" (pages {', '.join(map(str, failure['pages'][:12]))})" if failure['pages'] else ''
        content['build_findings'].append(finding('ERROR', 'PDF_ACCEPTANCE_FAILED',
                                                 f"{failure['rule']}: {failure['message'][:300]}{pages}"))
    return result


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
        return stream, f"{printed_reference(quote, version_row.content)} Technical Proposal V{version_row.version}.pdf"
    word = meta.get('word')
    if not word:
        raise ValidationError({'workspace': 'This version has no Word file.'})
    from .opportunity_workspace import require_access
    require_access(actor, quote.deal, 'export')
    storage, _ = _storage()
    return (storage.open(word['storage_name'], 'rb'),
            f"{printed_reference(quote, version_row.content)} Technical Proposal V{version_row.version}.docx")
