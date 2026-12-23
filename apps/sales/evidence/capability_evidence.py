"""Company evidence for tender requirements (Opportunity Analysis).

Each tender requirement is first compared with approved, in-date Capability Register entries:
in-house -> `verified`, partner -> `verified_partner`, subcontract only -> `subcontract_needed`,
not offered -> `capability_gap`. Remaining requirements are compared with the text of approved,
in-date documents in the Company Evidence Library (DEC-TP-003): `evidence_found` (a cited passage
that a person must confirm) or `unknown`. A missing match never means Rejlers lacks the capability:
only an explicit approved register entry is a gap. Nothing here changes the bid recommendation.
"""
from hashlib import sha256
import json
import logging
import math
import re
import time

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

# Library categories whose roles describe what the company does or has done.
CAPABILITY_ROLES = {'execution', 'experience'}
REQUIREMENT_KEYS = ('scope', 'deliverables', 'disciplines', 'technologies')
REQUIREMENT_LIMIT = 25
TEXT_TTL = 60 * 60 * 24 * 30          # document text, keyed by file hash: never changes
RESULT_TTL = 60 * 60 * 6
READ_BUDGET_SECONDS = 8               # new documents read per request; the rest on the next view
QUOTE_LIMIT = 300
NOTE = ('Verified, partner, subcontracting and gap results come from approved Capability Register entries. '
        'Evidence found means a matching passage exists in an approved company document; a person must '
        'confirm it. Unknown means no approved evidence was found, not that Rejlers lacks the capability.')
# Capability Register delivery -> requirement status. Only an explicit approved entry is a gap.
REGISTER_STATUS = {'in_house': 'verified', 'partner': 'verified_partner',
                   'subcontract_only': 'subcontract_needed', 'not_offered': 'capability_gap'}
STATUSES = (*REGISTER_STATUS.values(), 'evidence_found', 'unknown')

# General English and tender wording that says nothing about a capability.
STOPWORDS = set('''
about above according across after again against also among another apply applicable approved area areas
based been before being below between both bidder bidders by can client company consultant contractor could
date days deliver delivered delivery details during each either ensure every following from full further
given have having however include included includes including into item items less like made make many
more most must need needed other otherwise over part per perform performed performing period please prepare
prepared prior project projects proposal provide provided provides providing purpose relevant required
requirement requirements respect same scope section services service shall should such supply than that
their them then there these they this those through time under until upon used using various very well
were what when where which while will with within without work works would year years
'''.split())
WORD = re.compile(r"[A-Za-z][A-Za-z0-9&/+-]*")


def _terms(text):
    """(content words, adjacent word pairs) used for matching; acronyms such as FEED are kept."""
    words = []
    for token in WORD.findall(text or ''):
        lower = token.casefold().strip('-/')
        if lower in STOPWORDS:
            continue
        if len(lower) >= 4 or (token.isupper() and len(token) >= 2):
            words.append(lower)
    return set(words), {f'{left} {right}' for left, right in zip(words, words[1:])}


def requirement_rows(evaluation):
    """Tender requirements with their tender citation, from the extracted project facts."""
    facts = ((evaluation or {}).get('opportunity_summary') or {}).get('project_facts') or {}
    rows, seen = [], set()
    for kind in REQUIREMENT_KEYS:
        for fact in facts.get(kind) or []:
            text = ' '.join(str(fact.get('value') or fact.get('finding') or '').split())
            key = text.casefold()
            if len(text) < 12 or key in seen or len(_terms(text)[0]) < 2:
                continue
            seen.add(key)
            rows.append({'requirement': text[:QUOTE_LIMIT], 'kind': kind,
                         'source_file': fact.get('source_file', ''), 'source_page': fact.get('source_page', '')})
            if len(rows) >= REQUIREMENT_LIMIT:
                return rows
    return rows


def _passages(chunks):
    for location, text in chunks:
        for passage in re.split(r'(?<=[.;:!?])\s+|\n{1,}', str(text or '')):
            passage = ' '.join(passage.split())
            if len(passage) >= 20:
                yield location, passage


def match_requirements(requirements, documents):
    """Best cited passage per requirement, or unknown. `documents`: [{id, title, ..., chunks}]."""
    indexed = [(document, location, passage, *_terms(passage))
               for document in documents for location, passage in _passages(document.get('chunks') or [])]
    result = []
    for row in requirements:
        words, pairs = _terms(row['requirement'])
        needed = max(3, math.ceil(0.6 * len(words)))
        best = None
        for document, location, passage, passage_words, passage_pairs in indexed:
            shared_pairs = len(pairs & passage_pairs)
            shared_words = len(words & passage_words)
            # A shared phrase plus a second shared word, or most of the requirement's words.
            if not ((shared_pairs and shared_words >= 2) or shared_words >= min(needed, len(words))):
                continue
            score = (3 * shared_pairs + shared_words, -len(passage))
            if best is None or score > best[0]:
                best = (score, document, location, passage)
        if best:
            _, document, location, passage = best
            result.append({**row, 'status': 'evidence_found', 'evidence': {
                'document_id': document['id'], 'title': document['title'], 'version': document['version'],
                'category': document['category_label'], 'page': location,
                'quote': passage[:QUOTE_LIMIT] + ('…' if len(passage) > QUOTE_LIMIT else '')}})
        else:
            result.append({**row, 'status': 'unknown', 'evidence': None})
    return result


def _phrase_terms(phrase):
    """Content words of a register name or wording, if it is specific enough to match alone:
    two or more content words, or one acronym such as FEED or HAZOP."""
    words, _ = _terms(phrase)
    tokens = [token for token in WORD.findall(phrase or '') if token.casefold().strip('-/') in words]
    if len(words) >= 2 or (len(words) == 1 and tokens and tokens[0].isupper() and len(tokens[0]) >= 2):
        return words
    return set()


def match_register(requirements, capabilities):
    """Classify requirements against approved register entries (name or other wording).

    An entry matches when every content word of its name or one of its wordings is in the
    requirement; the most specific match wins. Rows without a match are returned unchanged.
    """
    phrases = [(capability, words) for capability in capabilities
               for words in map(_phrase_terms, [capability['name'], *capability.get('terms', [])]) if words]
    result = []
    for row in requirements:
        words, _ = _terms(row['requirement'])
        best = None
        for capability, phrase in phrases:
            if phrase <= words and (best is None or len(phrase) > best[0]):
                best = (len(phrase), capability)
        if best:
            capability = best[1]
            result.append({**row, 'status': REGISTER_STATUS[capability['delivery']], 'capability': capability,
                           'evidence': None})
        else:
            result.append(row)
    return result


def _document_text(document):
    """[(location, text)] for one library document, cached by its immutable file hash."""
    from ..analysis_content import extract_analysis_chunks
    from ..company_evidence import open_document

    key = f'company-evidence-text:{document.sha256}'
    cached = cache.get(key)
    if cached is not None:
        return cached, False
    stream, name = open_document(document.pk)
    try:
        chunks, _ = extract_analysis_chunks(stream, name, document.size)
    finally:
        stream.close()
    chunks = [[location, text] for location, text in chunks]
    cache.set(key, chunks, TEXT_TTL)
    return chunks, True


def library_documents(today=None):
    """Approved, in-date capability documents with their text (read within a time budget)."""
    from ..company_evidence import categories, validity
    from ..company_evidence_models import CompanyEvidenceDocument

    today = today or timezone.localdate()
    catalogue = categories()
    documents, state = [], {'documents': 0, 'expired_skipped': 0, 'not_read': [], 'unreadable': []}
    started = time.monotonic()
    for document in CompanyEvidenceDocument.objects.filter(status='approved').order_by('category', 'title'):
        category = catalogue.get(document.category)
        if category is None or not CAPABILITY_ROLES & set(category['roles']):
            continue
        if validity(document, today) == 'expired' or (document.valid_from and document.valid_from > today):
            state['expired_skipped'] += 1
            continue
        state['documents'] += 1
        if cache.get(f'company-evidence-text:{document.sha256}') is None \
                and time.monotonic() - started > READ_BUDGET_SECONDS:
            state['not_read'].append(document.title)
            continue
        try:
            chunks, _ = _document_text(document)
        except Exception:
            logger.warning('Company evidence document %s could not be read for capability matching', document.pk)
            state['unreadable'].append(document.title)
            continue
        documents.append({'id': str(document.pk), 'title': document.title, 'version': document.version,
                          'category_label': category['label'], 'chunks': chunks})
    return documents, state


def _library_signature(today):
    from ..company_evidence_models import CompanyEvidenceDocument

    rows = CompanyEvidenceDocument.objects.filter(status='approved').order_by('pk').values_list(
        'pk', 'version', 'sha256', 'category', 'valid_from', 'valid_until')
    return [str(today)] + [[str(value) for value in row] for row in rows]


def capability_evidence(evaluation, today=None):
    """Per-requirement company evidence for the Opportunity Analysis Assessment tab."""
    from ..company_capabilities import active_capabilities, register_signature

    today = today or timezone.localdate()
    requirements = requirement_rows(evaluation)
    key = 'capability-evidence:' + sha256(json.dumps(
        [requirements, _library_signature(today), register_signature()], sort_keys=True, default=str
    ).encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        return cached
    capabilities = active_capabilities(today)
    classified = match_register(requirements, capabilities)
    open_rows = [row for row in classified if 'status' not in row]
    documents, state = library_documents(today)
    matched = iter(match_requirements(open_rows, documents) if documents else [
        {**row, 'status': 'unknown', 'evidence': None} for row in open_rows])
    rows = [row if 'status' in row else next(matched) for row in classified]
    counts = {name: sum(row['status'] == name for row in rows) for name in STATUSES}
    state['register_entries'] = len(capabilities)
    result = {
        'status': 'no_library' if not state['documents'] and not capabilities else (
            'partial' if state['not_read'] or state['unreadable'] else 'ready'),
        'library': state, 'requirements': rows, 'note': NOTE,
        'counts': {'requirements': len(rows), **counts},
    }
    # A partial read is not cached, so the next view continues with the remaining documents.
    if result['status'] != 'partial':
        cache.set(key, result, RESULT_TTL)
    return result
