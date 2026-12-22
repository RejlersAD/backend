"""Tender analysis jobs for tailored technical proposals (DEC-TP-004, Step 1).

POST quotes/{id}/workspace/tender-analysis/ queues an analysis of the saved tender selection;
GET returns the latest analysis. The analysis runs on the proposal build worker as a job with
summary mode ``tender_analysis`` and is stored in that job's summary: it creates no proposal
version, no tender scope and no Planning change.

Inputs are the selected tender documents only, read inside ``proposal_engine.inputs.tailored_run``
so no copy source (standard methodology text, imported approved text, past-bid folders, default
documents from past bids) can be reached. No AI service is called.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import re
import signal

from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

ANALYSIS_MODE = 'tender_analysis'
MAX_CONFIRMED = 200


class AnalysisStageTimeout(Exception):
    def __init__(self, stage, seconds):
        self.stage, self.seconds = stage, seconds
        super().__init__(f'{stage} exceeded {seconds} seconds')


@contextmanager
def analysis_stage_limit(stage, seconds):
    """Bound one analysis phase on the production worker's main thread."""
    if not hasattr(signal, 'SIGALRM') or not seconds:
        yield
        return

    def expired(_signum, _frame):
        raise AnalysisStageTimeout(stage, seconds)

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _analysis_progress(job, stage, message):
    from .models import ProposalBuildJob

    summary = {**(job.summary or {}), 'stage': stage, 'message': message}
    ProposalBuildJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(summary=summary)
    job.summary = summary


def _client_record(quote):
    client = quote.client
    address = ', '.join(part for part in (client.address, client.city, client.country) if part)
    aliases = [name for name in (client.legal_name, client.trading_name) if name]
    return {'name': client.company_name, 'address': address, 'aliases': aliases, 'country': client.country or ''}


def request_analysis(actor, quote_id, payload):
    """Queue an analysis of the saved tender selection (idempotent while a job is active).

    Payload: optional ``reason`` and ``confirm_sources`` - source keys of selected files the
    source guard flagged as looking like a proposal, which the user confirms are tender documents.
    """
    from .models import ProposalBuildJob
    from .proposal_engine_service import _dispatch, _require_enabled, _selection, _serialize_job
    from .proposal_workspace_service import _quote
    from .workflow import _audit

    payload = payload or {}
    if not isinstance(payload, dict) or set(payload) - {'reason', 'confirm_sources'}:
        raise ValidationError({'detail': 'Provide only reason and confirm_sources.'})
    reason = payload.get('reason') or ''
    confirm = payload.get('confirm_sources') or []
    if not isinstance(reason, str) or len(reason) > 500:
        raise ValidationError({'reason': 'Provide a reason of at most 500 characters.'})
    if not isinstance(confirm, list) or len(confirm) > MAX_CONFIRMED or not all(isinstance(key, str) for key in confirm):
        raise ValidationError({'confirm_sources': 'Provide a list of selected source keys.'})
    _require_enabled()
    with transaction.atomic():
        quote = _quote(actor, quote_id, write=True, lock=True)
        active = ProposalBuildJob.objects.filter(quote=quote, status__in=('queued', 'running')).first()
        if active:
            return _serialize_job(active), False
        selection, report, _ = _selection(quote, actor)
        unknown = set(confirm) - set(selection.source_keys)
        if unknown:
            raise ValidationError({'confirm_sources': 'Confirm only documents in the saved tender selection.'})
        try:
            with transaction.atomic():
                job = ProposalBuildJob.objects.create(
                    quote=quote, requested_by=actor, source_keys=list(selection.source_keys),
                    source_snapshot=report.snapshot, reason=reason.strip() or 'Tender analysis',
                    summary={'mode': ANALYSIS_MODE, 'confirmed_sources': sorted(set(confirm))},
                )
        except IntegrityError:
            return _serialize_job(ProposalBuildJob.objects.get(quote=quote, status__in=('queued', 'running'))), False
        _audit(quote.deal, actor, 'technical_proposal_analysis_requested', reason=reason.strip(),
               data={'quote_id': str(quote.pk), 'job_id': str(job.pk), 'confirmed_sources': sorted(set(confirm))})
        transaction.on_commit(lambda: _dispatch(job.pk))
    return _serialize_job(job), True


def quantity_tables(quote, actor, sources):
    """Quantity tables of the selected tender PDFs, read locally (OCR where a table has no text
    layer). Returns (tables, errors); a file that cannot be read never stops the analysis."""
    tables, _, errors = read_tender_pdfs(quote, actor, sources, ())
    return tables, errors


FORM_REQUEST = re.compile(r'questionnaire|declaration|\bform\b|agreement|appendix|acknowledg|undertaking|'
                          r'qualification\s+statement|bidder.?s\s+commitment', re.I)


def form_requests(structure):
    """[(item number, title)] of the structure items that ask for a client form."""
    rows = [*((structure or {}).get('front') or []), *((structure or {}).get('sections') or [])]
    out = []
    for row in rows:
        if row.get('sub_parts') and row.get('number'):
            for part in row['sub_parts']:
                title = part.get('title') or ''
                if part.get('handler') == 'tender_forms' or FORM_REQUEST.search(title) or re.search(
                        r'\bchecklist\b', title, re.I):
                    out.append((f"{row['number']}.{part['label']}", title))
            if any(key.startswith(f"{row['number']}.") for key, _ in out):
                continue
        title = str(row.get('title') or '')
        if row.get('number') and (row.get('handler') == 'tender_forms' or FORM_REQUEST.search(title)):
            out.append((str(row['number']), title))
    return out


def _original_pages(quote, actor, path, forms):
    """The forms read from one tender file; one that could not be rebuilt faithfully carries the
    client's own pages, stored privately like a tender figure, instead of its blocks."""
    import pymupdf

    from proposal_engine.form_builder import printed_area
    from proposal_engine.submission_document import IMAGE_DPI

    from .proposal_figures import _store

    out = []
    for form in forms:
        if form.get('original'):
            first, last = form['pages']
            blocks = []
            with pymupdf.open(str(path)) as pdf:
                area = printed_area(pdf, first, last)
                for page in range(first, last + 1):
                    data = pdf[page - 1].get_pixmap(dpi=IMAGE_DPI, clip=area).tobytes('png')
                    name = f'form-{hashlib.sha256(data).hexdigest()[:12]}'
                    blocks.append({'type': 'figure', 'figure_id': name, 'form_page': True, 'page': page,
                                   'text': f'Client form page {page - first + 1} of {last - first + 1}',
                                   'source': form.get('source') or '', 'citations': [],
                                   'file_id': _store(quote, actor, {'id': name}, data)})
            form = {**form, 'blocks': blocks}
        out.append(form)
    return out


def read_tender_pdfs(quote, actor, sources, requests):
    """(quantity tables, client forms {item number: [form]}, errors) of the selected tender PDFs,
    read locally (OCR where a table has no text layer). A file that cannot be read never stops the analysis."""
    import tempfile
    from pathlib import Path, PurePosixPath

    from proposal_engine.form_builder import read_forms
    from proposal_engine.table_reader import available, read_quantities

    from .private_attachments import download_private_file
    from .proposal_figures import MAX_TENDER_FILE_BYTES, _tender_uploads

    tables, forms, errors = [], {}, []
    if not available():
        errors.append('Local OCR (Tesseract) is not installed: tables without a text layer were not read.')
    tender = [source for source in sources if source.get('folder') != 'correspondence']
    with tempfile.TemporaryDirectory(prefix='tender_tables_') as work:
        for upload, key, rel in _tender_uploads(quote.deal, tender):
            name = PurePosixPath(rel.replace('\\', '/')).name
            if upload.size > MAX_TENDER_FILE_BYTES:
                errors.append(f'{name}: too large to read its tables.')
                continue
            path = Path(work) / f'{upload.pk}.pdf'
            handle, _ = download_private_file(quote.deal, actor, upload.folder_key, f'radai-{upload.pk}')
            with handle:
                path.write_bytes(handle.read())
            try:
                if available():
                    tables += read_quantities(path, rel)
            except Exception as error:   # a damaged PDF must not stop the analysis
                errors.append(f'{name}: tables could not be read ({type(error).__name__}).')
            try:
                for number, found in read_forms(path, [r for r in requests if r[0] not in forms]).items():
                    forms[number] = _original_pages(quote, actor, path, [{**form, 'source': rel} for form in found])
            except Exception as error:
                errors.append(f'{name}: client forms could not be read ({type(error).__name__}).')
        # A client form issued as a Word file: converted locally to PDF and read the same way.
        open_requests = [r for r in requests if r[0] not in forms]
        words = [*_tender_uploads(quote.deal, tender, '.docx'), *_tender_uploads(quote.deal, tender, '.doc')]
        if open_requests and words:
            from django.conf import settings

            from proposal_engine.convert import Converter

            converter = Converter(Path(work) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
            for upload, key, rel in words:
                name = PurePosixPath(rel.replace('\\', '/')).name
                open_requests = [r for r in requests if r[0] not in forms]
                if not open_requests or upload.size > MAX_TENDER_FILE_BYTES:
                    continue
                path = Path(work) / f'{upload.pk}{Path(name).suffix.lower()}'
                handle, _ = download_private_file(quote.deal, actor, upload.folder_key, f'radai-{upload.pk}')
                with handle:
                    path.write_bytes(handle.read())
                try:
                    pdf = Path(converter.to_pdf(path, check_fonts=False))  # read for text only
                    for number, found in read_forms(pdf, open_requests).items():
                        forms[number] = _original_pages(quote, actor, pdf, [{**form, 'source': rel} for form in found])
                except Exception as error:
                    errors.append(f'{name}: client forms could not be read ({type(error).__name__}).')
    return tables, forms, errors


def run_analysis(quote, actor, job):
    """The analysis of the job's tender selection (called by the build worker). Returns the summary."""
    from proposal_engine.inputs import tailored_run
    from proposal_engine.tender_analysis import analyse, source_guard

    from .proposal_engine_service import _rft_structure, config
    from .proposal_workspace_service import Report, governing_partial_sources
    from .rft_structure import DERIVED_TENDER, RFTStructureError, derived_structure, structure_config
    from .technical_proposal_authoring import (excerpt_pool, gather_tender, is_primary_requirement, package_register,
                                               proposal_facts)
    from .tender_requirement_intelligence import catalogue

    confirmed = set((job.summary or {}).get('confirmed_sources') or [])
    with tailored_run():
        report = Report.objects.filter(opportunity=quote.deal, requested_by=actor).first()
        added = governing_partial_sources(report, job.source_keys) if report is not None else []
        keys = list(job.source_keys) + [row['source_key'] for row in added]
        _analysis_progress(job, 'read_sources', f'Reading {len(keys)} selected source(s)')
        with analysis_stage_limit('Read tender sources', 300):
            requirements, sources, precedence = gather_tender(quote, actor, keys)
        _analysis_progress(job, 'classify_sources', f'Classifying {len(sources)} readable source(s)')
        with analysis_stage_limit('Classify tender sources', 120):
            flagged = source_guard(sources)
        excluded = {item['source_key'] for item in flagged if item['source_key'] not in confirmed}
        for item in flagged:
            item['confirmed'] = item['source_key'] in confirmed
        if excluded:
            removed = {source['source_id'] for source in sources if source['source_key'] in excluded}
            sources = [source for source in sources if source['source_key'] not in excluded]
            requirements = [row for row in requirements if row.get('source_id') not in removed]
        _analysis_progress(job, 'submission_order', 'Checking the tender submission order')
        structure, structure_error = None, ''
        try:
            with analysis_stage_limit('Read submission order', 180):
                structure = _rft_structure(quote, actor, sources, job.source_snapshot)
        except (RFTStructureError, AnalysisStageTimeout) as error:
            fallback = derived_structure(
                sources, None, job.source_snapshot,
                error.message if isinstance(error, RFTStructureError) else str(error),
                config()['standard_order'],
            )
            if fallback['derived'] == DERIVED_TENDER:
                structure = fallback
                structure_error = fallback['derived_reason']
            else:
                structure_error = fallback['derived_reason']
        cfg = structure_config(config(), structure)
        _analysis_progress(job, 'catalogue_requirements', f'Cataloguing {len(requirements)} requirement(s)')
        with analysis_stage_limit('Catalogue tender requirements', 600):
            pool = excerpt_pool(requirements, sources, cfg['author']['max_excerpt_chars'])
            catalogued, _ = catalogue(requirements, precedence['superseded'], cfg, package_register(pool),
                                      is_primary_requirement)
        _analysis_progress(job, 'resolve_facts', 'Resolving source-linked tender facts')
        with analysis_stage_limit('Resolve proposal facts', 300):
            _, provenance = proposal_facts(quote, pool, cfg, 1)
            analysis = analyse(sources, catalogued, structure=structure, structure_error=structure_error,
                               precedence=precedence, facts=provenance, client_record=_client_record(quote))
    _analysis_progress(job, 'tables_forms', 'Reading quantity tables and client forms')
    table_errors = []
    analysis['quantity_tables'], analysis['client_forms'] = [], {}
    try:
        with analysis_stage_limit('Read tender tables and forms', 420):
            analysis['quantity_tables'], analysis['client_forms'], table_errors = read_tender_pdfs(
                quote, actor, sources, form_requests(structure))
    except AnalysisStageTimeout as error:
        table_errors.append(
            f'{error.stage} exceeded {error.seconds} seconds; quantity/form review is required.'
        )
    analysis['table_errors'] = table_errors
    analysis['duplicate_sources'] = precedence.get('duplicate_sources') or []
    confirmed_work = _carried_confirmation(quote, job)
    if confirmed_work:
        analysis['classification']['work_type']['confirmed'] = confirmed_work
    analysis['source_guard'] = flagged
    analysis['excluded_sources'] = sorted(excluded)
    analysis['inputs'] = {'tender_sources': len(analysis['sources']), 'ai_used': False,
                          'earlier_proposals_used': False, 'standard_text_used': False}
    analysis['structure_form'] = (structure or {}).get('form') or ''
    _analysis_progress(job, 'analysis_complete', 'Tender analysis complete; proposal writing can begin')
    return {'mode': ANALYSIS_MODE, 'confirmed_sources': sorted(confirmed), 'analysis': analysis,
            'analysis_version': ANALYSIS_VERSION, 'catalogued_requirements': catalogued,
            'precedence': precedence, 'read_sources': sources, 'stage': 'analysis_complete',
            'message': 'Tender analysis complete; proposal writing can begin'}


ANALYSIS_VERSION = 27  # Duplicate files read once; HSE studies work type; phases and glossaries do not vote;
                        # defined terms are not part headings; the scope document's cover title.
                        # 26: client form tables keep their merged cells over pages; unreliable forms keep the client's pages.
                        # 25: preserve approval triggers before wrapped client acronyms.
                        # 19: source-linked submission manifest and explicit instruction order.
                        # 18: include all explicitly numbered form pages when rebuilding the tender analysis.
                        # 2: client forms read from the tender; 3: form labels, values, leaders; 4: signing grids;
                        # 5: tick boxes; 6: Word forms, qualification statements; 7-8: form paragraphs and items;
                        # 9: field names; 10: effective-date blanks are date fields; 11: study and HSE assurance work types;
                        # 12: a time per unit is not the contract duration; 13: form layout (label and signing
                        # tables, drawn tick boxes, answer lines, bullets, centred titles); 14: one paragraph per
                        # form clause, two-column pages in column order, table cells joined, document field names;
                        # 15: a form table's first row is a header only when it holds column titles;
                        # 16: a capitals form title may hold a number ("ATTACHMENT 2 …"); 17: bold terms beside
                        # their meanings as a definitions table, bold titles apart from their text, column widths


MAX_WORK_TYPES = 3


def work_type_options():
    from proposal_engine.tender_analysis import WORK_TYPES

    return [{'value': key, 'label': label} for key, label, _ in WORK_TYPES]


def _carried_confirmation(quote, job):
    """The work type a person confirmed for the same tender selection (same snapshot and sources),
    kept when the analysis is run again; a changed tender is confirmed again."""
    from .models import ProposalBuildJob

    if (job.summary or {}).get('confirmed_work_type'):
        return job.summary['confirmed_work_type']
    earlier = ProposalBuildJob.objects.filter(
        quote=quote, summary__mode=ANALYSIS_MODE, status='succeeded', source_snapshot=job.source_snapshot,
        summary__has_key='confirmed_work_type').exclude(pk=job.pk).order_by('-created_at')
    for item in earlier.only('pk', 'source_keys', 'summary').iterator():
        if sorted(item.source_keys) == sorted(job.source_keys):
            return item.summary['confirmed_work_type']
    return None


def confirm_work_type(actor, quote_id, payload):
    """POST: a person confirms the tender's type of work (one to three work types) on the current
    analysis. The proposal's methods follow it on the next generation. Audited."""
    from django.utils import timezone

    from .models import ProposalBuildJob
    from .proposal_workspace_service import _quote
    from .workflow import _audit

    payload = payload or {}
    values = payload.get('work_types')
    known = {item['value']: item['label'] for item in work_type_options()}
    if (not isinstance(payload, dict) or set(payload) - {'work_types'} or not isinstance(values, list)
            or not 1 <= len(values) <= MAX_WORK_TYPES or not all(isinstance(v, str) and v in known for v in values)):
        raise ValidationError({'work_types': f'Choose one to {MAX_WORK_TYPES} work types from the list.'})
    values = list(dict.fromkeys(values))
    with transaction.atomic():
        quote = _quote(actor, quote_id, write=True, lock=True)
        job = (ProposalBuildJob.objects.select_for_update()
               .filter(quote=quote, summary__mode=ANALYSIS_MODE, status='succeeded').order_by('-created_at').first())
        if job is None or not (job.summary or {}).get('analysis'):
            raise ValidationError({'detail': 'Analyse the tender before confirming its type of work.'})
        confirmed = {'values': values, 'labels': [known[value] for value in values],
                     'by': getattr(actor, 'get_full_name', lambda: '')() or getattr(actor, 'username', ''),
                     'at': timezone.now().isoformat()}
        summary = dict(job.summary)
        summary['confirmed_work_type'] = confirmed
        summary['analysis'] = {**summary['analysis'], 'classification': {
            **summary['analysis']['classification'],
            'work_type': {**summary['analysis']['classification']['work_type'], 'confirmed': confirmed}}}
        job.summary = summary
        job.save(update_fields=['summary', 'updated_at'])
        _audit(quote.deal, actor, 'technical_proposal_work_type_confirmed',
               data={'quote_id': str(quote.pk), 'job_id': str(job.pk), 'work_types': values})
    return {'confirmed': confirmed, 'job_id': str(job.pk)}


def current_analysis(quote, snapshot, source_keys, *, job_id=None):
    """The succeeded analysis job that covers this tender selection (same snapshot and sources, current
    analysis version), or None."""
    from .models import ProposalBuildJob

    current = ProposalBuildJob.objects.filter(
        quote=quote, summary__mode=ANALYSIS_MODE, status='succeeded', source_snapshot=snapshot,
    ).order_by('-created_at')
    # An edit uses the immutable analysis of the version being edited, never a later selection.
    current = current.filter(pk=job_id) if job_id else current.filter(summary__analysis_version=ANALYSIS_VERSION)
    for job in current.only('pk', 'source_keys').iterator():
        if sorted(job.source_keys) == sorted(source_keys):
            return job
    return None


def ensure_analysis(quote, actor, build_job):
    """The Generate button analyses the tender first. Normally a separate analysis job has done it
    (request_build queues one that then starts the build); when none covers the build's tender
    selection, one is run now and recorded as an analysis job."""
    from .models import ProposalBuildJob

    current = current_analysis(quote, build_job.source_snapshot, build_job.source_keys)
    if current:
        return current
    job = ProposalBuildJob(quote=quote, requested_by=actor, source_keys=list(build_job.source_keys),
                           source_snapshot=build_job.source_snapshot, reason='Tender analysis (Generate)',
                           summary={'mode': ANALYSIS_MODE, 'confirmed_sources': []})
    job.summary = run_analysis(quote, actor, job)
    job.status = 'succeeded'
    job.save()
    return job


def analysis_projection(actor, quote_id):
    """GET: the latest analysis of the proposal and the latest analysis job's status."""
    from .models import ProposalBuildJob
    from .proposal_engine_service import _serialize_job
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id)
    jobs = ProposalBuildJob.objects.filter(quote=quote, summary__mode=ANALYSIS_MODE).order_by('-created_at')
    latest_job = jobs.first()
    done = jobs.filter(status='succeeded').first()
    return {
        'quote_id': str(quote.pk),
        'job': _serialize_job(latest_job) if latest_job else None,
        'analysis': (done.summary or {}).get('analysis') if done else None,
        'analysed_at': done.updated_at.isoformat() if done else None,
        'source_snapshot': done.source_snapshot if done else None,
        'work_type_options': work_type_options(),
    }
