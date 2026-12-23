"""Commercial terms the tender states: contract type, payment period, delay-penalty cap, retention.

Deterministic and source-first. Each value is read from one sentence of a tender file and keeps
its citation. The wording rules are general contract language used by every client; nothing here
is a company limit. Comparison with approved company criteria happens in commercial_evidence.
"""
import re

TERMS = ('contract_type', 'payment_period', 'delay_penalty_cap', 'retention')
ROW_LIMIT = 8
QUOTE_LIMIT = 400
PERCENT = r'(\d{1,2}(?:\.\d{1,2})?|100)\s*(?:%|percent\b|per\s*cent\b)'
DAYS = r'\(?(\d{1,3})\)?\s*(?:calendar\s+|working\s+|business\s+)?days?\b'

# Common contract forms, stated as the basis of the contract or its price.
CONTRACT_FORM = (r'lump[\s-]+sum|fixed[\s-]+price|reimbursable|time[\s-]+and[\s-]+materials?|t\s*&\s*m|'
                 r'unit[\s-]+rates?|cost[\s-]+plus|schedule\s+of\s+rates|call[\s-]+off')
CONTRACT_TYPE = re.compile(
    r'\b(' + CONTRACT_FORM + r')\s+(?:\w+\s+){0,2}?(?:contract|basis|price|pricing|fee|agreement)\b|'
    r'\bon\s+an?\s+(' + CONTRACT_FORM + r')\b', re.I)
PAYMENT_WORD = r'(?:pay|pays|paying|payments?|paid|payable)'
# Dispute procedures and payments to the bidder's own subcontractors state other periods.
NOT_PAYMENT_TERM = re.compile(r'\b(?:dispute[sd]?|disputing|arbitration|sub-?contractors?)\b', re.I)
PAYMENT = [
    re.compile(r'\b' + PAYMENT_WORD + r'\b[^.;]{0,80}?' + DAYS, re.I),
    re.compile(DAYS + r'\s+(?:from|after|of|following)\s+(?:the\s+)?(?:date\s+of\s+|receipt\s+of\s+)?'
               r'(?:an?\s+|the\s+)?(?:valid\s+|correct\s+|approved\s+|undisputed\s+)?invoices?\b', re.I),
    re.compile(r'\bnet\s*(\d{1,3})\b', re.I),
]
PAYMENT_CONTEXT = re.compile(r'\b(?:' + PAYMENT_WORD + r'|invoices?)\b', re.I)
# "LD" only in capitals, so it is never read inside another word or code.
PENALTY = re.compile(r'\b(?i:liquidated\s+damages|delay\s+(?:damages|penalt(?:y|ies))|'
                     r'penalt(?:y|ies)\s+for\s+(?:delay|late)|late\s+(?:delivery|completion)\s+penalt(?:y|ies))\b|'
                     r'\bLDs?\b')
PENALTY_CAP = re.compile(r'\b(?:cap(?:ped)?|maximum|max\.?|not\s+(?:to\s+)?exceed(?:ing)?|limited\s+to|ceiling|'
                         r'aggregate)\b[^.;%]{0,60}?' + PERCENT, re.I)
RETENTION = [
    re.compile(r'\bretention\b[^.;%]{0,80}?' + PERCENT, re.I),
    re.compile(PERCENT + r'\s+(?:\w+\s+){0,3}?retention\b', re.I),
]
SENTENCE = re.compile(r'(?<=[.;])\s+(?=[A-Z(\d])')


def _sentences(source):
    for chunk in source.get('chunks', []):
        if isinstance(chunk, dict):
            location, body = chunk.get('location', ''), chunk.get('text', '')
        elif isinstance(chunk, (list, tuple)) and len(chunk) == 2:
            location, body = chunk
        else:
            continue
        # PDF lines wrap inside sentences; join them before splitting into sentences.
        text = ' '.join(str(body or '').split())
        for sentence in SENTENCE.split(text):
            if 12 <= len(sentence):
                yield location, sentence


def _row(term, value, number, sentence, source, location):
    quote = sentence if len(sentence) <= QUOTE_LIMIT else sentence[:QUOTE_LIMIT].rstrip() + '…'
    return {'term': term, 'value': value, 'number': number, 'source_text': quote, 'excerpt': quote,
            'source_id': source.get('source_id'), 'source_file': source.get('source_name', ''),
            'source_page': location}


def _number(text):
    value = float(text)
    return int(value) if value.is_integer() else value


def _find(sentence):
    """[(term, value, number)] stated in one sentence."""
    found = []
    for match in CONTRACT_TYPE.finditer(sentence):
        form = ' '.join((match[1] or match[2]).split())
        found.append(('contract_type', form, None))
    if PAYMENT_CONTEXT.search(sentence) and not NOT_PAYMENT_TERM.search(sentence):
        for pattern in PAYMENT:
            match = pattern.search(sentence)
            if match:
                days = int(match[1])
                if days:
                    found.append(('payment_period', f'{days} days', days))
                break
    if PENALTY.search(sentence):
        match = PENALTY_CAP.search(sentence)
        if match:
            found.append(('delay_penalty_cap', f'{match[1]}%', _number(match[1])))
    for pattern in RETENTION:
        match = pattern.search(sentence)
        if match:
            found.append(('retention', f'{match[1]}%', _number(match[1])))
            break
    return found


def _scan(sources):
    terms, seen = {term: [] for term in TERMS}, set()
    for source in sources:
        for location, sentence in _sentences(source):
            for term, value, number in _find(sentence):
                key = (term, value.casefold(), source.get('source_id'), location)
                if key in seen or len(terms[term]) >= ROW_LIMIT:
                    continue
                seen.add(key)
                terms[term].append(_row(term, value, number, sentence, source, location))
    return terms


def commercial_terms(decision_sources, all_sources, project_facts=None):
    """{term: [cited rows]}. The tender's own documents first; other files only for a term they
    leave unstated (general conditions of contract are often filed with reference documents)."""
    terms = _scan(decision_sources)
    missing = [term for term in TERMS if not terms[term]]
    if missing and len(all_sources) > len(decision_sources):
        focused = {id(source) for source in decision_sources}
        wider = _scan([source for source in all_sources if id(source) not in focused])
        for term in missing:
            terms[term] = wider[term]
    # A labelled contract type or pricing model is the tender's own statement of the form.
    labelled = []
    for key in ('contract_type', 'commercial_model'):
        for fact in (project_facts or {}).get(key) or []:
            value = ' '.join(str(fact.get('value') or '').split())
            if value and fact.get('matched_rule') == 'section_or_label' and len(value) <= 120:
                labelled.append({'term': 'contract_type', 'value': value, 'number': None,
                                 'source_text': fact.get('source_text', value), 'excerpt': fact.get('source_text', value),
                                 'source_id': fact.get('source_id'), 'source_file': fact.get('source_file', ''),
                                 'source_page': fact.get('source_page', '')})
    if labelled:
        terms['contract_type'] = (labelled + terms['contract_type'])[:ROW_LIMIT]
    return terms
