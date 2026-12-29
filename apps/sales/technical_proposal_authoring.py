"""Write a Rejlers technical proposal from tender documents (DEC-TP-001, authored mode).

Every drafted paragraph, list and table cites the tender excerpts (or approved Rejlers standard
text) it relies on; blocks whose citations do not resolve to supplied excerpts are removed and
reported. Missing information becomes an open point, never invented content.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from django.db import close_old_connections
from rest_framework.exceptions import ValidationError

_TEXT = {'type': 'string'}
_LIST = {'type': 'array', 'items': {'type': 'string'}}
BLOCK_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['blocks', 'open_points'],
    'properties': {
        'blocks': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['type', 'text', 'items', 'columns', 'rows', 'citations'],
            'properties': {
                'type': {'type': 'string', 'enum': ['heading', 'paragraph', 'bullets', 'table']},
                'text': _TEXT, 'items': _LIST, 'columns': _LIST,
                'rows': {'type': 'array', 'items': _LIST}, 'citations': _LIST,
            }}},
        'open_points': _LIST,
    },
}
PACKAGE_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['packages', 'open_points'],
    'properties': {
        'packages': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['title', 'citations'],
            'properties': {'title': _TEXT, 'citations': _LIST}}},
        'open_points': _LIST,
    },
}
_QUALIFICATION = {'type': 'array', 'items': {
    'type': 'object', 'additionalProperties': False,
    'required': ['reference', 'qualification', 'justification', 'citations'],
    'properties': {'reference': _TEXT, 'qualification': _TEXT, 'justification': _TEXT, 'citations': _LIST}}}
QUALIFICATION_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['technical', 'commercial', 'open_points'],
    'properties': {'technical': _QUALIFICATION, 'commercial': _QUALIFICATION, 'open_points': _LIST},
}
MAX_PACKAGES = 15
# Primary tender documents (what the proposal answers); standards/specifications are background only.
TENDER_SOURCE = re.compile(r'request for tender|\brft\b|scope of work|\bsow\b|terms of reference|\btor\b|bulletin|'
                           r'\bTBs?(?:[\s_\-]*\d{1,3})?\b|addend|corrigendum|'
                           r'clarification|technical quer|\btq', re.I)
PRIMARY_TYPES = {'RFT', 'SOW', 'Addendum', 'Bulletin'}


RFT_SOURCE = re.compile(r'request for tender|\brft\b', re.I)


def is_primary_requirement(requirement):
    # Decided by document name: the content-based source type labels any text that mentions
    # "scope of work" or "specification" as SOW, which sweeps in reference standards.
    # The archive path counts too: ADNOC bulletins keep their own file names inside "03_TBs/TB-02/".
    return bool(TENDER_SOURCE.search(str(requirement.get('source_path') or ''))
                or TENDER_SOURCE.search(str(requirement.get('source_file') or '')))


GENERIC_HEADINGS = {'scopeofservices', 'listofdeliverables', 'deliverables'}
MIN_REQUIREMENT_WORDS = 6


def compliance_requirements(requirements):
    """Rows a client reader can act on: whole requirement sentences, each listed once.

    The extractor splits on obligation words, so it also yields fragments ("SHALL", "shall be
    final.") and repeats every requirement of a document uploaded twice under another name.
    """
    seen, rows = set(), []
    for item in requirements:
        text = ' '.join(str(item.get('requirement_text') or '').split())
        if len(text.split()) < MIN_REQUIREMENT_WORDS or not text[:1].isupper():
            continue
        key = re.sub(r'[^a-z0-9]', '', text.casefold())
        if key in seen:
            continue
        seen.add(key)
        rows.append(item)
    return rows


def finding(severity, code, message):
    return {'severity': severity, 'code': code, 'message': message}


# --- tender evidence ------------------------------------------------------------------------

def _read_clarifications(quote, actor, sources):
    from proposal_engine.precedence import QUERY, REPLY, clarification_chunks, source_rank
    from .private_attachments import download_private_file
    from .proposal_figures import MAX_TENDER_FILE_BYTES, _tender_uploads

    candidates = {}
    for source in sources:
        text = ' '.join(chunk['text'] for chunk in source['chunks'])
        if QUERY.search(text) and REPLY.search(text) and source_rank(source['source_path'], text)['tier'] >= 3:
            candidates[source['source_key']] = source
    if not candidates:
        return
    import pymupdf

    for upload, key, rel in _tender_uploads(quote.deal, candidates.values()):
        if upload.size > MAX_TENDER_FILE_BYTES:
            continue
        handle, _ = download_private_file(quote.deal, actor, upload.folder_key, f'radai-{upload.pk}')
        with handle:
            data = handle.read()
        source = candidates[key]
        if source.get('sha256'):
            import hashlib
            if hashlib.sha256(data).hexdigest() != source['sha256'].lower():
                continue
        try:
            with pymupdf.open(stream=data, filetype='pdf') as pdf:
                chunks = clarification_chunks(pdf)
        except (pymupdf.FileDataError, ValueError, RuntimeError):
            continue  # Retained as a blocking unreadable clarification below.
        if chunks:
            source['chunks'] = chunks
            del candidates[key]
    for source in candidates.values():
        source.update(chunks=[], parse_status='partial',
                      parse_reason='Client responses could not be separated from bidder queries.')
        source['unresolved_clarification'] = True


def gather_tender(quote, actor, source_keys):
    """Requirements and readable text of the selected tender documents.

    Returns (active requirements, sources, precedence), where precedence is the result of
    tender_precedence.apply_precedence. Uses the text that document analysis has extracted. It does not wait for the separate
    Go/No-Go evidence-claim stage, which proposal writing does not need (and which can take an
    hour on large tenders). Access and freshness are checked as for every analysis read.
    """
    from .opportunity_analysis import authority
    from .proposal_workspace_service import _report
    from .tender_requirements import extract_tender_requirements

    authority(quote.deal, actor)
    report = _report(quote.deal, actor)
    sources = []
    for source in report.sources.filter(source_key__in=list(source_keys)).prefetch_related('chunks').order_by('pk'):
        chunks = [{'location': chunk.location, 'text': chunk.text}
                  for chunk in sorted(source.chunks.all(), key=lambda item: item.ordinal) if chunk.text]
        metadata = source.metadata or {}
        sources.append({
            'source_key': source.source_key, 'source_id': source.pk, 'source_identity': source.identity,
            'source_name': metadata.get('name'), 'source_version': str(metadata.get('version') or ''),
            'sha256': metadata.get('sha256') or '',
            'folder': metadata.get('folder'), 'source_path': metadata.get('source_path') or metadata.get('name'),
            'parse_status': source.status, 'parse_reason': source.diagnostic, 'chunks': chunks,
            'extraction_coverage': metadata.get('extraction_coverage') or {},
        })
    from proposal_engine.precedence import apply_precedence

    sources, duplicates = unique_sources(sources)
    _read_clarifications(quote, actor, sources)
    requirements, amendments, coverage = extract_tender_requirements(sources, intelligence=True)
    # The latest Tender Bulletin prevails: replaced requirements leave the active set (kept for audit).
    precedence = apply_precedence(requirements, amendments, sources)
    precedence['extraction'] = coverage
    precedence['duplicate_sources'] = duplicates
    return precedence['active'], sources, precedence


def unique_sources(sources):
    """(sources, duplicates): each tender file read once. The same file selected twice (uploaded to
    the tender folder and also attached to the tender email) has the same content hash, or failing
    that the same text; the tender-folder copy is kept. Duplicates are listed for the review screen."""
    import hashlib

    def key(source):
        if source.get('sha256'):
            return 'sha256:' + str(source['sha256']).lower()
        text = ' '.join(' '.join(str(chunk.get('text') or '') for chunk in source.get('chunks') or []).split())
        return 'text:' + hashlib.sha256(text.encode('utf-8')).hexdigest() if len(text) >= 200 else None

    ordered = sorted(enumerate(sources), key=lambda pair: (str(pair[1].get('folder') or '').casefold() == 'correspondence',
                                                           pair[0]))
    kept, duplicates, seen = set(), [], {}
    for index, source in ordered:
        found = key(source)
        if found and found in seen:
            duplicates.append({'source_key': source.get('source_key'), 'source': source.get('source_path') or '',
                               'folder': source.get('folder') or '', 'same_as': seen[found]})
            continue
        if found:
            seen[found] = source.get('source_path') or source.get('source_key')
        kept.add(index)
    return [source for index, source in enumerate(sources) if index in kept], duplicates


def _location(requirement):
    parts = []
    if requirement.get('page'):
        parts.append(f"p. {requirement['page']}")
    if requirement.get('clause_location'):
        parts.append(f"clause {requirement['clause_location']}")
    return ', '.join(parts) or str(requirement.get('source_location') or '')


def excerpt_pool(requirements, sources, max_chars):
    pool = []
    from proposal_engine.precedence import source_rank

    for requirement in requirements:
        path = requirement.get('source_path') or requirement.get('source_file') or ''
        pool.append({'id': requirement['id'], 'kind': 'tender', 'source': requirement.get('source_file', ''),
                     'location': _location(requirement), 'text': requirement['requirement_text'][:max_chars],
                     'categories': requirement.get('requirement_categories') or [], 'requirement': True,
                     'primary': is_primary_requirement(requirement), 'source_path': path,
                     'rank': source_rank(path)})
    for s_index, source in enumerate(sources, 1):
        name = source.get('source_name') or source.get('source_path') or ''
        path = source.get('source_path') or name
        rank = source_rank(path, '\n'.join(str(chunk.get('text') or '') for chunk in source.get('chunks') or [])[:12000])
        for c_index, chunk in enumerate(source.get('chunks') or [], 1):
            text = chunk.get('text') or ''
            for w_index, start in enumerate(range(0, len(text), max_chars), 1):
                window = text[start:start + max_chars].strip()
                if len(window) > 40:
                    pool.append({'id': f'T{s_index}.{c_index}.{w_index}', 'kind': 'tender', 'source': name,
                                 'location': str(chunk.get('location') or ''), 'text': window,
                                 'categories': [], 'requirement': False,
                                 'primary': bool(TENDER_SOURCE.search(path) or TENDER_SOURCE.search(name)),
                                 'source_path': path, 'source_key': source.get('source_key'), 'rank': rank})
    return pool


def standard_pool(path):
    from proposal_engine.inputs import refuse

    refuse('The stored standard methodology text (taken from an earlier bid)')
    with open(path, encoding='utf-8') as handle:
        data = json.load(handle)
    return [{'id': item['id'], 'kind': 'standard', 'source': 'Rejlers standard methodology',
             'location': ' / '.join(filter(None, (item['chapter'], item['section']))), 'text': item['text'],
             'chapter': item['chapter'], 'section': item.get('section') or ''} for item in data['items']]


def select_excerpts(part, pool, standard, budget, extra_keywords=()):
    keywords = [word.casefold() for word in list(part.get('keywords') or []) + list(extra_keywords)]
    keywords += [word.casefold() for word in re.findall(r'[A-Za-z]{4,}', part.get('heading', ''))]
    categories = set(part.get('categories') or [])
    scored = []
    for order, item in enumerate(pool):
        lowered = item['text'].casefold()
        hits = min(6, sum(lowered.count(word) for word in keywords))
        if not hits and not (categories & set(item['categories'])):
            continue
        # Primary tender documents first; long reference standards cannot win on keyword volume.
        score = hits + 2 * len(categories & set(item['categories'])) + (8 if item.get('primary') else 0)
        # A Tender Bulletin changes the RFT/SOW, so its text must reach the writer first.
        score += 4 if (item.get('rank') or {}).get('tier') == 4 else 0
        if score > 0:
            scored.append((-score, order, item))
    scored.sort()
    chosen, used = [], 0
    chapters = set(part.get('standard') or [])
    std_items = [item for item in standard if item['chapter'] in chapters]
    std_budget = budget * 0.4 if std_items else 0
    for item in std_items:
        size = len(item['text']) + 120
        if used + size > std_budget:
            break
        chosen.append(item)
        used += size
    for _, _, item in scored:
        size = len(item['text']) + 120
        if used + size > budget:
            continue
        chosen.append(item)
        used += size
    return chosen


# --- drafting -------------------------------------------------------------------------------

def _payload(facts, part, excerpts, reviewer_note, package=None):
    return {
        'project': {key: facts.get(key) for key in ('client', 'tender_title', 'quote_ref', 'rft_number', 'company')},
        'part': {'heading': part['heading'], 'package': package, 'reviewer_instructions': reviewer_note or ''},
        'excerpts': [{key: item[key] for key in ('id', 'kind', 'source', 'location', 'text')}
                     | ({'authority': item['rank']['label']} if item.get('rank') else {}) for item in excerpts],
    }


TRANSIENT_PROVIDER_ERRORS = {'provider_unavailable', 'provider_rate_limit', 'provider_timeout'}
RETRY_DELAY_SECONDS = 3
BILLING_ERROR = 'provider_billing'
# The AI service refuses this account or is not set up: a blocked source. The first such answer
# stops every later call of the build (no retry); the build reports it once.
BLOCKED_PROVIDER_ERRORS = {BILLING_ERROR, 'provider_authentication', 'provider_permission', 'provider_dependency_missing',
                           'configuration_missing', 'configuration_invalid', 'unsupported_provider', 'disabled'}
BLOCKED_REASONS = {
    BILLING_ERROR: 'the AI provider account has no credit left',
    'provider_authentication': 'the AI provider rejected the credential',
    'provider_permission': 'the AI provider refused access for this account',
    'provider_dependency_missing': 'the AI client library is not installed on the server',
    'configuration_missing': 'no AI provider model or credential is configured',
    'configuration_invalid': 'the AI provider configuration is invalid',
    'unsupported_provider': 'the configured AI provider is not supported',
    'disabled': 'the AI writer is switched off for this deployment',
}
# Answers given before anything reached the provider: no request, no usage.
NOT_SENT_ERRORS = {'disabled', 'configuration_missing', 'configuration_invalid', 'unsupported_provider',
                   'provider_dependency_missing', 'invalid_input', 'input_too_large', 'invalid_schema',
                   'invalid_instructions'}
PRICING_NOTE = 'Estimated from the RADAI price table (USD per 1M tokens); the provider invoice is authoritative.'


def ai_call_record(result):
    """One provider request as AI usage evidence (provider, model, outcome, reported tokens and
    estimated cost), or None when nothing was sent to the provider."""
    from decimal import Decimal

    error = str(result.get('error_code') or '')
    if result.get('not_sent') or result.get('status') in ('disabled', 'unavailable') or error in NOT_SENT_ERRORS:
        return None
    usage = result.get('usage') or {}
    reported = bool(usage.get('available'))
    tokens_in = int(usage.get('input_tokens') or 0) if reported else 0
    tokens_out = int(usage.get('output_tokens') or 0) if reported else 0
    provider, model = str(result.get('provider') or ''), str(result.get('model') or '')
    cost = Decimal('0')
    if reported and (tokens_in or tokens_out):
        from apps.pid_checker_v2.services.token_accounting import compute_cost_usd

        cost = compute_cost_usd(provider, model, tokens_in, tokens_out)
    return {'provider': provider, 'model': model, 'status': str(result.get('status') or ''), 'error_code': error,
            'usage_reported': reported, 'input_tokens': tokens_in, 'output_tokens': tokens_out,
            'cost_usd': str(cost)}


def ai_usage_summary(calls):
    """The build's AI usage evidence: requests, outcomes, tokens and estimated cost, per model and
    in total. A build that sent nothing records zero requests and zero cost."""
    from decimal import Decimal

    models, errors = {}, {}
    total = Decimal('0')
    for row in calls:
        entry = models.setdefault((row['provider'], row['model']), {
            'provider': row['provider'], 'model': row['model'], 'requests': 0,
            'input_tokens': 0, 'output_tokens': 0, 'cost_usd': Decimal('0')})
        entry['requests'] += 1
        entry['input_tokens'] += row['input_tokens']
        entry['output_tokens'] += row['output_tokens']
        entry['cost_usd'] += Decimal(row['cost_usd'])
        total += Decimal(row['cost_usd'])
        if row['error_code']:
            errors[row['error_code']] = errors.get(row['error_code'], 0) + 1
    return {
        'requests': len(calls),
        'completed': sum(1 for row in calls if row['status'] == 'completed'),
        'failed': sum(1 for row in calls if row['status'] != 'completed'),
        'usage_unreported': sum(1 for row in calls if not row['usage_reported']),
        'input_tokens': sum(row['input_tokens'] for row in calls),
        'output_tokens': sum(row['output_tokens'] for row in calls),
        'cost_usd': str(total),
        'models': [{**entry, 'cost_usd': str(entry['cost_usd'])} for entry in models.values()],
        'errors': errors,
        'pricing': PRICING_NOTE,
    }


class ProviderStop:
    """Shared by every drafting call of one build. Once the AI provider is blocked (no credit,
    rejected credential, not configured), later calls of the build are not sent; calls already in
    flight finish normally. `reason` is the first blocked error code. `calls` keeps one record per
    provider request of the build (AI usage evidence, `ai_call_record`)."""

    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.reason = ''
        self.calls = []

    def note(self, result):
        """Record one provider request (thread safe; drafting runs in parallel)."""
        row = ai_call_record(result if isinstance(result, dict) else {})
        if row is not None:
            with self._lock:
                self.calls.append(row)

    @property
    def tripped(self):
        return self._event.is_set()

    def trip(self, reason=BILLING_ERROR):
        if not self._event.is_set():
            self.reason = reason
        self._event.set()

    @property
    def message(self):
        """One clear sentence for the review screen."""
        return f"AI writer stopped: {BLOCKED_REASONS.get(self.reason, 'the AI provider is unavailable')} ({self.reason})."


def _provider_failure(result):
    """True when the AI service itself failed (as opposed to the tender lacking text)."""
    return str(result.get('error_code') or '').startswith('provider_') or result.get('status') in ('unavailable', 'disabled')


def _call(payload, schema, instructions, stop=None, analyze=None,
          concise='Be concise: at most 250 words and at most 3 open points.'):
    """One AI request with the build's retry and stop rules. `analyze`: the provider entry point (the
    technical-proposal writer by default); `concise`: the instruction added to the one shorter retry."""
    from .email_ai_provider import analyze_technical_proposal_sources

    analyze = analyze or analyze_technical_proposal_sources

    def stopped():
        return stop is not None and stop.tripped

    def send(text):
        result = analyze(payload, schema, instructions=text, output_token_limit=3500)
        if stop is not None:
            stop.note(result)   # every request, retries included, is AI usage evidence
        return result

    if stopped():
        return {'status': 'failed', 'error_code': stop.reason or BILLING_ERROR, 'not_sent': True}
    try:
        result = send(instructions)
        if result.get('error_code') in BLOCKED_PROVIDER_ERRORS:
            if stop is not None:   # a blocked source: stop the build's AI calls once, never retry
                stop.trip(result['error_code'])
            return result
        if result.get('error_code') in TRANSIENT_PROVIDER_ERRORS and not stopped():   # one retry after a short pause
            time.sleep(RETRY_DELAY_SECONDS)
            if not stopped():
                result = send(instructions)
        if result.get('error_code') == 'provider_incomplete' and not stopped():  # output hit the cap: one shorter retry
            result = send(f'{instructions}\n{concise}')
        if result.get('error_code') in BLOCKED_PROVIDER_ERRORS and stop is not None:
            stop.trip(result['error_code'])
        return result
    finally:
        close_old_connections()


def _clean_blocks(raw_blocks, allowed, part_heading=''):
    blocks, dropped, cited = [], 0, set()
    repeated = re.sub(r'[^a-z0-9]', '', part_heading.casefold())
    for block in raw_blocks or []:
        kind = block.get('type')
        citations = [value for value in block.get('citations') or [] if value in allowed]
        text = str(block.get('text') or '').strip()
        if kind == 'heading':
            # Never restate the part or package heading the document already shows.
            key = re.sub(r'[^a-z0-9]', '', text.casefold())
            if key and key not in GENERIC_HEADINGS and not (repeated and repeated in key):
                blocks.append({'type': 'heading', 'level': 2, 'text': text[:200]})
            continue
        if not citations:
            dropped += 1
            continue
        record = {'type': kind, 'text': text[:4000], 'citations': citations}
        if kind == 'bullets':
            record['items'] = [str(item).strip()[:1000] for item in block.get('items') or [] if str(item).strip()]
            if not record['items']:
                dropped += 1
                continue
        if kind == 'table':
            columns = [str(value)[:120] for value in block.get('columns') or []][:8]
            record['columns'] = columns
            record['rows'] = [[str(cell)[:4000] for cell in row][:max(1, len(columns))] for row in block.get('rows') or [] if row]
            if not record['rows']:
                dropped += 1
                continue
            groups = {f'{index}:{column}': [{'text': cell, 'bold': True}]
                      for index, row in enumerate(record['rows']) if row and GROUP_ROW.fullmatch(row[0].strip())
                      for column, cell in enumerate(row) if cell}
            if groups:
                record['cell_runs'] = groups
        cited.update(citations)
        blocks.append(record)
    return blocks, dropped, cited


GROUP_ROW = re.compile(r'[A-H]\.?')   # "A." Process, "B." HSE … in a deliverables list
MAX_OPEN_POINTS = 5
MAX_SECTION_OPEN_POINTS = 8
_PACKAGES_LOCK = threading.Lock()
SCOPE_PART = {'heading': 'SCOPE OF SERVICES', 'categories': ['technical'],
              'keywords': ['scope', 'package', 'sow', 'terms of reference', 'study', 'feed', 'design', 'engineering']}


# Tender packages are usually filed one folder per scope ("3. SOW - P11742/..."), and scopes added
# later arrive as a stand-alone terms of reference ("TOR FOR MODIFICATION WORKS AT ...").
# The package code is the tender's own (whatever its form), read from the folder name.
_SOW_FOLDER = re.compile(r'(?:^|/)(\d{1,2})\s*[.)]\s*(?:SOW|TOR|Scope\s+of\s+Work|Terms\s+of\s+Reference)\s*[-–]\s*'
                         r'([A-Za-z0-9][A-Za-z0-9_.\-]{1,30}?)\s*/', re.I)
_STANDALONE_TOR = re.compile(r'(?:^|/)(TOR\b[^/]*|Terms of Reference[^/]*)\.(?:pdf|docx?)$', re.I)
# A tender issued as one scope-of-work file ("SOW_ASAB-01_Flare Header Purge … study.pdf", Q-102144).
_STANDALONE_SOW = re.compile(r'(?:^|/)((?:SOW|Scope of Work)(?=[\s_\-.(])[^/]*)\.(?:pdf|docx?)$', re.I)


def package_register(pool):
    """Scope packages the tender files define, in tender order: [{'key', 'number', 'code', 'items'}].

    Built from the document structure, not by the AI, so no package is missed or invented.
    Duplicate copies of a stand-alone TOR (e.g. in the RFT and a bulletin) count once. A stand-alone
    scope-of-work file is a package only when the tender has no SOW folders and no stand-alone TOR.
    """
    register, seen_tor, sow_files = {}, {}, []
    for item in pool:
        # The archive path holds the SOW folder ("02_RFT/.../8. SOW - P14462/..."); the name alone does not.
        source = str(item.get('source_path') or item.get('source') or '').replace('\\', '/')
        match = _SOW_FOLDER.search(source)
        if match:
            number, code = int(match.group(1)), match.group(2).upper()
            entry = register.setdefault(code, {'key': code, 'number': number, 'code': code, 'items': []})
            entry['items'].append(item)
            continue
        tor = _STANDALONE_TOR.search(source)
        if tor:
            name = re.sub(r'[-_ ]*\d*$', '', tor.group(1)).strip().casefold()
            key = seen_tor.setdefault(name, f'TOR-{len(seen_tor) + 1}')
            entry = register.setdefault(key, {'key': key, 'number': 1000 + len(seen_tor), 'code': '', 'items': [],
                                              'name': tor.group(1)})
            entry['items'].append(item)
            continue
        sow = _STANDALONE_SOW.search(source)
        if sow:
            sow_files.append((sow.group(1), item))
    if not register:
        seen_sow = {}
        for name, item in sow_files:
            title = re.sub(r'[-_ ]*\d*$', '', name).strip().casefold()
            key = seen_sow.setdefault(title, f'SOW-{len(seen_sow) + 1}')
            entry = register.setdefault(key, {'key': key, 'number': 2000 + len(seen_sow), 'code': '', 'items': [],
                                              'name': name})
            entry['items'].append(item)
    for entry in register.values():   # copies of the same document (RFT and bulletin) count once
        unique, texts = [], set()
        for item in entry['items']:
            text = ' '.join(item['text'].split())[:300]
            if text not in texts:
                texts.add(text)
                unique.append(item)
        # The package's own terms of reference / scope of work first, attachments and standards last.
        entry['items'] = sorted(unique, key=lambda item: _main_document_rank(item.get('source_path') or item['source']))
    return sorted(register.values(), key=lambda entry: entry['number'])


_MAIN_DOCUMENT = re.compile(r'\b(tor|sow|scope of work|terms of reference)\b', re.I)
# A file named only by a document number ("XYZ-03-80-08-0104-1", "30-99-11-0149-1"): a drawing,
# standard or procedure enclosed with the package, not its scope document.
_NUMBER_ONLY = re.compile(r'^(?:[A-Z]+[-_ ])?\d{2,4}(?:[-.]\d{2,4}){2,}(?:[-_ ]\d{1,2})?(?:\s*\(\d+\))?\.\w+$', re.I)


def _main_document_rank(source):
    """Sort key: the package's own scope document first. It is named as a TOR / SOW, or carries the
    package folder's own code ("3. SOW - XY123/XY123-…pdf"); attachments and files named only by a
    document number come last. Read from the tender's own folders, no client numbering."""
    path = str(source or '').replace(chr(92), '/')
    name = path.rsplit('/', 1)[-1]
    folder = _SOW_FOLDER.search(path)
    own_code = bool(folder) and name.casefold().startswith(folder.group(2).casefold())
    return ('attachment' in path.casefold(), not (_MAIN_DOCUMENT.search(name) or own_code), bool(_NUMBER_ONLY.match(name)))


def _register_title(entry):
    if entry['code']:
        name = entry['items'][0]['source'].replace('\\', '/').rsplit('/', 1)[-1]
        name = re.sub(r'\.(pdf|docx?)$', '', name, flags=re.I)
        return f"{entry['code']} – {name}"
    return re.sub(r'[-_ ]*\d*$', '', entry.get('name') or 'Terms of reference').strip()


def scope_packages(pool, standard, facts, config, style):
    """The tender's scope packages, listed once per generation and shared by every part that
    is written per package (scope of services, deliverables).

    When the tender files are organised per scope package (SOW folders, stand-alone TORs), the
    package list is exactly that register; the AI only supplies each package's title from its
    own excerpts. Otherwise the AI lists the packages, and each must cite a tender excerpt.
    """
    with _PACKAGES_LOCK:
        cached = facts.get('_scope_packages')
        if cached is not None:
            return cached
        register = package_register(pool)
        if len(register) >= 2:
            excerpts, owner = [], {}
            for entry in register:
                for item in entry['items'][:2]:          # the opening text of each package's documents
                    excerpts.append(item)
                    owner[item['id']] = entry['key']
            listing = '\n'.join(f"- {entry['key']}: excerpts {', '.join(i['id'] for i in entry['items'][:2])}"
                                for entry in register)
            result = _call(_payload(facts, SCOPE_PART, excerpts, ''), PACKAGE_SCHEMA,
                           f'{style}\nThe tender defines exactly these {len(register)} scope packages, in this '
                           f'order:\n{listing}\nReturn one package per line above, in the same order, with the '
                           f"package's full title as the tender states it (project number first when it has one) "
                           f'and the ids of that package\'s excerpts as citations. Do not add, merge or split packages.',
                           stop=facts.get('_provider_stop'))
            titles = {}
            if result.get('status') == 'completed':
                for item in (result.get('proposal') or {}).get('packages') or []:
                    keys = {owner.get(c) for c in item.get('citations') or []} - {None}
                    title = ' '.join(str(item.get('title') or '').split())[:200]
                    if len(keys) == 1 and title:
                        titles.setdefault(keys.pop(), title)
            packages = [{'title': titles.get(entry['key']) or _register_title(entry), 'key': entry['key'],
                         'citations': [i['id'] for i in entry['items'][:2]], 'items': entry['items']}
                        for entry in register][:MAX_PACKAGES]
            if result.get('status') != 'completed' and not _provider_failure(result):
                result = {'status': 'completed', 'proposal': {'packages': []}}
            if result.get('status') == 'completed':
                result = {**result, 'register': True, 'untitled': [e['key'] for e in register if e['key'] not in titles]}
            cached = facts['_scope_packages'] = (result, packages)
            return cached
        excerpts = select_excerpts(SCOPE_PART, pool, standard, config['author']['excerpt_budget_bytes'] // 2)
        result = _call(_payload(facts, SCOPE_PART, excerpts, ''), PACKAGE_SCHEMA,
                       f'{style}\nList every separate scope package or work item the tender defines, in tender '
                       f'order, each with the ids of the excerpts that define it. Titles only, no descriptions. '
                       f'If the tender has one scope, return one package.',
                       stop=facts.get('_provider_stop')) if excerpts else {
            'status': 'completed', 'proposal': {'packages': []}}
        allowed = {item['id'] for item in excerpts}
        listed = [item for item in (result.get('proposal') or {}).get('packages') or []
                  if str(item.get('title') or '').strip()] if result.get('status') == 'completed' else []
        packages = [item for item in listed if set(item.get('citations') or []) & allowed][:MAX_PACKAGES]
        if result.get('status') == 'completed':
            result = {**result, 'unconfirmed': [str(item['title'])[:120] for item in listed if item not in packages]}
        cached = facts['_scope_packages'] = (result, packages)
        return cached


def _open_points(label, points):
    return [finding('WARN', 'OPEN_POINT', f'{label}: {point}')
            for point in (points or []) if str(point).strip()][:MAX_OPEN_POINTS]


# Parts answered from bid-team inputs ("[Insert …]" fields) or the RFT outline row itself. The model
# never writes them: it added drafting notes ("not in the supplied material", "in this draft") in
# Q-102142 Rev 26. The work schedule stays model-drafted from the governing facts; the PDF acceptance
# check and DURATION_MISMATCH stop a wrong overall duration.
FIXED_PARTS = {'key_personnel', 'experience_reference', 'subcontractors'}


def _uses_deterministic_author(part, facts, config):
    structured = part.get('mode') == 'packages' or part['key'] in ('introduction', 'objective')
    if config.get('rft_driven') and (part['key'] in FIXED_PARTS or part.get('rft_row')):
        return True
    return (config['author'].get('mode') == 'deterministic' or config.get('rft_driven') and structured
            and (part['key'] == 'deliverables' or bool(facts.get('_governing_packages'))))


def draft_part(part, pool, standard, facts, config, reviewer_note=''):
    """Draft one configured part. Returns {'blocks', 'cited', 'findings'}."""
    author = config['author']
    budget = author['excerpt_budget_bytes']
    label = part['heading']
    findings, cited = [], set()
    # The company writing style, then the Sales Proposal Engineering rules (Thomas specification).
    style = '\n'.join(filter(None, (author['style'], author.get('rules'))))
    if part.get('mode') == 'fixed':
        items = [item for item in standard if item['chapter'] in set(part.get('standard') or [])]
        intro = [item for item in items if not item.get('section')]
        rows = [item for item in items if item.get('section')]
        blocks = [{'type': 'paragraph', 'text': item['text'], 'citations': [item['id']]} for item in intro]
        if rows:
            blocks.append({'type': 'table', 'text': '', 'columns': list(part.get('columns') or ['Phase', 'Activities']),
                           'rows': [[item['section'], item['text']] for item in rows],
                           'citations': [item['id'] for item in rows]})
        return {'blocks': blocks, 'cited': {item['id'] for item in items}, 'findings': [] if items else [
            finding('ERROR', 'SECTION_NOT_DRAFTED', f'{label}: the approved standard text is missing')]}
    if part.get('mode') == 'qualification':
        # Approved Rejlers qualification statement layout, with or without AI.
        from .qualification_statement import draft_qualification

        return draft_qualification(part, pool, standard, facts, config, reviewer_note)
    if config.get('rft_driven') and part['key'] == 'definitions':
        from .deterministic_authoring import definitions_part

        return definitions_part(part, pool, facts)
    if _uses_deterministic_author(part, facts, config):
        # No AI: approved standard text and quoted tender clauses only (DEC-TP-001).
        from .deterministic_authoring import draft_part_deterministic

        return draft_part_deterministic(part, pool, standard, facts, config)
    if part.get('mode') == 'packages':
        result, packages = scope_packages(pool, standard, facts, config, style)
        if result.get('status') != 'completed':
            return {'blocks': [], 'cited': set(), 'provider_failed': _provider_failure(result),
                    'findings': [finding('ERROR', 'SECTION_NOT_DRAFTED',
                    f"{label}: could not be drafted ({result.get('error_code') or 'provider unavailable'})")]}
        if not packages:
            return {'blocks': [], 'cited': set(), 'findings': [finding('ERROR', 'SECTION_NOT_DRAFTED',
                    f'{label}: no tender text describes the scope packages')]}
        blocks = []
        jobs = []
        failed_packages = 0
        for title in result.get('unconfirmed') or []:
            findings.append(finding('WARN', 'SCOPE_PACKAGE_UNCONFIRMED',
                                    f'{label}: "{title}" is not described by any tender excerpt and was left out'))
        for number, package in enumerate(packages, 1):
            title = package['title'].strip()
            words = re.findall(r'[A-Za-z]{4,}', title)
            if package.get('items'):
                package_excerpts = select_excerpts(part, list(package['items']), standard, budget // 2,
                                                   extra_keywords=words * 3)
                if not any(item in package['items'] for item in package_excerpts):
                    package_excerpts = list(package['items'][:3]) + package_excerpts
            else:
                package_excerpts = select_excerpts(part, pool, standard, budget // 2, extra_keywords=words * 3)
            jobs.append((number, title, package_excerpts))
        with ThreadPoolExecutor(max_workers=author['parallel_calls']) as executor:
            futures = [(number, title, excerpts_, executor.submit(
                _call, _payload(facts, part, excerpts_, reviewer_note, package=title), BLOCK_SCHEMA,
                f"{style}\n{part['guidance']}\nWrite only about this scope package: {title}. "
                f"Keep it under 450 words.", stop=facts.get('_provider_stop'))) for number, title, excerpts_ in jobs]
            for number, title, excerpts_, future in futures:
                outcome = future.result()
                blocks.append({'type': 'heading', 'level': 2, 'text': f'SCOPE {number}: {title.upper()}'})
                if outcome.get('status') != 'completed':
                    failed_packages += _provider_failure(outcome)
                    findings.append(finding('ERROR', 'SECTION_NOT_DRAFTED',
                                            f"{label} – scope {number}: could not be drafted ({outcome.get('error_code')})"))
                    continue
                clean, dropped, used = _clean_blocks(outcome['proposal'].get('blocks'), {e['id'] for e in excerpts_}, title)
                for block in clean:
                    if block['type'] == 'heading':
                        block['level'] = 3
                blocks.extend(clean)
                cited |= used
                if dropped:
                    findings.append(finding('WARN', 'UNSUPPORTED_STATEMENT_REMOVED',
                                            f'{label} – scope {number}: {dropped} statement(s) without a tender source were removed'))
                findings.extend(_open_points(f'{label} – scope {number}', outcome['proposal'].get('open_points')))
        return {'blocks': blocks, 'cited': cited, 'findings': findings,
                'provider_failed': bool(jobs) and failed_packages == len(jobs)}

    excerpts = select_excerpts(part, pool, standard, budget)
    if not excerpts:
        return {'blocks': [], 'cited': set(), 'findings': [finding('ERROR', 'SECTION_NOT_DRAFTED',
                f'{label}: no tender text relates to this part')]}
    shape = ('Present the result as one table block (columns as described) with a short introductory paragraph.'
             if part.get('mode') == 'table' else 'Keep it under 450 words. Do not repeat the part heading.')
    result = _call(_payload(facts, part, excerpts, reviewer_note), BLOCK_SCHEMA,
                   f"{style}\n{part['guidance']}\n{shape}", stop=facts.get('_provider_stop'))
    if result.get('status') != 'completed':
        return {'blocks': [], 'cited': set(), 'provider_failed': _provider_failure(result),
                'findings': [finding('ERROR', 'SECTION_NOT_DRAFTED',
                f"{label}: could not be drafted ({result.get('error_code') or 'provider unavailable'})")]}
    blocks, dropped, cited = _clean_blocks(result['proposal'].get('blocks'), {item['id'] for item in excerpts}, label)
    if dropped:
        findings.append(finding('WARN', 'UNSUPPORTED_STATEMENT_REMOVED',
                                f'{label}: {dropped} statement(s) without a tender source were removed'))
    findings.extend(_open_points(label, result['proposal'].get('open_points')))
    return {'blocks': blocks, 'cited': cited, 'findings': findings}


def _draft_qualifications(part, pool, standard, facts, config, reviewer_note, style):
    """The Qualification Statement in the company form's layout; the writer supplies only the
    technical and commercial qualification items, each citing the tender excerpt that causes it.
    Without the AI writer (deterministic mode) the tables are open fields and Sales completes them."""
    from proposal_engine.qualifications import normalise_items, qualification_blocks

    label = part['heading']
    if config['author'].get('mode') == 'deterministic':
        return {'blocks': qualification_blocks(facts, config), 'cited': set(), 'findings': [
            finding('WARN', 'OPEN_POINT', f'{label}: qualifications are not drafted without the AI writer; '
                                          f'enter any technical or commercial qualifications')]}
    excerpts = select_excerpts(part, pool, standard, config['author']['excerpt_budget_bytes'])
    if not excerpts:
        return {'blocks': qualification_blocks(facts, config), 'cited': set(), 'findings': []}
    result = _call(_payload(facts, part, excerpts, reviewer_note), QUALIFICATION_SCHEMA,
                   f"{style}\n{part['guidance']}", stop=facts.get('_provider_stop'))
    if result.get('status') != 'completed':
        return {'blocks': [], 'cited': set(), 'provider_failed': _provider_failure(result),
                'findings': [finding('ERROR', 'SECTION_NOT_DRAFTED',
                f"{label}: could not be drafted ({result.get('error_code') or 'provider unavailable'})")]}
    allowed = {item['id'] for item in excerpts}
    proposal = result.get('proposal') or {}
    technical, dropped_technical = normalise_items(proposal.get('technical'), allowed)
    commercial, dropped_commercial = normalise_items(proposal.get('commercial'), allowed)
    findings = []
    if dropped_technical + dropped_commercial:
        findings.append(finding('WARN', 'UNSUPPORTED_STATEMENT_REMOVED',
                                f'{label}: {dropped_technical + dropped_commercial} qualification(s) without a '
                                f'tender source were removed'))
    findings.extend(_open_points(label, proposal.get('open_points')))
    cited = {c for item in technical + commercial for c in item['citations']}
    return {'blocks': qualification_blocks(facts, config, technical, commercial), 'cited': cited, 'findings': findings}


def _previous_parts(blocks):
    """Split a stored section's blocks into {part heading: [blocks after the part marker]}."""
    parts, current = {}, None
    for block in blocks or []:
        if block.get('type') == 'part':
            current = parts.setdefault(block.get('text') or '', [])
        elif current is not None:
            current.append(block)
    return parts


def draft_section(section, pool, standard, facts, config, reviewer_note='', previous_blocks=None):
    """Content for one configured section: authored parts, evidence placeholder or fixed text.

    A part the AI service could not draft keeps its text from `previous_blocks` (the latest
    version) when there is one. The result counts `ai_parts` and `ai_failed` (provider failures).
    """
    kind, label = section['kind'], section['title']
    if kind == 'evidence':
        items = ', '.join(section.get('evidence') or [])
        return {'blocks': [{'type': 'part', 'text': section['title'].upper()},
                           {'type': 'placeholder', 'text': f'[Company evidence to be inserted: {items}]'}],
                'cited': set(), 'findings': [finding('ERROR', 'EVIDENCE_REQUIRED',
                f'{label}: company evidence required ({items}); supplied by the Rejlers Evidence Library')]}
    if kind == 'not_applicable':
        return {'blocks': [{'type': 'part', 'text': section['title'].upper()},
                           {'type': 'paragraph', 'text': 'Not Applicable'}], 'cited': set(), 'findings': []}
    blocks, cited, findings = [], set(), []
    outcomes = []
    previous = _previous_parts(previous_blocks)
    ai_failed = 0
    with ThreadPoolExecutor(max_workers=config['author']['parallel_calls']) as executor:
        futures = [(part, executor.submit(draft_part, part, pool, standard, facts, config, reviewer_note))
                   for part in section.get('parts') or []]
        for part, future in futures:
            outcomes.append((part, future.result()))
    for part, outcome in outcomes:
        # A company form may put lines above its heading and style the heading itself
        # (the qualification statement: RFT title and number, then a centred black heading).
        blocks.extend(outcome.get('lead_blocks') or [])
        style = part.get('heading_style') or {}
        blocks.append({'type': 'part', 'text': part['heading'],
                       **({'align': style['align']} if style.get('align') else {}),
                       **({'runs': [{'text': part['heading'], 'bold': True, 'color': style['color']}]}
                          if style.get('color') else {})})
        kept = previous.get(part['heading']) if outcome.get('provider_failed') else None
        if outcome.get('provider_failed'):
            ai_failed += 1
        if kept:
            blocks.extend(kept)
            cited |= {c for block in kept for c in block.get('citations') or []}
            findings.append(finding('WARN', 'PART_KEPT_FROM_PREVIOUS',
                                    f"{part['heading']}: the AI service was unavailable, so the previous "
                                    f"version's text is kept"))
            continue
        blocks.extend(outcome['blocks'])
        cited |= outcome['cited']
        findings.extend(outcome['findings'])
    # Keep reviewer attention on the most important open points of each section.
    open_points = [item for item in findings if item['code'] == 'OPEN_POINT']
    if len(open_points) > MAX_SECTION_OPEN_POINTS:
        extra = len(open_points) - MAX_SECTION_OPEN_POINTS
        keep = {id(item) for item in open_points[:MAX_SECTION_OPEN_POINTS]}
        findings = [item for item in findings if item['code'] != 'OPEN_POINT' or id(item) in keep]
        findings.append(finding('WARN', 'OPEN_POINTS_SUMMARISED',
                                f"{section['title']}: {extra} further open points were noted while writing"))
    return {'blocks': blocks, 'cited': cited, 'findings': findings,
            'ai_parts': sum(1 for part, _ in outcomes if part.get('mode') != 'fixed'
                            and not (config.get('rft_driven') and part['key'] == 'definitions')
                            and not _uses_deterministic_author(part, facts, config)),
            'ai_failed': ai_failed}


# --- facts ----------------------------------------------------------------------------------

def _ordinal(day):
    return f"{day}{'th' if 11 <= day % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')}"


def revision_facts(version, day, *, rft_driven):
    revision = version if rft_driven else max(0, version - 1)
    return {'revision': revision, 'date': day.strftime('%d %B %Y'),
            'revision_line': f'REV {revision}, {_ordinal(day.day)} {day.strftime("%B %Y").upper()}'}


_TECHNICAL_VALIDITY = re.compile(r'\btechnical\s+bid\b[^.]{0,80}?\b(?:validity|valid)\b[^.]{0,40}?'
                                 r'\[?\s*(\d{2,3})\s*\]?\s*(?:calendar\s+)?days\b', re.I)
_BID_VALIDITY = re.compile(r'\b(?:(technical|commercial)\s+)?(?:bid|offer)\s+validity\b[^.]{0,65}?'
                           r'\[?\s*(\d{2,3})\s*\]?\s*(?:calendar\s+)?days\b', re.I)


def _technical_validity(bulletins, rft):
    def read(items):
        for item in items:
            match = _TECHNICAL_VALIDITY.search(item['text'])
            if match:
                return match[1], item
        for item in items:
            for match in _BID_VALIDITY.finditer(item['text']):
                if (match[1] or '').casefold() != 'commercial':
                    return match[2], item
        return None

    return read(bulletins) or read(rft)


# A package file named by a project code followed by a document number ("XY12345B-30-99-93-…").
_PACKAGE_FILE = re.compile(r'^[A-Z]{1,4}\d{3,7}[A-Z]?[-_ ]\d{2,4}[-.]\d{2,4}[-.]', re.I)


def is_package_document(item):
    """A single scope package's own document: a SOW folder file, a stand-alone TOR (also when a
    bulletin issues it) or a project-coded package file such as 'P14460B-30-99-93-0601-…'.
    A tender's only scope-of-work file is not a package document here: its duration is the
    tender's overall duration."""
    path = str(item.get('source_path') or item.get('source') or '').replace('\\', '/')
    name = path.rsplit('/', 1)[-1]
    return bool(_SOW_FOLDER.search(path) or _STANDALONE_TOR.search(path) or _PACKAGE_FILE.match(name))


ADDRESSEE_PLACEHOLDER = '[Insert addressee name and title]'
_RECIPIENT_KEYS = ('recipient_name', 'recipient_title', 'recipient_company', 'recipient_address', 'recipient_email')


def letter_addressee(deal, rft_driven=True):
    """(facts, provenance) of the covering letter's addressee, from the one source the sales
    letters use: the opportunity's latest EOI letter that names a recipient (the contact detected
    in the correspondence and reviewed in the letter editor; a sent letter before a draft), else the
    CRM client contact. The contact is taken whole from that source, never mixed with another, and
    client master records are not changed."""
    from .letter_context import build_letterhead
    from .letter_extraction import recipient_present

    manager = getattr(deal, 'letters', None)
    found = manager.filter(letter_type='eoi').exclude(status='archived') if manager is not None else []
    letters = sorted(found, key=lambda letter: (letter.status == 'sent', letter.generated_at), reverse=True)
    letter = next((item for item in letters
                   if recipient_present((item.custom_data or {}).get('letterhead') or {})), None)
    provided = {}
    if letter is not None:
        head = letter.custom_data['letterhead']
        provided = {key: str(head.get(key) or '') for key in _RECIPIENT_KEYS}
    letterhead = build_letterhead(deal, {'letterhead': provided} if provided else None)
    facts = {
        'contact_person': letterhead['recipient_name'],
        'contact_details': ', '.join(filter(None, (
            letterhead['recipient_title'], letterhead['recipient_company'], letterhead['recipient_address'],
        ))),
        'contact_email': letterhead['recipient_email'],
        'adnoc_unified_code': letterhead['adnoc_unified_code'],
    }
    source = (f"{letter.get_letter_type_display()} letter of {letter.generated_at:%d %B %Y} (correspondence contact)"
              if letter is not None else 'CRM client contact' if facts['contact_person'] else 'Not found')
    facts['salutation'], greeting_source = _letter_greeting(letter, facts['contact_person'], source)
    if rft_driven:
        facts['contact_person'] = facts['contact_person'] or ADDRESSEE_PLACEHOLDER
    provenance = {key: {'value': facts[key], 'source': source, 'location': label}
                  for key, label in (('contact_person', 'Recipient name'), ('contact_details', 'Recipient details'),
                                     ('contact_email', 'Recipient email'))}
    provenance['salutation'] = {'value': facts['salutation'] or 'Dear Sir/Madam,', 'source': greeting_source,
                                'location': 'Letter greeting'}
    return facts, provenance


_NAMED_GREETING = re.compile(r'dear\s+(?!(?:sir|madam|sirs|sir\s*(?:/|or)\s*madam)\s*[,.:;]?$)\S.{0,80}', re.I)


def _letter_greeting(letter, name, source):
    """(greeting, source) for the covering letter: the named greeting the source EOI letter itself
    uses, else one addressed to the detected contact by name as recorded (no title or gender is
    assumed), else '' (the template's own "Dear Sir/Madam,")."""
    from .letter_context import normalize_body_text

    if letter is not None:
        first = normalize_body_text(letter.body).split('\n', 1)[0].strip()
        if _NAMED_GREETING.fullmatch(first):
            return (first if first[-1] in ',.:;' else f'{first},'), f'{source}: its greeting'
    if name:
        return f'Dear {name},', f'{source}: addressee name'
    return '', 'Template greeting (no addressee found)'


def proposal_facts(quote, pool, config, version):
    deal = quote.deal
    today = date.today()
    addressee, addressee_provenance = letter_addressee(deal, rft_driven=bool(config.get('rft_driven')))
    facts = {
        'quote_ref': deal.deal_code, 'client': quote.client.company_name, 'tender_title': deal.deal_name,
        'company': config['company']['name'], **revision_facts(version, today, rft_driven=bool(config.get('rft_driven'))),
        **addressee,
    }
    if not config.get('rft_driven'):
        facts['project_duration_months'] = deal.project_duration_months
    provenance = {key: {'value': value, 'source': 'Opportunity record'} for key, value in
                  (('quote_ref', facts['quote_ref']), ('client', facts['client']), ('tender_title', facts['tender_title']))}
    if config.get('rft_driven'):
        provenance.update(addressee_provenance)
    from proposal_engine.precedence import fact_order

    # Facts a Tender Bulletin legitimately changes (`bulletin_overrides`: validity, closing dates)
    # come from the latest bulletin first. Identity facts (tender reference, client) come from the
    # Request for Tender first: bulletin forms quote other reference numbers.
    bulletin_first = fact_order(pool)
    rft_first = sorted(pool, key=lambda item: (not RFT_SOURCE.search(item['source'] or ''), not item.get('primary'),
                                               not item.get('requirement')))
    governing = [item for item in rft_first if config.get('governing_rft_source')
                 and item.get('source_key') == config['governing_rft_source']]
    for name, rule in (config.get('facts') or {}).items():
        ordered = bulletin_first if rule.get('bulletin_overrides') else rft_first
        if governing and name in {'rft_title', 'rft_number'}:
            ordered = governing
        if governing and name == 'validity_days':
            bulletins = [item for item in bulletin_first if (item.get('rank') or {}).get('tier') == 4
                         and not item.get('requirement')]
            basis = _technical_validity(bulletins, governing)
            if basis:
                value, item = basis
                facts[name] = value
                provenance[name] = {'value': value, 'source': item['source'], 'location': item['location']}
                if (rank := item.get('rank') or {}).get('tier') == 4:
                    provenance[name]['authority'] = rank['label']
                    original = _technical_validity([], governing)
                    if original and original[0] != value:
                        provenance[name]['supersedes'] = original[0]
            continue
        if rule.get('mode') == 'most_frequent':
            pattern = rule.get('pattern') or _client_pattern(facts['client'])
            if not pattern:
                continue
            counts, first = {}, {}
            # The client record's own spelling for a name the tender writes in another case.
            canonical = {name.casefold(): name for name in _client_names(facts['client'])} if rule.get('client_names') else {}
            for item in ordered:
                for match in re.finditer(pattern, item['text'], 0 if rule.get('client_names') else re.I):
                    value = canonical.get(match.group(1).casefold()) or _name_case(match.group(1))
                    counts[value] = counts.get(value, 0) + 1
                    first.setdefault(value, item)
            if counts:
                value = max(counts, key=lambda key: (counts[key], len(key)))
                facts[name] = value
                provenance[name] = {'value': value, 'source': first[value]['source'],
                                    'location': first[value]['location']}
            continue
        others = rft_first
        if rule.get('overall_only'):
            from .tender_duration import completion_period

            period = completion_period(ordered, rule['pattern'], is_package_document)
            if period:
                provenance[name] = period
                if period.get('value'):
                    facts[name] = period['value']
            continue
        for item in ordered:
            match = re.search(rule['pattern'], item['text'], re.I)
            if match:
                facts[name] = ' '.join(match.group(1).split()).rstrip('.')
                provenance[name] = {'value': facts[name], 'source': item['source'], 'location': item['location']}
                if (item.get('rank') or {}).get('tier') == 4:
                    # Record what the bulletin replaced so the reviewer can see the change.
                    original = next((m.group(1).strip().rstrip('.') for m in (
                        re.search(rule['pattern'], other['text'], re.I) for other in others
                        if (other.get('rank') or {}).get('tier') != 4) if m), None)
                    provenance[name]['authority'] = item['rank']['label']
                    if original and original != facts[name]:
                        provenance[name]['supersedes'] = original
                break
    if config.get('rft_driven'):
        if facts.get('rft_title'):
            facts['tender_title'] = facts['rft_title']
            provenance['tender_title'] = dict(provenance['rft_title'])
        # A parent brand mentioned in the RFT may not name the operating company. Only
        # refine it when the selected package documents explicitly name a single operator.
        brand = facts.get('company_name', '')
        if brand and ' ' not in brand:
            issuer = re.compile(r'\b(?:intended for use by|company\s*:|(?:end[- ]user|client)\s*:)\s*('
                                + re.escape(brand) + r'[- ]+(?!(?:and|or|the|shall|will|must|is|are|of|for|to|in|as)\b)'
                                r'[A-Za-z]+(?:\s+(?:processing|services))?)\b', re.I)
            package_paths = {entry['items'][0].get('source_path') for entry in package_register(pool)}
            operators = {}
            for item in rft_first:
                if item.get('requirement') or (item not in governing and item.get('source_path') not in package_paths):
                    continue
                for match in issuer.finditer(' '.join(item['text'].split())):
                    operators.setdefault(_name_case(match[1]), item)
            if len(operators) == 1:
                name, item = next(iter(operators.items()))
                facts['company_name'] = name
                provenance['company_name'] = {'value': name, 'source': item['source'], 'location': item['location']}
    if facts.get('company_name'):
        # The proposal addresses the client as the tender names it; the CRM record is kept for review.
        facts['client_record'] = facts['client']
        facts['client'] = facts['company_name']
        provenance['client'] = dict(provenance['company_name'])
    if config.get('rft_driven'):
        due = getattr(deal, 'submission_due_date', None)
        if due:
            facts['submission_due_date'] = due.strftime('%d %B %Y')
            provenance['submission_due_date'] = {'value': facts['submission_due_date'], 'source': 'Opportunity record'}
        for key, value in revision_facts(version, today, rft_driven=True).items():
            provenance[key] = {'value': value, 'source': 'Proposal workspace revision'}
    return facts, provenance


LEGAL_FORMS = {'LLC', 'PJSC', 'PSC', 'QPSC', 'QSC', 'WLL', 'PLC', 'JSC', 'SAOG', 'FZE', 'FZCO', 'LTD', 'BV', 'AB', 'AS', 'SA'}


def _name_case(value):
    """A client name as printed: 'XYZ ONSHORE' -> 'XYZ Onshore'. A word the tender writes in capitals
    stays so when it is short (an acronym) or a legal form; others are capitalised. A mixed-case word
    keeps the tender's own casing. No client name is fixed in code."""
    words = ' '.join(str(value).replace('-', ' ').split()).split(' ')
    out = []
    for word in words:
        if word.isupper() and (len(word) <= 5 or word.strip('.') in LEGAL_FORMS):
            out.append(word)
        elif word.isupper() or word.islower():
            out.append(word.capitalize())
        else:
            out.append(word)
    return ' '.join(out)


def _client_names(client):
    from proposal_engine.tender_analysis import client_names

    return client_names({'name': client or ''})


def _client_pattern(client):
    """A pattern finding the opportunity client's names as the tender writes them (the record's
    name, its name without legal form, the acronym it carries in brackets), with the name of an
    operating company that follows it ("<Client> Onshore"). '' when the record has no name."""
    names = _client_names(client)
    names = sorted(names | {name.upper() for name in names}, key=len, reverse=True)
    if not names:
        return ''
    full = '|'.join(re.escape(name) for name in names if ' ' in name)
    short = '|'.join(re.escape(name) for name in names if ' ' not in name)
    # Matched case-sensitively: an operating company follows a one-word name as a capitalised word.
    operating = r'(?:[ \-](?!(?:Shall|Will|Must|The|And|For)\b)[A-Z][a-z]{2,})?'
    return r'\b(' + '|'.join(filter(None, [full, f'(?:{short}){operating}' if short else ''])) + r')\b'


# --- full proposal --------------------------------------------------------------------------

EDITABLE_KINDS = ('authored', 'not_applicable', 'cover', 'letter', 'compliance')
GENERATED_KINDS = ('cover', 'letter', 'compliance')
# A client form's layout, kept through a reviewer's edit of its text (form_builder / fill_form).
FORM_LAYOUT_KEYS = {'heading': ('underline', 'keep_case'), 'paragraph': ('keep_next', 'answer_line'),
                    'table': ('keep_rows', 'label_value', 'signing', 'repeat_rows', 'open_cells')}
MAX_CELL = 600   # characters of an edited table cell; a longer stored cell keeps its own length


def _edited_layout(source, rows, field):
    """The client's merged cells and shading (`cell_layout`) carried to the edited rows, or None when the
    edit no longer fits them. Rows the reviewer added have no merged cells; a removed row takes its own."""
    from difflib import SequenceMatcher

    from proposal_engine.table_layout import valid_layout

    before, layout = [[str(v) for v in row] for row in source.get('rows') or []], source['cell_layout']
    if len(before) != len(layout) or any(len(row) != len(before[0]) for row in [*before, *rows]):
        return None
    if len(rows) == len(before):
        if valid_layout(layout, rows):
            return layout
        raise ValidationError({'blocks': f'{field}: text was typed in a cell the form merges with another; '
                                         f'type it in the visible cell above or to the left.'})
    out = []
    for kind, a0, a1, b0, b1 in SequenceMatcher(None, [tuple(r) for r in before], [tuple(r) for r in rows],
                                                autojunk=False).get_opcodes():
        kept = layout[a0:a1] if kind in ('equal', 'replace') else []
        out += (kept + [[{} for _ in rows[0]] for _ in range(b1 - b0)])[:b1 - b0]
    return out if valid_layout(out, rows) else None


def client_form_section(section):
    """An evidence section that holds the client's form rebuilt as text (not an enclosed document):
    a reviewer edits it like drafted text (RADAI_PROPOSAL_RULES §9, §13)."""
    return (section.get('kind') == 'evidence' and not section.get('attachments')
            and any(block.get('source') == 'client_form' for block in section.get('blocks') or []))


def editable_section(section):
    return section.get('kind') in EDITABLE_KINDS or client_form_section(section)
MAX_EDIT_BLOCKS = 400
MAX_RUNS = 400
MAX_SPACE = 96   # points of space before/after a paragraph
_MARKUP = re.compile(r'<\s*[a-zA-Z/!?]')
_FONT = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 \-]{0,62}$')
_COLOR = re.compile(r'^#[0-9A-Fa-f]{6}$')
_ALIGN = ('left', 'center', 'right', 'justify')
_RUN_KEYS = {'text', 'bold', 'italic', 'underline', 'strike', 'font', 'size', 'color', 'highlight'}
LAYOUT_KEYS = ('banner', 'widths', 'header_shade', 'space_before', 'space_after')


def _line_breaks(text):
    """A "\n" is a line break inside the paragraph (Shift+Enter). Spaces before it are dropped (they
    are not visible); spaces after it indent the next line, as printed, and are kept."""
    return re.sub(r'[ \t]+\n', '\n', text.replace('\r\n', '\n').replace('\r', '\n'))


def _edit_text(value, field, limit, required=True):
    if not isinstance(value, str):
        raise ValidationError({'blocks': f'{field} must be text.'})
    text = _line_breaks(value).strip()
    if required and not text:
        raise ValidationError({'blocks': f'{field} cannot be empty.'})
    if len(text) > limit:
        raise ValidationError({'blocks': f'{field} is longer than {limit} characters.'})
    if _MARKUP.search(text):
        raise ValidationError({'blocks': f'{field} must be plain text, without markup.'})
    return text


def _number(value, low, high, field):
    if type(value) not in (int, float) or value != value or not low <= value <= high:
        raise ValidationError({'blocks': f'{field} must be a number between {low} and {high}.'})
    return round(float(value), 1)


def _edit_runs(value, text, field, limit, required=True):
    """Character formatting of one text: returns (plain text, runs or None).

    The plain text is the runs joined and trimmed; runs without formatting are dropped so plain
    blocks stay plain. Fonts, sizes and colours are whitelisted shapes, never markup."""
    if value is None:
        return _edit_text(text if text is not None else '', field, limit, required), None
    if not isinstance(value, list) or not value or len(value) > MAX_RUNS:
        raise ValidationError({'blocks': f'{field}: provide between 1 and {MAX_RUNS} formatted runs.'})
    runs = []
    for run in value:
        if not isinstance(run, dict) or not isinstance(run.get('text'), str) or set(run) - _RUN_KEYS:
            raise ValidationError({'blocks': f'{field}: a formatted run is invalid.'})
        item = {'text': _line_breaks(run['text'])}
        for flag in ('bold', 'italic', 'underline', 'strike'):
            if run.get(flag) is True:
                item[flag] = True
        if run.get('font') is not None:
            if not isinstance(run['font'], str) or not _FONT.match(run['font']):
                raise ValidationError({'blocks': f'{field}: the font name is invalid.'})
            item['font'] = run['font']
        if run.get('size') is not None:
            item['size'] = _number(run['size'], 6, 72, f'{field} font size')
        for name in ('color', 'highlight'):
            if run.get(name) is not None:
                if not isinstance(run[name], str) or not _COLOR.match(run[name]):
                    raise ValidationError({'blocks': f'{field}: colours are #RRGGBB values.'})
                item[name] = run[name].upper()
        if runs and {k: v for k, v in runs[-1].items() if k != 'text'} == {k: v for k, v in item.items() if k != 'text'}:
            runs[-1]['text'] += item['text']
        else:
            runs.append(item)
    runs[0]['text'] = runs[0]['text'].lstrip()
    runs[-1]['text'] = runs[-1]['text'].rstrip()
    runs = [run for run in runs if run['text']]
    plain = _edit_text(''.join(run['text'] for run in runs), field, limit, required)
    return plain, (runs if any(len(run) > 1 for run in runs) else None)


def _paragraph_format(block, record, field):
    align = block.get('align')
    if align is not None:
        if align not in _ALIGN:
            raise ValidationError({'blocks': f'{field}: alignment is left, center, right or justify.'})
        record['align'] = align
    indent = block.get('indent')
    if indent is not None:
        if not isinstance(indent, dict) or set(indent) - {'left', 'first'}:
            raise ValidationError({'blocks': f'{field}: indent has left and first values in points.'})
        left = _number(indent.get('left', 0), 0, 288, f'{field} left indent')
        first = _number(indent.get('first', 0), -144, 288, f'{field} first-line indent')
        if left or first:
            record['indent'] = {'left': left, 'first': first}
    for key, label in (('space_before', 'space before'), ('space_after', 'space after')):
        if block.get(key) is not None:
            record[key] = _number(block[key], 0, MAX_SPACE, f'{field} {label} (points)')
    if block.get('line_spacing') is not None:
        value = block['line_spacing']
        if type(value) not in (int, float) or value != value or not 0.5 <= value <= 3:
            raise ValidationError({'blocks': f'{field}: line spacing is a multiple between 0.5 and 3.'})
        record['line_spacing'] = round(float(value), 2)


def _runs_list(value, count, field):
    if value is None:
        return [None] * count
    if not isinstance(value, list) or len(value) != count:
        raise ValidationError({'blocks': f'{field}: formatting must match the number of entries.'})
    return value


def validate_section_blocks(original, edited, generated=False):
    """A reviewer's edit of one section, made safe to render.

    Each edited block may name the original block it came from (`ref`, its index). A block that
    keeps its origin keeps that origin's tender citations: the reviewer reworded sourced content.
    New blocks carry no citations and are marked as reviewer-written. Part headings (the fixed
    method-statement chapters) cannot be renamed, removed or reordered. Optional formatting
    (runs, alignment, indents, list markers and levels, table header and cell formatting) is
    validated here and reproduced by the renderer. `generated` sections (cover, letter,
    compliance) have no tender citations.
    """
    if not isinstance(edited, list) or not edited or len(edited) > MAX_EDIT_BLOCKS:
        raise ValidationError({'blocks': f'Provide between 1 and {MAX_EDIT_BLOCKS} blocks.'})
    blocks = []
    for position, block in enumerate(edited, 1):
        if isinstance(block, dict) and isinstance(block.get('rich'), dict):
            # Approved text kept with its Word formatting (proposal_engine.rich_blocks): the
            # reviewer edits its text; the paragraph and table formatting stays.
            from proposal_engine.rich_blocks import RichBlockError, validate_block

            try:
                record = validate_block({k: v for k, v in block.items() if k not in ('citations', 'source')})
            except RichBlockError as error:
                raise ValidationError({'blocks': f'Block {position}: {error}'}) from None
            ref = record.pop('ref', None)
            source = original[ref] if isinstance(ref, int) and 0 <= ref < len(original) else None
            if source is not None and source.get('type') == record['type']:
                record['citations'] = list(source.get('citations') or [])
                if source.get('source'):
                    record['source'] = source['source']
            else:
                record['citations'], record['source'] = [], 'reviewer'
            blocks.append(record)
            continue
        if not isinstance(block, dict) or block.get('type') not in ('part', 'heading', 'paragraph', 'bullets', 'table',
                                                                    'figure'):
            raise ValidationError({'blocks': f'Block {position} has an unsupported type.'})
        ref = block.get('ref')
        source = original[ref] if isinstance(ref, int) and 0 <= ref < len(original) else None
        if source is not None and source.get('type') != block['type']:
            source = None
        kind = block['type']
        if kind == 'figure':
            # Tender figures come only from the tender (DEC-TP-001): keep or remove one, or edit its caption.
            if source is None:
                raise ValidationError({'blocks': 'Tender figures cannot be added; keep or remove the ones placed.'})
            blocks.append(dict(source, text=_edit_text(block.get('text'), f'Block {position} caption', 300)))
            continue
        if kind == 'part':
            if source is None:
                raise ValidationError({'blocks': 'Chapter headings cannot be added or changed.'})
            blocks.append(dict(source))
            continue
        label = f'Block {position}'
        record = {'type': kind}
        if kind == 'heading':
            record['text'], runs = _edit_runs(block.get('runs'), block.get('text'), label, 200)
            record['level'] = block.get('level') if block.get('level') in (1, 2, 3) else 2
        elif kind == 'paragraph':
            # An empty paragraph is a blank line the reviewer added between blocks. A generated
            # paragraph longer than the limit may keep its length, so its section stays editable.
            limit = max(4000, len(str((source or {}).get('text') or '')))
            record['text'], runs = _edit_runs(block.get('runs'), block.get('text'), label, limit, required=False)
            if not record['text']:
                source = None
        elif kind == 'bullets':
            items = block.get('items')
            if not isinstance(items, list) or not items or len(items) > 100:
                raise ValidationError({'blocks': f'{label}: provide between 1 and 100 bullet items.'})
            record['text'], runs = _edit_runs(block.get('runs'), block.get('text') or '', f'{label} introduction', 4000, required=False)
            item_runs = _runs_list(block.get('item_runs'), len(items), f'{label} items')
            pairs = [_edit_runs(item_runs[i], item, f'{label} item', 1000) for i, item in enumerate(items)]
            record['items'] = [plain for plain, _ in pairs]
            if any(formatted for _, formatted in pairs):
                record['item_runs'] = [formatted for _, formatted in pairs]
            markers = block.get('markers')
            if markers is not None:
                if not isinstance(markers, list) or len(markers) != len(items) or set(markers) - {'bullet', 'number'}:
                    raise ValidationError({'blocks': f'{label}: list markers are bullet or number, one per item.'})
                if 'number' in markers:
                    record['markers'] = list(markers)
            levels = block.get('levels')
            if levels is not None:
                if not isinstance(levels, list) or len(levels) != len(items) or any(level not in (0, 1, 2) for level in levels):
                    raise ValidationError({'blocks': f'{label}: list levels are 0, 1 or 2, one per item.'})
                if any(levels):
                    record['levels'] = list(levels)
        else:
            columns, rows = block.get('columns'), block.get('rows')
            header = block.get('header', True) is not False
            stored_rows = (source or {}).get('rows') or []   # a client's own table may be wider or longer than ours
            most = max([8, *(len(row) for row in stored_rows)])
            longest = max([MAX_CELL, *(len(str(cell)) for row in stored_rows for cell in row)])
            if not isinstance(columns, list) or not 1 <= len(columns) <= most:
                raise ValidationError({'blocks': f'{label}: a table has 1 to {most} columns.'})
            if not isinstance(rows, list) or not 1 <= len(rows) <= 300:
                raise ValidationError({'blocks': f'{label}: a table has 1 to 300 rows.'})
            record['text'], runs = _edit_runs(block.get('runs'), block.get('text') or '', f'{label} introduction', 4000, required=False)
            column_runs = _runs_list(block.get('column_runs'), len(columns), f'{label} columns')
            pairs = [_edit_runs(column_runs[i], value, f'{label} column', 120, required=header)
                     for i, value in enumerate(columns)]
            record['columns'] = [plain for plain, _ in pairs]
            if header and any(formatted for _, formatted in pairs):
                record['column_runs'] = [formatted for _, formatted in pairs]
            if not header:
                record['header'] = False
                # A table without a header row keeps the column names it was stored with (the
                # editor has no header row to show them in).
                stored = (source or {}).get('columns')
                if (source is not None and source.get('header') is False and isinstance(stored, list)
                        and len(stored) == len(columns) and not any(record['columns'])):
                    record['columns'] = list(stored)
            cell_runs = block.get('cell_runs') or {}
            if not isinstance(cell_runs, dict) or len(cell_runs) > 2400:
                raise ValidationError({'blocks': f'{label}: cell formatting is invalid.'})
            record['rows'], formatted_cells = [], {}
            for row_index, row in enumerate(rows):
                if not isinstance(row, list) or len(row) > len(columns):
                    raise ValidationError({'blocks': f'{label}: each row has at most one cell per column.'})
                cells = []
                for column, cell in enumerate(row):
                    key = f'{row_index}:{column}'
                    plain, formatted = _edit_runs(cell_runs.get(key), cell, f'{label} cell', longest, required=False)
                    cells.append(plain)
                    if formatted:
                        formatted_cells[key] = formatted
                record['rows'].append(cells)
            unknown = set(cell_runs) - {f'{r}:{c}' for r, row in enumerate(rows) for c in range(len(row))}
            if unknown:
                raise ValidationError({'blocks': f'{label}: cell formatting refers to a missing cell.'})
            if formatted_cells:
                record['cell_runs'] = formatted_cells
            if source is not None:   # a company form's table layout is kept through edits
                for key in ('caption_rows', 'header_fill', 'header_align', 'column_shares', 'table_layout'):
                    if key in source:
                        record[key] = source[key]
                if (not header and source.get('header') is not False and not source.get('columns')
                        and not any(record['columns'])):
                    # a client form's table without a header row stays one (no blank header row)
                    record['columns'] = []
                    record.pop('header', None)
                if source.get('cell_layout'):
                    layout = _edited_layout(source, record['rows'], label)
                    if layout:
                        record['cell_layout'] = layout
        if source is not None:
            for key in FORM_LAYOUT_KEYS.get(kind, ()):
                if source.get(key):
                    record[key] = source[key]
        if runs:
            record['runs'] = runs
        if kind == 'paragraph' and source is not None and source.get('anchor') == 'page_bottom':
            record['anchor'] = 'page_bottom'   # a form's fixed signature area is kept through edits
        _paragraph_format(block, record, label)
        if kind != 'heading':
            if generated:
                record['citations'], record['source'] = [], 'reviewer'
            elif source is not None:
                record['citations'] = list(source.get('citations') or [])
                if source.get('source'):
                    record['source'] = source['source']
            else:
                record['citations'], record['source'] = [], 'reviewer'
        blocks.append(record)
    # An empty paragraph of approved (rich) text is layout (a page break, spacing) and stays.
    blank = lambda item: item['type'] == 'paragraph' and not item['text'] and 'rich' not in item  # noqa: E731
    while blocks and blank(blocks[0]):
        blocks.pop(0)
    while blocks and blank(blocks[-1]):
        blocks.pop()
    if not blocks:
        raise ValidationError({'blocks': 'Keep at least one paragraph, list, table or heading.'})
    parts = lambda items: [b.get('text') for b in items if b.get('type') == 'part']  # noqa: E731
    if parts(blocks) != parts(original):
        raise ValidationError({'blocks': 'Chapter headings must stay in their original order.'})
    from proposal_engine.rich_blocks import upload_titles

    if upload_titles(blocks) != upload_titles(original):
        raise ValidationError({'blocks': 'Keep each Upload Document placeholder. Attach files using the evidence control.'})
    return blocks


def validate_layout(defaults, layout):
    """Reviewer header/footer lines: same number of lines as the template, plain text."""
    if not isinstance(layout, dict) or set(layout) - {'header_lines', 'footer_lines'}:
        raise ValidationError({'layout': 'Provide header_lines and footer_lines.'})
    clean = {}
    for name in ('header_lines', 'footer_lines'):
        lines = layout.get(name, defaults.get(name) or [])
        if not isinstance(lines, list) or len(lines) != len(defaults.get(name) or []):
            raise ValidationError({'layout': f'{name} must keep {len(defaults.get(name) or [])} lines.'})
        clean[name] = [_edit_text(line, f'{name} line', 200, required=False) for line in lines]
    return clean


def validate_title(value):
    return _edit_text(value, 'Section title', 200)


def paragraph_records(section_key, blocks, requirement_ids):
    records = []
    for index, block in enumerate(blocks):
        if block['type'] in ('part', 'heading'):
            continue
        if block['type'] == 'bullets':
            text = '\n'.join(f'• {item}' for item in block.get('items') or [])
            if block.get('text'):
                text = f"{block['text']}\n{text}"
        elif block['type'] == 'table':
            text = '\n'.join(' | '.join(row) for row in [block.get('columns') or []] + (block.get('rows') or []))
        elif block['type'] == 'figure':
            text = f"{block.get('text') or ''} (source: {block.get('source') or 'tender'}, page {block.get('page') or '?'})"
        else:
            text = block.get('text') or ''
        citations = block.get('citations') or []
        digest = hashlib.sha256(f'{section_key}:{index}:{text}'.encode()).hexdigest()[:12]
        kind = block['source'] if block.get('source') in {'reviewer', 'generated'} else block['type']
        records.append({'id': f'PAR-{digest}', 'kind': kind, 'text': text[:100_000],
                        'requirement_ids': [c for c in citations if c in requirement_ids],
                        'evidence_ids': list(citations)})
    return records
