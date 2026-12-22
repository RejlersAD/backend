"""Tailored no-AI writer (DEC-TP-004, Phase D, no-AI mode).

Writes each authored section of the tender's own structure from the tender analysis (values with
their file and page) and the method library entry for the tender's work type. Nothing is copied:
no earlier proposal, no stored standard text and no quoted tender clause. A value the analysis
does not hold is an "[Insert ...]" field; the review-screen findings say what a person must add.
"""
import json
import re
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path, PurePosixPath

from .technical_proposal_authoring import finding

METHODS = Path(__file__).resolve().parents[2] / 'proposal_engine' / 'methods'
# Work type (tender analysis classification) -> method library entry. Every method starts from the
# general engineering method; a mixed scope combines the methods of each of its work types.
GENERAL_METHOD = 'general_engineering.json'
METHOD_FILES = {'drafting': 'as_built_drafting.json', 'feed': 'feed_engineering.json', 'study': 'engineering_study.json',
                'detailed_design': 'detailed_design.json', 'epc': 'detailed_design.json',
                'inspection': 'inspection_integrity.json', 'manpower': 'manpower_supply.json', 'pmc': 'pmc.json',
                'hse_assurance': 'hse_assurance.json', 'hse_studies': 'hse_studies.json'}
METHOD_LISTS = ('understanding', 'objectives', 'scope_of_services', 'disciplines', 'inputs', 'roles', 'deliverables',
                'review_process', 'qa', 'checks', 'hse', 'document_control', 'communication', 'risks', 'assumptions',
                'exclusions', 'differentiators')
# File formats and office tools are not engineering software for the method text.
NOT_SOFTWARE = {'pdf', 'excel', 'dwg', 'dgn', 'microsoft project', 'ms project', 'sharepoint'}


PERSON_NAME = re.compile(r'^(?:(?:Mr|Mrs|Ms|Miss|Dr|Eng|Engr)\.?\s+\S.*|[A-Z][\w.\'-]+(?:\s+[A-Z][\w.\'-]+)+)$')


def _contact(analysis):
    """The tender's named contact; a form placeholder ("[insert]") or a word that is no person's
    name (an honorific, or two or more capitalised words) is not used."""
    contact = (analysis.get('client_contact') or {}).get('contact') or {}
    value = ' '.join(str(contact.get('value') or '').split())
    return contact if value and '[' not in value and PERSON_NAME.match(value) else {}


def _contents_sentence(sections):
    """What the proposal answers, named from this tender's own items (RADAI_PROPOSAL_RULES §1)."""
    main = {str(s['number']): ' '.join(s['title'].split()) for s in sections or []
            if not s.get('parent') and s.get('title') and str(s.get('number') or '').isdigit()}
    items = [title.capitalize() if title.isupper() else title for title in main.values()]
    if not items:
        return ''
    # Items with long titles (whole requirement sentences) are counted, not quoted, so that the
    # letter stays one readable page.
    if len(items) > 6 or any(len(title.split()) > 6 for title in items):
        return f"It follows the tender's order for the {len(items)} main technical submission items."
    listed = items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"
    return f"The technical submission is organised under {listed}."


def tailored_letter(analysis=None, company=None, sections=None):
    """The covering letter: no praise paragraphs (decision 3), no unsupported company claims and
    nothing the Rejlers letter heading already gives (the bid focal contact, telephone and email sit
    under "From"). The greeting names the tender's contact; none named: a neutral greeting. The
    contents sentence names this tender's own items."""
    name = _contact(analysis or {}).get('value')
    company = company or {}
    contents = _contents_sentence(sections)
    return [f'Dear {name},' if name else 'Dear Sir or Madam,',
            f"{company.get('name') or 'Rejlers'} is pleased to submit its Technical Proposal for {{tender_title}}.",
            *([contents] if contents else []),
            '{validity_sentence}',
            'Yours sincerely,']


def addressee(analysis, client):
    """The letter's "To:" lines: the tender's contact (or "[Insert contact name]"), the client's full
    name and its address, as the tender gives them."""
    found = analysis.get('client_contact') or {}
    contact = _contact(analysis)
    person = ', '.join(part for part in (contact.get('value'), contact.get('position')) if part) or '[Insert contact name]'
    address = (found.get('address') or {}).get('value') or ''
    if not address or BIDDER.search(address):   # a contractor's or bidder's address is not the client's
        address = '[Insert client address]'
    # The legal name must name the client as the tender does (QAPCO → "Qatar Petrochemical Company
    # (QAPCO) Q.P.J.S.C."); otherwise the client's name is printed.
    legal = found.get('legal_name') or ''
    if not client or ' '.join(client.split()).casefold() not in ' '.join(legal.split()).casefold():
        legal = client
    return '\n'.join([person, legal or client, address])


def _title_words(text):
    return {word.lower() for word in re.findall(r'[A-Za-z]{4,}', text or '')}


def official_title(analysis, crm_title=''):
    """The tender's own title as the tender documents state it (a verified value of the tender
    analysis), for the letter, cover and text; None when the analysis has no verified title. A value
    sharing under two words with the CRM tender name is another field taken as the title (a job
    title, a heading) and is not used."""
    known = _title_words(crm_title)
    governing = (analysis or {}).get('governing') or {}
    titles = ((analysis or {}).get('fields') or {}).get('title') or []
    # The scope document's own cover title names the work as the tender does (not an email subject or
    # the CRM name); used when the tender has exactly one such title.
    covers = {' '.join(str(item.get('value') or '').split()) for item in titles
              if item.get('basis') == 'scope document cover' and item.get('verified')}
    if len(covers) == 1:
        return covers.pop()
    if 'title' in governing or 'title' in ((analysis or {}).get('needs_confirmation') or []):
        titles = [governing['title']] if governing.get('title') else []
    for item in titles:
        value = ' '.join(str(item.get('value') or '').split())
        if (item.get('verified') and 8 <= len(value) <= 250 and '[' not in value
                and (not known or len(known & _title_words(value)) >= 2)):
            return value
    return None


def reference_kind(analysis):
    """The tender's own name for its reference ("Tender No.: RFQ # …" → "RFQ"), for the letter's
    "Your Ref."; None when the tender does not say."""
    if 'reference' in ((analysis or {}).get('needs_confirmation') or []):
        return None
    reference = ((analysis or {}).get('governing') or {}).get('reference') or next(
        iter(((analysis or {}).get('fields') or {}).get('reference') or []), None) or {}
    if not reference.get('value'):
        return None
    found = re.search(r'\b(RF[QTP])\b[\s#:.No]*' + re.escape(str(reference['value'])),
                      str(reference.get('excerpt') or ''), re.I)
    return found[1].upper() if found else None


def draft_revision(quote):
    """The revision this draft will be issued as: the next one after the last finalized issue (0 first)."""
    from .models import QuoteTechnicalProposalVersion

    issued = [value for value in QuoteTechnicalProposalVersion.objects.filter(
        quote=quote, content__build_meta__issue__stage='final').values_list(
        'content__build_meta__issue__revision', flat=True) if isinstance(value, int)]
    return max(issued) + 1 if issued else 0


def tailored_facts(quote, analysis, facts):
    """Facts a tailored build sets: the addressee and one revision on the cover, header and letter."""
    revision = draft_revision(quote)
    line = str(facts.get('revision_line') or '')
    kind = reference_kind(analysis)
    title = official_title(analysis, facts.get('tender_title') or '')
    return {'addressee': addressee(analysis, facts.get('client') or ''), 'revision': revision,
            **({'rft_kind': kind} if kind else {}),
            **({'tender_title': title} if title else {}),
            'draft_status': f'Rev. {revision} Draft',
            # the designed cover's "REV n, <date>" line carries the same revision
            **({'revision_line': re.sub(r'^REV\s+\d+', f'REV {revision}', line)} if line else {})}


SHORT_WORDS = {'a', 'an', 'and', 'as', 'at', 'by', 'for', 'from', 'in', 'into', 'of', 'on', 'or', 'the', 'to', 'with',
               'new', 'all', 'any', 'per', 'via', 'up', 'off', 'out', 'is', 'be', 'are', 'its', 'our', 'own', 'work',
               # common words that are not acronyms when a heading is in capitals
               'list', 'plan', 'team', 'data', 'time', 'cost', 'site', 'case', 'form', 'note', 'part', 'item', 'page',
               'rate', 'type', 'unit', 'role', 'risk', 'area', 'line', 'tool', 'user', 'term', 'tax', 'card', 'bank',
               'copy', 'key', 'map', 'kit', 'set', 'use', 'day', 'days', 'year', 'name', 'date', 'sign', 'safe',
               'call', 'flow', 'main', 'gas', 'oil', 'tank', 'pipe', 'gap', 'plot', 'room', 'yard', 'law', 'fire'}


def tidy_heading(text, title, client):
    """A heading in normal case, never in capitals: the item's own title as the tender writes it, or a
    capitalised sub-heading in sentence case keeping acronyms. The defined term COMPANY becomes the
    client's name; other long capitalised words ("CONTRACTOR") are written normally."""
    key = lambda value: re.sub(r'\W', '', str(value)).casefold()
    letters = re.findall(r'[A-Za-z]', str(text))
    in_capitals = bool(letters) and sum(letter.isupper() for letter in letters) >= 0.7 * len(letters)
    if key(text) == key(title):
        base = title
    elif not in_capitals:   # already in normal case ("Package A – QRA and Related Studies"): as written
        base = str(text)
    else:
        keep = {word for word in re.findall(r'[A-Za-z&/]+', title) if word.isupper() and len(word) > 1}
        words = []
        for word in str(text).split():
            core = re.sub(r'[^\w&/]', '', word)
            if (core in keep or re.fullmatch(r'[IVX]{1,4}|[A-Z]{1,3}\d+|\d\w*', core)
                    or core.casefold() in client.casefold().split()
                    # a short acronym (BAB, CDS, FEED, F&G), not a short word written in capitals
                    or core.isupper() and len(core.replace('&', '')) <= 4 and core.casefold() not in SHORT_WORDS):
                words.append(word)
            else:
                words.append(word.lower() if word.isupper() else word)
        base = ' '.join(words)
    base = re.sub(r'\bCOMPANY\b', client, base)
    base = re.sub(r'\b[A-Z]{6,}\b', lambda m: m.group(0) if m.group(0).casefold() == client.casefold()
                  else m.group(0).capitalize(), base)
    return base[:1].upper() + base[1:]


def _tidy_parts(blocks, section, client):
    return [{**block, 'text': tidy_heading(block.get('text') or '', section['title'], client), 'keep_case': True}
            if block.get('type') in ('part', 'heading') else block for block in blocks]


def item_name(name):
    """A requested document's name for its upload line: without the request verb ("To provide
    another …", "Submission of …") and without capitals used as defined terms."""
    name = re.sub(r'^(?:bidder\s+to\s+provide|to\s+provide|provide|submission\s+of)\s+(?:another\s+|an?\s+|the\s+)?',
                  '', name.strip(), flags=re.I)
    return re.sub(r'\b[A-Z]{6,}\b', lambda m: m.group(0).capitalize(), name)


@lru_cache(maxsize=8)
def _method_file(name):
    return json.loads((METHODS / name).read_text(encoding='utf-8'))


def work_types(analysis):
    """The tender's work types: the ones a person confirmed (a mixed scope is confirmed as several),
    else the classified type when the analysis is sure enough. An uncertain classification gives
    none: no work-type method is chosen or mixed in by guess (RADAI_PROPOSAL_RULES §3)."""
    work = (analysis.get('classification') or {}).get('work_type') or {}
    known = {key for key, _, _ in _work_type_options()}
    confirmed = (work.get('confirmed') or {}).get('values') or []
    if confirmed:
        return [key for key in dict.fromkeys(confirmed) if key in known]
    if work.get('confidence') == 'low':
        return []
    return [work['value']] if work.get('value') in known else []


def work_type_unconfirmed(analysis):
    """True when the type of work is uncertain and no person has confirmed it."""
    work = (analysis.get('classification') or {}).get('work_type') or {}
    return not (work.get('confirmed') or {}).get('values') and work.get('confidence') == 'low'


def _work_type_options():
    from proposal_engine.tender_analysis import WORK_TYPES

    return WORK_TYPES


def _merge(methods):
    """One method from several: the first (strongest) work type leads the steps, purpose and
    schedule; the lists of every work type are combined without repeats."""
    lead = methods[0]
    merged = {**lead, 'title': ' and '.join(dict.fromkeys(m['title'] for m in methods)),
              'status': 'approved' if all(m.get('status') == 'approved' for m in methods) else 'draft',
              'components': [{'work_type': m.get('work_type'), 'title': m['title'], 'status': m.get('status')}
                             for m in methods]}
    for key in METHOD_LISTS:
        seen, values = [], []
        for method in methods:
            for value in method.get(key) or []:
                # Two methods saying nearly the same line ("reviewed by the lead engineer" / "by the
                # lead assessor") print it once (RADAI_PROPOSAL_RULES §5).
                words = re.findall(r'[a-z0-9]+', json.dumps(value[0] if isinstance(value, list) else value).casefold())
                if not any(SequenceMatcher(None, words, other).ratio() >= 0.8 for other in seen):
                    seen.append(words)
                    values.append(value)
        if values:
            merged[key] = values
    return merged


def method_for(analysis):
    """The method for this tender: each of its work types' methods combined, on top of the general
    engineering method (RADAI_PROPOSAL_RULES §11); a tender of no known type gets the general one."""
    names = [METHOD_FILES[work] for work in work_types(analysis) if work in METHOD_FILES]
    methods = [_method_file(name) for name in dict.fromkeys(names)]
    general = _method_file(GENERAL_METHOD)
    if not methods:
        return {**general, 'components': [{'work_type': 'general', 'title': general['title'],
                                           'status': general.get('status')}],
                **({'unconfirmed': True} if work_type_unconfirmed(analysis) else {})}
    merged = _merge(methods)
    # The general method is the base: it fills only what the work-type methods do not cover.
    filled = [key for key in general if key not in merged]
    for key in filled:
        merged[key] = general[key]
    if any(key in METHOD_LISTS or key in ('steps', 'durations', 'mobilization') for key in filled):
        merged['components'].append({'work_type': 'general', 'title': general['title'], 'status': general.get('status')})
        if general.get('status') != 'approved':
            merged['status'] = 'draft'
    return merged


def _role(analysis, source, page):
    for run in analysis.get('parts') or []:
        if run['source'] == source and run['from'] and page and run['from'] <= page <= run['to']:
            return run['role']
    return 'general'


def tender_values(analysis, facts):
    fields, governing = analysis.get('fields') or {}, analysis.get('governing') or {}
    client = (facts.get('company_name') or (fields.get('client') or [{}])[0].get('value') or '[Insert client name]')
    software = []
    for item in fields.get('software') or []:
        name = item['value']
        if name.casefold() in NOT_SOFTWARE or _role(analysis, item['source'], item.get('page')) not in {'scope', 'bulletin'}:
            continue
        if not any(name.casefold() in other.casefold() or other.casefold() in name.casefold() for other in software):
            software.append(name)
    sites = [item['value'] for item in fields.get('sites') or []
             if _role(analysis, item['source'], item.get('page')) in {'scope', 'instructions', 'bulletin'}
             and re.search(rf"{re.escape(client)}|industrial\s+(?:city|area)", item['value'], re.I)][:3]
    contract = (analysis.get('classification') or {}).get('contract_type') or {}
    work_order = release_term(contract)
    standards = [item['value'] for item in fields.get('standards') or []
                 if item.get('basis') == 'client document enclosed in the tender']
    # The tender's packages (scopes), each read from its own scope document; else as the tender
    # basis read them (bulletins first).
    packages = list(facts.get('_tailored_packages') or []) or [
        {'number': p.get('number'), 'code': p.get('code') or '', 'title': ' '.join(str(p.get('title') or '').split()),
         'duration': (p.get('duration') or {}).get('value') or '',
         'tor': PurePosixPath(str(((p.get('tor') or [{}])[0]).get('source') or '')).name}
        for p in ((facts.get('_tender_basis') or {}).get('packages') or []) if p.get('title')]
    completion = facts.get('completion_period')
    completion = completion.get('value') if isinstance(completion, dict) else completion
    # The completion period the tender basis resolved (bulletins first) governs a package's own duration.
    duration = (governing.get('duration') or {}).get('value')
    if not duration and 'duration' not in (analysis.get('needs_confirmation') or []):
        duration = completion
    duties = _scope_responses(facts.get('_requirements') or [], facts.get('client'))
    return {
        'client': client,
        'scope_responses': duties,
        'drawing_approver': 'senior discipline engineer' if 'approval' in duties else 'lead engineer',
        'packages': packages,
        'software': ', '.join(software) or '[Insert the software the tender requires]',
        'review_period': (governing.get('review_cycle') or {}).get('value') or '[Insert the client review period]',
        'duration': duration or '[Insert the contract duration]',
        'work_order': work_order,
        'sites': ', '.join(sites) or '[Insert the work locations]',
        'client_standards': standards,
        'acronyms': analysis.get('acronyms') or [],
        **quantity_values(analysis),
    }


RELEASE_TERM = re.compile(r'\b((?:contract\s+release|call[- ]off|work|task|service|purchase|release)\s+orders?)'
                          r'(?:\s*\(\s*([A-Z]{2,5})s?\s*\))?', re.I)


def release_term(contract):
    """How the work is released, in the tender's own words ("each contract release order (CRO)",
    "each call-off order"), read from the contract-type evidence; no fixed wording per client."""
    counts, short = {}, {}
    for item in contract.get('evidence') or []:
        for match in RELEASE_TERM.finditer(str(item.get('excerpt') or '')):
            term = re.sub(r'orders$', 'order', ' '.join(match.group(1).split()).casefold())
            counts[term] = counts.get(term, 0) + 1
            if match.group(2):
                short.setdefault(term, match.group(2).upper())
    if counts:
        term = max(counts, key=lambda key: (counts[key], len(key)))
        return f"each {term}" + (f" ({short[term]})" if term in short else '')
    return 'each call-off order' if contract.get('value') == 'call_off' else 'the work'


def _short_names(columns):
    """Column names without a group label the first one carries ("Document Format CAD Available")."""
    names = list(columns)
    if len(names) > 1:
        longest_other = max(len(name.split()) for name in names[1:])
        words = names[0].split()
        if len(words) > longest_other:
            names[0] = ' '.join(words[len(words) - longest_other:])
    return names


def quantity_values(analysis):
    """Quantities from the tender's quantity table (read locally, OCR where needed); none read: a field."""
    tables = [table for table in analysis.get('quantity_tables') or [] if table.get('total')]
    unverified = sum(len(table.get('unverified') or []) for table in tables)
    if not tables or unverified or any((t['total'], t['columns']) != (tables[0]['total'], tables[0]['columns'])
                                       for t in tables[1:]):
        return {'quantities': '[Insert the drawing quantities from the tender scope]', 'quantity_rows': [],
                'quantity_unverified': unverified}
    table = tables[0]
    rows = [[name, f'{value:,}'] for name, value in zip(_short_names(table['columns']), table['columns'].values())]
    return {'quantities': f"{table['total']:,} in total, as estimated in the tender", 'quantity_rows': rows,
            'quantity_total': f"{table['total']:,}", 'quantity_unverified': len(table.get('unverified') or [])}


# --- each package's own scope document (RADAI_PROPOSAL_RULES §3, §5) ------------------------------

SCOPE_FILE = re.compile(r'(?:^|[/\\_\-\s(])(?:SOW|TOR|scope\s+of\s+(?:work|services)|terms\s+of\s+reference|'
                        r'technical\s+specification\s+for\s+services)(?=$|[/\\_\-\s.)])', re.I)
SUPPORTING = re.compile(r'\b(?:attachment|annex\w*|appendix|standard|specification|procedure|guideline|manual|'
                        r'requirements?|form|template|drawing|datasheet|data\s+sheet)s?\b', re.I)
PAGE = re.compile(r'\bpage\s+(\d+)', re.I)


def _source_pages(source, first=None, last=None):
    """[(page, text)] of one tender source, its chunks joined per page (a page range when given)."""
    pages = {}
    for index, chunk in enumerate(source.get('chunks') or [], 1):
        match = PAGE.search(str(chunk.get('location') or ''))
        page = int(match.group(1)) if match else index
        if (first and page < first) or (last and page > last):
            continue
        pages.setdefault(page, []).append(str(chunk.get('text') or ''))
    return [(page, '\n'.join(texts)) for page, texts in sorted(pages.items())]


def _path(source):
    return str(source.get('source_path') or source.get('source_name') or '').replace('\\', '/')


def _document_number(pages):
    """The scope document's own number as its first pages print it ("Document No.: …"), never the file name."""
    for _, text in pages[:2]:
        match = re.search(r'\b(?:document|doc\.?)\s*(?:no\.?|number)\s*[:.]?\s*([A-Z0-9][A-Z0-9\-/.]{5,40}[A-Z0-9])', text, re.I)
        if match and re.search(r'\d', match.group(1)):
            return match.group(1)
    return ''


def _scope_share(analysis, path):
    """The share of a file's pages the tender analysis read as scope."""
    total = scope = 0
    for run in analysis.get('parts') or []:
        if run.get('source') == path and run.get('from'):
            pages = (run.get('to') or run['from']) - run['from'] + 1
            total += pages
            scope += pages if run.get('role') == 'scope' else 0
    return scope / total if total else 0


def scope_documents(sources, analysis, register=()):
    """[(number, code, title, [source], [(first page, last page)] or None)]: the tender's packages
    and the scope document of each. The package register (one TOR/SOW per package) comes first;
    otherwise the pages the tender analysis read as scope (only those pages: the standards,
    HSE rules or price schedules bound between them in one file are not scope); otherwise the
    scope documents by name."""
    by_path = {_path(source): source for source in sources}
    out = []
    for number, entry in enumerate(register or [], 1):
        paths = [path for path in (entry.get('candidate_paths') or
                                   [item.get('source_path') or item.get('source') for item in entry.get('items') or []])
                 if path]
        docs = [by_path[path.replace('\\', '/')] for path in dict.fromkeys(paths) if path.replace('\\', '/') in by_path]
        if docs:
            out.append((entry.get('number') if isinstance(entry.get('number'), int) and entry['number'] < 1000 else number,
                        entry.get('code') or '', entry.get('title') or '', docs[:1], None))
    if out:
        return out
    runs = [run for run in analysis.get('parts') or [] if run.get('role') == 'scope' and run.get('source') in by_path]
    # When the tender has a scope document of its own (a file that is mostly scope), a "scope of services"
    # section inside another file (a contract annexure, a form) is not a further package.
    dedicated = {path for path in {run['source'] for run in runs} if _scope_share(analysis, path) >= 0.6}
    if dedicated:
        runs = [run for run in runs if run['source'] in dedicated]
    if runs:
        grouped = {}
        for run in runs:
            grouped.setdefault(run['source'], []).append(run)
        for path, items in grouped.items():
            spans = []
            for first, last in sorted((r['from'] or 1, r['to'] or 9999) for r in items):
                if spans and first <= spans[-1][1] + 1:   # touching parts read as one run
                    spans[-1] = (spans[-1][0], max(spans[-1][1], last))
                else:
                    spans.append((first, last))
            out.append((len(out) + 1, '', '', [by_path[path]], spans))
    else:
        named = [source for path, source in by_path.items()
                 if SCOPE_FILE.search(PurePosixPath(path).name) and not SUPPORTING.search(PurePosixPath(path).stem)
                 and 'attachment' not in path.casefold()]
        seen = set()
        for source in named:
            key = source.get('sha256') or _path(source)
            if key not in seen:
                seen.add(key)
                out.append((len(out) + 1, '', '', [source], None))
    return out


def _answers(item, requirements):
    """Tender requirements a scope item restates (same document and page, same words): the item
    answers them explicitly (RADAI_PROPOSAL_RULES §3)."""
    words = set(re.findall(r'[a-z]{4,}', (item.get('excerpt') or item['text']).casefold()))
    if len(words) < 4:
        return []
    out = []
    for row in requirements:
        if row.get('page') not in (None, item.get('page')):
            continue
        other = set(re.findall(r'[a-z]{4,}', str(row.get('requirement_text') or '').casefold()))
        if other and len(words & other) / min(len(words), len(other)) >= 0.75:
            out.append(row['id'])
    return out


def annual_staff_statement(text):
    from proposal_engine.scope_reader import PERIOD

    return bool(re.search(r'\b(?:deploy(?:ment)?|provide|assign|supply|mobilise|mobilize|station)\b.{0,80}'
                          r'\b(?:personnel|staff|engineers?|specialists?|services at .{0,40}premises)\b', text, re.I)
            and any(re.match(r'\s+(?:per|each)\s+year\b', text[m.end():], re.I) for m in PERIOD.finditer(text))
            and not re.search(r'\b(?:up to|at most|maximum|on request|if requested)\b', text, re.I))


def _drawing_allocations(answer):
    """Read explicit category counts, preserving their grouping within each client reply."""
    headings = list(re.finditer(r'(?P<category>[\w/ -]{2,40}?)\s*\((?P<count>\d+)\s*(?:nos?\.?|items?)?\)\s*:',
                                answer, re.I))
    for i, heading in enumerate(headings):
        subject = heading['category'].strip()
        body = answer[heading.end():headings[i + 1].start() if i + 1 < len(headings) else None].lower()
        if re.search(r'\bno\b[^.;]*\b3d model', body):
            if 'update' in body and 'existing cad' in body:
                action = 'Revise the native CAD drawings only.'
            elif 'conver' in body and 'cad' in body:
                action = 'Convert to CAD without 3D work.'
            else:
                continue
        elif ('3d model' in body and 'develop' in body and 'extract' in body
              and 'isometric' in body and re.search(r'\b(?:ga|general arrangement)\b', body)):
            action = 'Develop the model and extract isometrics and general arrangement drawings.'
        else:
            continue
        yield f"{subject} ({heading['count']}): {action}"


def clarification_controls(requirements):
    """Only interpret explicit client decisions. Other replies remain in the review matrix."""
    from proposal_engine.precedence import sort_key
    from proposal_engine.scope_reader import PERIOD

    candidates = {}
    for row in requirements:
        if not row.get('client_answer') or row.get('candidate_outcome') == 'incomplete_fragment':
            continue
        text = row['requirement_text'].lower()
        if re.search(r'\b(?:optional|unless|except|only if|at the bidder.s option)\b', text):
            continue
        rank = sort_key(row['authority_rank'])

        def record(topic, response):
            candidates.setdefault(topic, []).append((rank, response, row['id']))

        allocations = list(_drawing_allocations(row['requirement_text']))
        if allocations:
            record('allocation:' + row['id'], ' '.join(allocations))
        if re.search(r'\b(?:personnel|staff|specialists|engineers)\b', text) and re.search(
                r'\b(?:may request|on request|upon request|if requested|when requested)\b', text):
            limit = re.search(r'\b(?:up to|at most|a maximum of)\s+', text)
            period = PERIOD.match(text, limit.end()) if limit else None
            if period and re.match(r'\s+(?:per|each)\s+year\b', text[period.end():]):
                trigger = 'an official request' if 'official request' in text else 'request'
                activities = (' Assign site visits, 2D drafting and 3D modelling as requested.'
                              if all(t in text for t in ('site visit', '2d drawings', '3d models')) else '')
                record('annual_staff', f'Additional personnel are deployed only on {trigger}, '
                                       f'for up to {period[0]} per year.{activities}')
        if re.search(r'\b(?:no|without (?:any )?)\s*(?:commitment|guarantee)\b.{0,45}\bminimum (?:quantit|demand)', text):
            record('minimum', 'There is no guaranteed minimum volume of work.')
        if re.search(r'\b(?:does not involve|shall not|must not|excludes?)\s+updat(?:e|ing) '
                     r'(?:an? |the )?existing 3d models?\b', text) and re.search(
                         r'\b(?:develop|build|create)\s+(?:a )?new 3d models?\b', text):
            basis = (' from field mark-ups and sketches' if 'sketch' in text and re.search(r'mark[ -]?up', text)
                     else '')
            record('new_models', f'Build new 3D models{basis}. Existing models remain unchanged.')
        if re.search(r'\b(?:provide|supply)\b.{0,24}red[ -]?line', text) and 'update the existing cad' in text:
            record('cad_changes', 'Apply client redlines to the corresponding existing CAD drawings.')
        if re.search(r'convert pdf[/ ]image drawings into cad', text) and 'new cad' in text and (
                'site visit' in text and 'hand markup' in text):
            record('cad_conversion', 'Convert image and PDF originals to CAD. For new CAD drawings, '
                                     'visit the site and translate the supplied hand mark-ups into CAD.')
    controls = {}
    for topic, choices in candidates.items():
        best = min(choice[0] for choice in choices)
        leading = [(text, rid) for rank, text, rid in choices if rank == best]
        controls[topic] = {'text': leading[0][0] if len({text for text, _ in leading}) == 1 else '',
                           'answers': [rid for _, rid in leading]}
    return controls


def technical_output_issues(requirements, outputs):
    """Check both issued formats, including retained reviewer text, without modifying them."""
    controls = clarification_controls(requirements)
    issues = []
    for label, body in outputs.items():
        body = ' '.join(body.casefold().split())
        sentences = re.split(r'(?<=[.!?])\s+', body)
        for topic, control in controls.items():
            ref = ', '.join(control['answers'])
            if not control['text']:
                issues.append(f'{label}: conflicting client replies ({ref}).')
                continue
            if topic == 'annual_staff':
                if any(annual_staff_statement(sentence) for sentence in sentences):
                    issues.append(f'{label}: fixed annual deployment conflicts with the request limit ({ref}).')
                limit = control['text'].split('up to ')[1].split(' per year')[0] + ' per year'
                if not any('request' in s and 'up to ' + limit in s for s in sentences):
                    issues.append(f'{label}: missing deployment condition or upper limit ({ref}).')
            if topic == 'new_models':
                if re.search(r'\b(?:updat(?:e|ing|ed)|modif(?:y|ying)) (?:the |an? )?(?:existing )?3d models?\b'
                             r'|\bexisting 3d models?,? where available\b', body):
                    issues.append(f'{label}: model update conflicts with new model development ({ref}).')
                if not re.search(r'\b(?:develop|build|create)\s+(?:a )?new 3d models?\b', body):
                    issues.append(f'{label}: new model development not found ({ref}).')
            if topic == 'minimum' and not re.search(r'\bno guaranteed minimum\b', body):
                issues.append(f'{label}: missing non-guaranteed demand basis ({ref}).')
            if topic.startswith('allocation:') and control['text'].casefold() not in body:
                issues.append(f'{label}: check drawing quantities and work categories against {ref}.')
    return issues


def tailored_packages(sources, analysis, facts, register=()):
    """Every package with what its own scope document says (background, objectives, work,
    interfaces, deliverables, duration), for the scope and deliverables writers."""
    from proposal_engine.scope_reader import read_lots, read_scope

    basis = {str(p.get('code') or p.get('number')): p for p in (facts.get('_tender_basis') or {}).get('packages') or []}
    requirements = facts.get('_requirements') or []
    controls = clarification_controls(requirements)
    packages = []
    for number, code, title, docs, spans in scope_documents(sources, analysis, register):
        pages = [page for source in docs for first, last in (spans or [(None, None)])
                 for page in _source_pages(source, first, last)]
        if not pages:
            continue
        # Packages the scope document defines under its own headings ("PACKAGE A – …"): their services
        # are listed per package; the rest of the document (shared requirements) is read as usual.
        lots, rest = read_lots(pages)
        scope = read_scope(rest if lots else pages)
        scope['lots'] = lots
        source_path = _path(docs[0])
        rows = [row for row in requirements if (row.get('source_path') or row.get('source_file')) in {source_path, docs[0].get('source_name')}]
        for subject in ('background', 'objectives', 'work', 'interfaces', 'deliverables'):
            for item in scope[subject]:
                item['answers'] = _answers(item, rows)
        # The same scope read twice (one document filed under two names) is one package.
        signature = tuple(' '.join(item['text'].split()).casefold() for subject in ('work', 'deliverables')
                          for item in scope[subject]) + tuple(lot['title'] for lot in lots)
        if signature and any(other.get('_signature') == signature for other in packages):
            continue
        known = basis.get(code) or basis.get(str(number)) or {}
        duration = ((known.get('duration') or {}).get('value') if isinstance(known.get('duration'), dict)
                    else known.get('duration')) or (scope['periods'][0]['value'] if scope['periods'] else '')
        packages.append({'number': number, 'code': code, 'title': ' '.join(str(known.get('title') or title or '').split()),
                         'duration': duration, 'tor': '', 'document_number': _document_number(pages),
                         'scope': scope, 'source': source_path, '_signature': signature})
    if len(packages) == 1 and not packages[0]['title']:
        packages[0]['title'] = str(facts.get('tender_title') or '')
    if len(packages) == 1 and 'annual_staff' in controls:
        scope = packages[0]['scope']
        scope['work'] = [item for item in scope['work'] if not annual_staff_statement(item['text'])]
    for package in packages:
        package.pop('_signature', None)
        package['title'] = package['title'] or f"Package {package['number']}"
    return packages


def _fill(text, values):
    return re.sub(r'\{(\w+)\}', lambda m: str(values.get(m.group(1), m.group(0))), text)


def _p(text):
    return {'type': 'paragraph', 'text': text, 'citations': [], 'source': 'generated'}


def _h(text):
    return {'type': 'heading', 'level': 2, 'text': text}


def _bullets(text, items):
    return {'type': 'bullets', 'text': text, 'items': list(items), 'citations': [], 'source': 'generated'}


def _table(columns, rows):
    return {'type': 'table', 'columns': list(columns), 'rows': [list(row) for row in rows], 'citations': [],
            'source': 'generated', 'keep_rows': True}


def _no_method(label):
    return ([_p('[Insert the method for this scope: work steps, roles, checks and deliverables]')],
            [finding('ERROR', 'METHOD_MISSING', f'{label}: no method library entry for this work type; write the method.')])


def _rows(items, v):
    return [[_fill(str(cell), v) for cell in row] for row in items]


def _list(method, key, v):
    return [_fill(item, v) for item in method.get(key) or []]


SCOPE_SUBJECTS = ('background', 'objectives', 'work', 'interfaces', 'deliverables')


def _scope_items(package, subject, rewrite):
    """(texts, requirement ids) of one subject of a package's scope document, rewritten."""
    texts, answers, seen = [], [], set()
    for item in ((package.get('scope') or {}).get(subject) or []):
        text = rewrite(item['text'])
        if not text:
            continue
        # Punctuation inside an action can distinguish quantities, limits and drawing IDs.
        key = ' '.join(text.rstrip(' .;').split())
        if key not in seen:
            if subject == 'background' and len(texts) >= 3:
                continue
            seen.add(key)
            texts.append(text)
        answers.extend(item.get('answers') or [])
    return texts, list(dict.fromkeys(answers))


def _answering(block, answers):
    return {**block, 'answers': answers} if answers else block


def has_scope(package, *subjects):
    return any((package.get('scope') or {}).get(subject) for subject in subjects or SCOPE_SUBJECTS)


def without_repeats(texts):
    """Each statement once (§5 "say each thing once"): a line repeated, or contained at the start of a
    longer line of the same list, is left out; the first full wording is kept."""
    keys = [tuple(re.findall(r'[a-z0-9]+(?:\.\d+)*', text.casefold())) for text in texts]
    kept = []
    for index, (text, key) in enumerate(zip(texts, keys)):
        if key and not any(other[:len(key)] == key and (len(other) > len(key) or later < index)
                           for later, other in enumerate(keys) if later != index):
            kept.append(text)
    return kept


def package_scope_blocks(package, v, subjects=('background', 'objectives', 'work', 'interfaces', 'duration')):
    """What this package's own scope document asks for, as Rejlers' understanding and commitments:
    background, objectives, the work Rejlers will carry out, the client's inputs and interfaces, and
    the duration. Each block records the tender requirements it restates (`answers`)."""
    from proposal_engine.scope_reader import as_commitment, as_statement

    client = v['client']
    blocks = []
    if 'background' in subjects:
        texts, answers = _scope_items(package, 'background', lambda t: as_statement(t, client))
        if texts:
            blocks.append(_answering(_p(' '.join(texts)), answers))
    if 'objectives' in subjects:
        promotional = re.compile(
            r'\b(?:world[- ]class|largest|leading|leader|award-winning|heritage|founded|established\s+in)\b', re.I)
        texts, answers = _scope_items(
            package, 'objectives',
            lambda t: '' if promotional.search(t) else as_statement(t, client).rstrip('.:'))
        texts = [t for t in texts if not re.search(r'\b(?:following|as\s+follows|below)\b', t, re.I)]
        if texts:
            blocks.append(_answering(_bullets(f"The work is to achieve the following for {client}:", texts), answers))
    if 'work' in subjects and (package.get('scope') or {}).get('lots'):
        blocks += lot_blocks(package, v)
    if 'work' in subjects:
        advisory = re.compile(
            r'^(?:the )?(?:contractor|consultant|supplier|vendor|bidder)\s+(?:should|may)\b', re.I)

        def work_action(text):
            if re.match(rf'^(?:\d+\)\s*)?(?:the )?{re.escape(client)}\s+(?:will|shall|must)\b', text, re.I):
                return ''
            if advisory.match(text):
                return ''
            stated, text = text, _work_wording(text)
            if ':' in stated and stated.split(':', 1)[1].strip(' ,;') == text:
                if re.fullmatch(r'(?:the )?contractor shall submit monthly progress reports?\.?', text, re.I) and any(
                        'monthly progress report' in item['text'].lower() and 'meeting' in item['text'].lower()
                        for item in package['scope']['work']):
                    return ''
            if re.search(r'\b(?:medical|interviews?|candidates?|shortlist|attrition|personnel|'
                         r'optional|may request|as requested|if requested)\b', text, re.I):
                return ''
            return as_commitment(text, client)

        texts, answers = _scope_items(package, 'work', work_action)
        texts = without_repeats(texts)
        if texts:
            blocks.append(_answering(_bullets('Rejlers will:', texts), answers))
        recommendations, recommendation_answers = _scope_items(
            package, 'work', lambda text: as_statement(text, client) if advisory.match(text) else '')
        if recommendations:
            blocks.append(_answering(_bullets('Recommendations stated in the tender:', recommendations),
                                     recommendation_answers))
    if 'interfaces' in subjects:
        texts, answers = _scope_items(package, 'interfaces', lambda t: as_statement(t, client).rstrip('.:'))
        texts = [t for t in texts if not re.search(r'\b(?:following|as\s+follows|below)\b', t, re.I) or len(t) > 60]
        if texts:
            blocks.append(_answering(_bullets(f"Inputs, interfaces and exclusions specified by {client}:", texts), answers))
    if 'duration' in subjects and package.get('duration'):
        blocks.append(_p(f"The duration stated in the tender for this scope is {package['duration']}."))
    return blocks


def lot_name(lot, acronyms=()):
    from proposal_engine.tender_analysis import title_case

    title = title_case(lot['title'], set(acronyms)) if lot['title'].isupper() else lot['title']
    return f"{lot['kind']} {lot['code']} – {title}"


def lot_blocks(package, v):
    """The packages one scope document defines, each with the services the tender lists under it (in
    the proposal's terms), then the open choice of what Rejlers offers: never confirmed automatically
    (RADAI_PROPOSAL_RULES §7)."""
    from proposal_engine.scope_reader import as_statement

    lots = package['scope']['lots']
    blocks = [_p(f"The scope is organised in {len(lots)} packages. The services listed by {v['client']} "
                 f"under each package are:")]
    for lot in lots:
        blocks.append({'type': 'heading', 'level': 3, 'text': lot_name(lot, v.get('acronyms') or ())})
        groups = {}
        for item in lot['items']:
            text = as_statement(item['text'], v['client']).rstrip('.')
            if text:
                groups.setdefault(item.get('group') or '', []).append(text)
        if not groups:
            blocks.append(_p(f"The services of this package are as stated in {_terms_of_reference(package)}."))
        for group, items in groups.items():
            blocks.append(_bullets(f'{group}:' if group else '', items))
    blocks.append(_p('[Insert the packages Rejlers offers for and, for each, the services delivered with Rejlers staff '
                     'and those delivered through approved specialist subcontractors]'))
    return blocks


def _package_heading(package, v):
    return {'type': 'heading', 'level': 3, 'text': f"Scope {package['number']}: {_package_name(package, False)}"}


def _packages_scope(v, subjects=('background', 'objectives', 'work', 'interfaces', 'duration')):
    """The scope blocks of every package; one package needs no package heading."""
    packages = v.get('packages') or []
    blocks = []
    for package in packages:
        written = package_scope_blocks(package, v, subjects)
        if len(packages) > 1:
            blocks.append(_package_heading(package, v))
        if written:
            blocks += written
        else:
            blocks.append(_p(f"The work follows {_terms_of_reference(package)}"
                             + (f"; its duration stated in the tender is {package['duration']}." if package.get('duration')
                                else '.')))
    return blocks


def understanding_blocks(method, v):
    """Understanding of the objectives and scope: each package as its own scope document describes
    it, then how Rejlers delivers it (the method library for the tender's work types)."""
    blocks = []
    packages = v.get('packages') or []
    if len(packages) > 1:   # the tender's packages, numbered as the tender numbers them
        blocks += [_h('Introduction'),
                   _p(f"{v['client']} has invited Rejlers to tender for {len(packages)} packages:"),
                   *[_p(_package_name(p)) for p in packages]]
    blocks.append(_h('Understanding of the objectives and scope'))
    scoped = any(has_scope(p, 'background', 'objectives', 'work') for p in packages)
    if scoped:
        blocks += [_p(_fill((method.get('understanding') or [method['purpose']])[0], v))]
        blocks += _packages_scope(v)
    else:
        blocks += [_p(_fill(text, v)) for text in method.get('understanding') or [method['purpose']]]
        if method.get('objectives'):
            blocks.append(_bullets(f"Rejlers will deliver the following outcomes for {v['client']}:",
                                   _list(method, 'objectives', v)))
    if v.get('sites') and not v['sites'].startswith('['):
        blocks.append(_p(f"Work locations named in the tender: {v['sites']}."))
    if method.get('scope_of_services'):
        blocks += [_h('How Rejlers delivers the services'),
                   _table(['Service', 'What Rejlers does'], _rows(method['scope_of_services'], v))]
    if packages and not scoped:
        blocks.append(_h('Scope of services'))
        blocks += _packages_scope(v)
    return blocks


def definitions_blocks(method, v):
    rows = [['Client', v['client']], ['Contractor', (v.get('company') or {}).get('name') or 'Rejlers'],
            ['Work order', 'A release of work under the contract: one package or a defined part of it']]
    if len(v.get('packages') or []) > 1:
        rows.append(['Package', f"One of the {len(v['packages'])} scopes of the tender, with its own Terms of Reference"])
    return [_table(['Term', 'Meaning in this proposal'], rows)]


def intro_blocks(method, v):
    packages = v.get('packages') or []
    blocks = [_p(_fill(method['purpose'], v))]
    if len(packages) > 1:
        blocks += [_p(f"{v['client']} has invited Rejlers to tender for {len(packages)} packages:"),
                   *[_p(_package_name(p)) for p in packages]]
    blocks += _packages_scope(v, ('background',)) if any(has_scope(p, 'background') for p in packages) else []
    return blocks


def objective_blocks(method, v):
    packages = v.get('packages') or []
    if any(has_scope(p, 'objectives') for p in packages):
        return _packages_scope(v, ('objectives',))
    blocks = [_p(_fill(text, v)) for text in method.get('understanding') or []]
    if method.get('objectives'):
        blocks.append(_bullets(f"Rejlers will deliver the following outcomes for {v['client']}:", _list(method, 'objectives', v)))
    if v.get('sites') and not v['sites'].startswith('['):
        blocks.append(_p(f"Work locations named in the tender: {v['sites']}."))
    return blocks or [_p(_fill(method['purpose'], v))]


def services_blocks(method, v):
    blocks = _packages_scope(v, ('work', 'interfaces', 'duration'))
    if method.get('scope_of_services'):
        blocks += [_h('How Rejlers delivers the services'),
                   _table(['Service', 'What Rejlers does'], _rows(method['scope_of_services'], v))]
    return blocks


def _terms_of_reference(package):
    """The package's scope document by the number it prints, never by file name (§8)."""
    number = package.get('document_number')
    return f'the scope document {number}' if number else 'the scope document issued with the tender for this package'


def overview_blocks(method, v):
    steps = [[step, _fill(activity, v), _fill(output, v)] for step, activity, output in method['steps']]
    return [_p(_fill(method['purpose'], v)),
            _p(f"The work is carried out at {v['sites']} and in the Rejlers office, and is released through {v['work_order']}."),
            _table(['Step', 'Activity', 'Output'], steps)]


# What a work statement is about, when it is not a step of the technical work itself: listed under its
# own heading after the stages, never mixed into them. The first match in this order wins.
SUBJECT_GROUPS = (
    ('Health, safety and site rules', re.compile(r'\b(?:ppe|protective equipment|safety|permits? to work|medical|'
                                                 r'hse (?:plan|training|rules?|requirements?|procedures?))\b', re.I)),
    ('Software and equipment', re.compile(r'\b(?:software|hardware|workstations?|licen[cs]es?)\b', re.I)),
    ('People and resources', re.compile(r'\b(?:personnel|candidates?|shortlist(?:ed)?|staff|workforce|manpower|'
                                        r'resources|mobili[sz]e|mobili[sz]ation|interviews?)\b', re.I)),
    ('Project management and reporting', re.compile(r'\b(?:progress|monthly|weekly|each month|project management|'
                                                    r'execution plan|programmer?|kick[- ]?off|close[- ]*out|meetings?)\b', re.I)),
)
STAGE_PATTERNS = (
    ('Inputs and planning', re.compile(r'\b(?:surveys?|collect|gather|review.*(?:data|information)|inspect|verify|'
                                       r'site verification|identify|register of|input|basis)\b', re.I)),
    ('Engineering and preparation', re.compile(r'\b(?:design|develop|prepare|draft|model|calculate|analyse|analyze|'
                                                r'update|convert|draw|study|assess|perform|repeat)\b', re.I)),
    ('Checks and assurance', re.compile(r'\b(?:check|review(?:ed)?|approve|validate|audits?|quality|test)\b', re.I)),
    ('Issue and close-out', re.compile(r'\b(?:submit|issue|deliver|transfer|hand ?over|upload)\b', re.I)),
)
STAGE_CONTROLS = {
    'Inputs and planning': 'Confirm the available inputs, information gaps, interfaces and acceptance basis before work starts.',
    'Engineering and preparation': 'Develop the listed activities from the agreed inputs and maintain the current work record.',
    'Checks and assurance': 'Record the applicable checks, resolve comments and retain the review evidence for each issue.',
    'Issue and close-out': 'Issue the required outputs in the stated format and close the associated comments and registers.',
}


def _work_wording(text):
    """A work statement without the list introduction it was read with ("These services include …: ")."""
    if re.match(r'^these services (?:shall|will) include\b.*\bfollowing:', text, re.I):
        text = text.split(':', 1)[1].strip(' ,;')
    return re.sub(r'\bawarded (?=contractor\b)', '', text, flags=re.I)


def _activity_group(text):
    """The one heading an activity is listed under: its subject, else the stage of its first step."""
    for name, pattern in SUBJECT_GROUPS:
        if pattern.search(text):
            return name
    found = [(match.start(), index) for index, (_, pattern) in enumerate(STAGE_PATTERNS) if (match := pattern.search(text))]
    return STAGE_PATTERNS[min(found)[1]][0] if found else 'Engineering and preparation'


def _source_actions(v):
    from proposal_engine.scope_reader import as_commitment

    actions = []
    for package in v.get('packages') or []:
        for item in (package.get('scope') or {}).get('work') or []:
            if re.match(rf'^(?:\d+\)\s*)?(?:the )?{re.escape(v["client"])}\s+(?:will|shall|must)\b',
                        item['text'], re.I) or re.search(
                            r'\b(?:optional|if requested|as requested|may be requested)\b', item['text'], re.I) or re.match(
                                r'^(?:the )?(?:contractor|consultant|supplier|vendor|bidder)\s+(?:should|may)\b',
                                item['text'], re.I):
                continue
            text = as_commitment(_work_wording(item['text']), v['client'])
            if text:
                actions.append((text, item.get('answers') or [], package))
    return actions


def tender_method_rows(v):
    """([stage or subject, [(activity, [scope], answers)], control, scopes], answers): every activity
    read from the tender, once, under the stage or subject it belongs to."""
    grouped = {name: {} for name, _ in (*STAGE_PATTERNS, *SUBJECT_GROUPS)}
    answers = []
    for text, refs, package in _source_actions(v):
        text = text.rstrip(' .;')
        entry = grouped[_activity_group(text)].setdefault(' '.join(text.split()).casefold(), (text, [], []))
        scope = package.get('title') or f"Scope {package['number']}"
        if scope not in entry[1]:
            entry[1].append(scope)
        entry[2].extend(ref for ref in refs if ref not in entry[2])
        answers.extend(refs)
    rows = []
    for name, found in grouped.items():
        if found:
            activities = list(found.values())
            scopes = list(dict.fromkeys(scope for _, listed, _ in activities for scope in listed))
            rows.append([name, activities, STAGE_CONTROLS.get(name, ''), ', '.join(scopes)])
    return rows, list(dict.fromkeys(answers))


def work_breakdown_blocks(v):
    """The tender's own activities: a short table of the stages with their controls, then each stage
    (and each other subject) as a sub-heading with its activities as bullets."""
    rows, _ = tender_method_rows(v)
    if not rows:
        return []
    several = len(v.get('packages') or []) > 1
    stages = [[name, control, *([scopes] if several else [])] for name, _, control, scopes in rows if control]
    blocks = [_h('Tender-specific work breakdown')]
    if stages:
        blocks.append(_table(['Stage', 'Control and review point', *(['Applicable scope'] if several else [])], stages))
    for name, activities, _, _ in rows:
        blocks.append({'type': 'heading', 'level': 3, 'text': name})
        by_scope = {}
        for text, scopes, refs in activities:
            by_scope.setdefault(', '.join(scopes) if several else '', []).append((text, refs))
        for scope, listed in by_scope.items():
            blocks.append(_answering(_bullets(f'{scope}:' if scope else '', [text for text, _ in listed]),
                                     list(dict.fromkeys(ref for _, refs in listed for ref in refs))))
    return blocks


def activities_once(understanding, execution):
    """The understanding of the scope without the activity list the execution methodology sets out by
    stage right after it: each activity is written once, and the list's place points to it."""
    def key(text):
        return ' '.join(str(text).rstrip(' .;').split()).casefold()

    listed = {key(item) for block in execution if block.get('type') == 'bullets' for item in block.get('items') or []}
    out, scope = [], ''
    for block in understanding:
        if block.get('type') == 'heading':
            match = re.match(r'(Scope [^:]+):', str(block.get('text') or ''))
            scope = match[1] if match else scope
        if block.get('type') == 'bullets' and block.get('text') == 'Rejlers will:':
            rest = [item for item in block['items'] if key(item) not in listed]
            if len(rest) < len(block['items']):
                out.append(_p(f"The activities{f' of {scope}' if scope else ''} are listed by stage under "
                              f"“Tender-specific work breakdown”."))
                if rest:
                    out.append({**block, 'text': 'Rejlers will also:', 'items': rest})
                continue
        out.append(block)
    return out


def engineering_blocks(method, v):
    blocks = [_h('Discipline activities'), _table(['Discipline', 'Activities'], _rows(method['disciplines'], v))] \
        if method.get('disciplines') else []
    return blocks + [*quantity_blocks(method, v), _h('Inputs from ' + v['client']),
                     _bullets('For each work order, Rejlers will check which inputs are available:', _list(method, 'inputs', v)),
                     *review_blocks(method, v), *risk_blocks(method, v), *assumption_blocks(method, v)]


def subcontractor_blocks(method, v):
    return [_p('[Insert the proposed subcontractors, their scope and their approval status with '
               f"{v['client']}, or state that Rejlers performs all the work with its own staff]")]


# Multi-part items (an execution plan with fixed parts): each part writes one subject.
PART_WRITERS = ((r'^appendix\s+i\b(?!i)', 'mobilization_blocks'), (r'^definitions?\b', 'definitions_blocks'),
                (r'^introduction', 'intro_blocks'), (r'^objective', 'objective_blocks'),
                (r'scope\s+of\s+(?:services|work)', 'services_blocks'),
                (r'success\s+factor|\bwhy\b|differentiat|added\s+value', 'why_blocks'),
                (r'execution\s+overview', 'overview_blocks'), (r'engineering\s+execution', 'engineering_blocks'),
                (r'project\s+control|schedule', 'schedule_blocks'), (r'communication', 'communication_blocks'),
                (r'health|safety|\bhse\b', 'hse_blocks'), (r'document', 'document_control_blocks'),
                (r'experience', 'experience_blocks'), (r'subcontract', 'subcontractor_blocks'),
                (r'deliverables', 'deliverables_blocks'), (r'quality', 'quality_blocks'),
                (r'assumption|exclusion', 'assumption_blocks'), (r'organi[sz]ation|resources', 'resources_blocks'),
                (r'mobili[sz]', 'mobilization_blocks'), (r'\brisks?\b', 'risk_blocks'))


def _package_name(package, numbered=True):
    name = f"{package['title']} ({package['code']})" if package.get('code') else package['title']
    return f"{package['number']} {name}" if numbered else name


def execution_blocks(method, v):
    steps = [[step, _fill(activity, v), _fill(output, v)] for step, activity, output in method['steps']]
    blocks = [_h('Execution methodology'), _p(_fill(method['purpose'], v)),
              _p(f"The work is carried out at {v['sites']} and in the Rejlers office, and is released through {v['work_order']}.")]
    blocks += work_breakdown_blocks(v)
    blocks += [_h('Work breakdown and workflow'), _table(['Step', 'Activity', 'Output'], steps)]
    if method.get('disciplines'):
        blocks += [_h('Discipline activities'), _table(['Discipline', 'Activities'], _rows(method['disciplines'], v))]
    for control in v.get('clarifications', {}).values():
        if control['text']:
            blocks.append(_answering(_p(control['text']), control['answers']))
    blocks += [*quantity_blocks(method, v),
               _h('Inputs from ' + v['client']),
               _bullets('For each work order, Rejlers will check which inputs are available:', _list(method, 'inputs', v)),
               *review_blocks(method, v)]
    return blocks


def _technical_duty(source, client):
    """Recognize complete duties, not isolated keywords in a longer obligation."""
    from proposal_engine.scope_reader import NUMBER_WORDS

    text = source.lower()
    if client:
        text = re.sub(rf'(?<!\w){re.escape(client.lower())}(?!\w)', 'client', text)
    text = re.sub(r'^(?:the )?(?:contractor|consultant|supplier|vendor|bidder) ', '', text.rstrip('.'))
    text = re.sub(r'\bmust\b', 'shall', text)
    period = r'(\d+|[a-z-]+) ((?:(?:working|calendar|business) )?(?:days?|weeks?|months?|hours?))'
    notice = re.fullmatch(r'shall notify (?:the )?(?:client|owner|employer) at least ' + period +
                          r' in advance of (?:any )?(scaffolding|lifting equipment|site access) required for '
                          r'(site measurements|site surveys|inspections|verification visits)'
                          r'(?:, allowing (?:the )?(?:client|owner|employer) to make the necessary arrangements)?', text)
    if notice and (notice[1] in NUMBER_WORDS or notice[1].isdigit()):
        return 'advance_access', (f'When {notice[3]} is needed for {notice[4]}, Rejlers will notify the client '
                                  f'at least {notice[1]} {notice[2]} in advance.')
    replacement = re.fullmatch(r'(?:the )?notice period shall be at least ' + period +
                               r',? and (?:the )?replacement shall not disrupt service continuity', text)
    if replacement and (replacement[1] in NUMBER_WORDS or replacement[1].isdigit()):
        return 'continuity', (f'Personnel replacement requires at least {replacement[1]} {replacement[2]} of notice. '
                              'Rejlers will plan the handover so that the change does not interrupt service.')
    if re.fullmatch(r'shall provide qualified candidates who meet (?:the )?(?:attached |specified )?'
                    r'job descriptions(?: for designers)?', text):
        return 'eligibility', 'Rejlers will check each proposed candidate against the qualifications in the relevant job description.'
    if re.fullmatch(r'shall shortlist and process only (?:those )?candidates who successfully complete '
                    r'(?:the )?required assessments', text):
        return 'shortlist', 'Only candidates who pass the required assessments will advance to the shortlist.'
    if re.fullmatch(r'shall ensure that all personnel meet the initial skill requirements specified in '
                    r'the job descriptions under the contract and shall provide the training necessary '
                    r'for them to perform their roles effectively', text):
        return 'training', ('Rejlers will check starting skills against each job description and provide '
                            'the training needed for the assigned duties.')
    if re.fullmatch(r'each candidate shall undergo a written test, an interview,? and,? if required,? '
                    r'a practical test conducted by (?:the )?client representatives', text):
        return 'assessment', ('Each candidate will attend a written test and an interview. If required, the client’s '
                              'representatives will also conduct a practical test.')
    if re.fullmatch(r'(?:all )?(?:contractor )?personnel shall be proficient in spoken and written english'
                    r'(?: to ensure effective communication with (?:the )?client staff)?', text):
        return 'staff_language', 'Personnel selection will include checks of spoken and written English proficiency.'
    if re.fullmatch(r'shall make formal requests from (?:the )?client engineering offices for issuance of '
                    r'(?:the )?files identified', text):
        return 'file_request', ('Rejlers will identify the source files needed and formally request their release '
                                'from the client’s engineering office.')
    if match := re.fullmatch(r'once (?:the )?(?:contractor|consultant|supplier) considers the work specified in '
                             r'the (cro|work order|release order) complete and compliant with the contract,? '
                             r'it shall promptly notify (?:the )?client and deliver the completed work', text):
        order = 'CRO' if match[1] == 'cro' else match[1]
        return 'order_delivery', (f'Once Rejlers has checked the work against the {order} and contract, '
                                  'Rejlers will promptly notify the client and deliver the completed work.')
    if match := re.fullmatch(r'(?:all )?site red[- ]line mark[- ]?ups shall be prepared before (?:the )?'
                             r'drawings are issued at rev(?:ision)? ([a-z]|\d+)', text):
        return 'markup_issue', f'Rejlers will complete the site red-line markups before issuing revision {match[1].upper()}.'
    if re.fullmatch(r'drawings submitted for (?:the )?client review and comments shall be issued in logical '
                    r'batches with all applicable cross-referenced and continuation drawings, relevant project '
                    r'drawings, verified site red[- ]line markups,? and consolidated supporting data', text):
        return 'review_batch', ('Rejlers will group related drawings for client review. Each batch will include applicable '
                                'cross-references and continuation sheets, related project drawings, verified site '
                                'red-line markups and the consolidated supporting data.')
    if re.fullmatch(r'shall complete (?:the )?services on or before (?:the )?scheduled completion date '
                    r'approved by (?:the )?client', text):
        return 'completion', 'Rejlers will finish the services no later than the completion date approved by the client.'
    if re.fullmatch(r'(?:the )?services shall be considered complete upon successful completion and handover '
                    r'of all final deliverables incorporating all (?:the )?client comments in accordance with '
                    r'(?:the )?contract', text):
        return 'handover', ('Rejlers will close the services only after incorporating all client comments and '
                            'handing over the complete set of final deliverables under the contract.')
    if match := re.fullmatch(r'if schedule (?:slippage|delay) occurs,? (weekly|daily|monthly) reports shall '
                             r'(?:also )?be submitted until the project returns to schedule or a revised '
                             r'schedule is agreed', text):
        return 'recovery', (f'If the programme slips, Rejlers will submit {match[1]} recovery reports until work '
                            'is back on schedule or a revised programme is agreed.')
    if re.fullmatch(r'records of (?:the )?discussions shall be (?:maintained|kept)', text):
        return 'minutes', 'Rejlers will keep a written record of the discussions.'
    if match := re.fullmatch(r'documents and drawings issued at rev(?:ision)? ([a-z]|\d+) for final '
                             r'(?:the )?client approval shall be submitted to (?:the )?client for review and approval', text):
        return 'issue_review', (f'Rejlers will submit revision {match[1].upper()} documents and drawings '
                                'to the client for review and final approval.')
    if re.fullmatch(r'complete quality records, review checklists, revision history,? and verification reports '
                    r'shall be maintained and made available for (?:the )?client review (?:upon|on) request', text):
        return 'qa_access', ('Rejlers will retain the complete quality records, review checklists, revision history '
                             'and verification reports and make them available to the client on request.')
    if match := re.fullmatch(r'selected (?:personnel|staff|candidates) shall report for duty within '
                             r'([\w-]+)(?: \((\d+)\))? ((?:(?:working|calendar) )?(?:days?|weeks?|months?)) '
                             r'after (?:their )?interview results are confirmed', text):
        value = match[1] if match[1].isdigit() else NUMBER_WORDS.get(match[1])
        if value and (not match[2] or str(value) == match[2]):
            return 'start', (f'Selected personnel will report for duty within {value} {match[3]} '
                             'of confirmation of their interview results.')
    if re.fullmatch(r'shall fill (?:any|each) personnel vacancy arising from failure to meet (?:the )?required '
                    r'standards or from a personnel departure with prior notice', text):
        return 'replacement', ('Rejlers will replace personnel who fail to meet the required standards and fill '
                               'vacancies when personnel give notice of departure.')
    if re.fullmatch(r'shall (?:arrange|provide) transport(?:ation)? for (?:the )?'
                    r'mobili[sz]ation and demobili[sz]ation of (?:its )?personnel', text):
        return 'transport', 'Rejlers will arrange transport for personnel both on mobilisation and on demobilisation.'
    if re.fullmatch(r'personnel shall be available for shift work during (?:any )?shutdowns? or '
                    r'unplanned activit(?:y|ies)(?: arising within the contract period)?', text):
        return 'shifts', 'Rejlers will provide shift coverage for shutdowns and unplanned work within the contract period.'
    if re.fullmatch(r'during updates,? the revision indicator in the existing (?:client )?as[- ]built '
                    r'title block shall remain unchanged', text):
        return 'title_block', 'Rejlers will preserve the existing as-built title block revision indicator during updates.'
    if re.fullmatch(r'upon (?:client )?approval,? the (?:client )?title block shall be updated to the next revision', text):
        return 'title_issue', 'Rejlers will advance the title block to the next revision only after approval.'
    if re.fullmatch(r'upon approval,? (?:the )?electronic approvers[’\']? initials shall be entered in '
                    r'(?:the )?revision box', text):
        return 'initials', 'After approval, Rejlers will enter the electronic approvers’ initials in the revision box.'
    if re.fullmatch(r'shall (?:add|use) a separate revision block (?:to|on) (?:the )?drawing '
                    r'(?:for use )?through (?:the )?approval stage', text):
        return 'revision_block', 'During review and through approval, Rejlers will track drawing changes in a separate revision block.'
    if re.fullmatch(r'(?:a )?separate transmittal shall be prepared for each discipline,? listing '
                    r'(?:every|each) (?:submitted )?document and drawing number and title', text):
        return 'transmittal', ('Rejlers will issue a separate transmittal for each discipline and list the number '
                               'and title of every drawing and document in that issue.')
    if re.fullmatch(r'changes (?:made )?to drawings (?:under this contract )?shall be identified with '
                    r'revision clouds against the previous revision', text):
        return 'clouds', 'Rejlers will compare each drawing with its previous revision and mark changes with revision clouds.'
    if re.fullmatch(r'shall be responsible for (?:the )?accuracy of all as[- ]built deliverables', text):
        return 'accuracy', 'Rejlers takes responsibility for the accuracy of each as-built deliverable.'
    if re.fullmatch(r'drawing scales and sizes shall (?:comply with|follow|meet) (?:the )?client standards', text):
        return 'scales', 'Rejlers will verify drawing scale and sheet size against the client standards before issue.'
    if re.fullmatch(r'shall be responsible for quality, completeness,? and timely completion of all tasks'
                    r'(?: to be performed)?', text):
        return 'task_quality', 'Rejlers will check the quality, completeness and on-time delivery of every task.'
    if re.fullmatch(r'as[- ]built documentation shall be verified against approved red[- ]line markups, '
                    r'site conditions,? and modification records', text):
        return 'verification', ('Before issue, Rejlers will check the as-built documents against site conditions, '
                                'approved red-line markups and modification records.')
    if re.fullmatch(r'shall (?:fully )?support (?:such |quality |qa/qc )?audits and promptly address any '
                    r'findings or corrective actions(?: identified by (?:the )?client)?', text):
        return 'audit', 'Rejlers will support audits and promptly address findings and corrective actions.'
    if re.fullmatch(r'shall (?:establish and )?implement (?:a )?(?:quality assurance and quality control|qa/qc) '
                    r'system covering all design, drafting,? and as[- ]built documentation activities', text):
        return 'qa_system', ('Rejlers will apply a QA/QC system from design through drafting and preparation '
                             'of the as-built documents.')
    if re.fullmatch(r'qualified senior discipline designers or engineers shall check each deliverable,? and '
                    r'senior discipline engineers shall approve it before submission to (?:the )?client', text):
        return 'approval', ('A qualified senior discipline designer or engineer will check each deliverable. '
                            'A senior discipline engineer will approve it before submission to the client.')
    if match := re.fullmatch(r'shall (?:provide|submit|deliver): (.+)', text):
        items = match[1].split('; ')
        if all(re.fullmatch(r'(?:project )?(?:quality plan(?: / qa[-/]qc procedure)?|qa[-/]qc procedure|'
                            r'document review checklists?|document register|inspection and test plan)', item)
               for item in items):
            return 'quality_records', 'Rejlers will submit the following quality records: ' + '; '.join(
                re.sub('qa[-/]qc', 'QA/QC', item) for item in items) + '.'
    if re.fullmatch(r'(?:all )?documentation shall be (?:prepared|written) in english', text):
        return 'language', 'Rejlers will prepare all project documentation in English.'
    if match := re.fullmatch(r'drawings issued to (?:the )?client at rev(?:ision)? ([a-z]|\d+) shall include '
                             r'hard[- ]copy prints, native files,? and (?:corresponding )?pdf files', text):
        return 'issue_formats', (f'For revision {match[1].upper()}, Rejlers will submit a hard-copy print, '
                                 'the native file and a matching PDF for each drawing.')
    if re.fullmatch(r'shall submit all as[- ]built deliverables by wbs and plant', text):
        return 'grouping', 'Rejlers will group as-built deliverables by work breakdown structure (WBS) and plant.'
    if re.fullmatch(r'shall submit all final as[- ]built drawings to (?:the )?client,? organi[sz]ed by wbs '
                    r'and discipline,? for final approval', text):
        return 'final_grouping', ('For final approval, Rejlers will submit the as-built drawings to the client '
                                  'by WBS and discipline.')
    if re.fullmatch(r'(?:all )?final as[- ]built drawings shall be (?:provided|submitted) as native '
                    r'(?:soft )?copies in cad and pdf formats', text):
        return 'native', 'Rejlers will hand over each final as-built drawing in native CAD format with its corresponding PDF.'
    if re.fullmatch(r'folder name of submitted documents shall be as per transmittal number (?:&|and) '
                    r'file name of documents shall be as per document number revision number', text):
        return 'naming', ('Rejlers will name each submission folder with its transmittal number and each file '
                          'with its document number followed by its revision number.')
    if re.fullmatch(r'after final drawing approval,? (?:the )?document and drawing files shall be transferred '
                    r'to (?:the )?client using (?:the )?approved media specified by (?:the )?client', text):
        return 'transfer', ('After final drawing approval, Rejlers will transfer the drawings and document files '
                            'to the client on the approved media specified by the client.')
    if match := re.fullmatch(r'(?:the )?final documentation package shall (?:also )?include (?:the )?'
                             r'(?:corresponding )?editable native files in the following preferred formats: (.+)', text):
        items = source.rstrip('.').split(': ', 1)[1].split('; ')
        if all(re.fullmatch(r'[\w+-]+(?: (?:[\w+-]+|or)){0,4} formats? for (?:general documentation|'
                            r'drawings|lists and databases|reports|schedules)', item, re.I) for item in items):
            return 'formats', ('Rejlers will include editable native files in the final package. '
                               'The preferred formats are ' + '; '.join(items) + '.')
    if re.fullmatch(r'all reports shall cover activities completed during the current period, activities '
                    r'planned for the next period,? and any areas of concern', text):
        return 'report_content', ('Each report will identify work completed in the reporting period, work planned '
                                  'for the next period and any concerns requiring attention.')
    if match := re.fullmatch(r'cad files (?:shall|must) be saved in a licensed version of ([a-z][\w-]* \d{4}) or later\.?',
                             source, re.I):
        return 'cad_version', f'Rejlers will save CAD files using a licensed version of {match[1]} or later.'
    return None


def _scope_responses(requirements, client=''):
    """Draft only explicit scope duties; a related amendment requires a separate review."""
    responses = {}
    previous = None
    for row in requirements:
        prior, previous = previous, None
        if (row.get('source_role') != 'scope' or row.get('candidate_outcome') != 'validated'
                or row.get('applicability') not in ('mandatory', 'conditional', 'advisory') or row.get('client_responsibility')
                or row.get('amended_by_authority') or row.get('clarification_review') or row.get('conditional_context')
                or row.get('superseded_by') or row.get('amended_by')):
            continue
        source = ' '.join(row['requirement_text'].split())
        text = source.lower()
        duty = _technical_duty(source, client)
        presentation = re.fullmatch(r'in this meeting,? (?:the )?(?:contractor|consultant|supplier) (?:shall|will) conduct '
                                    r'a brief presentation to introduce (?:their|its) team and project plan\.?', text)
        if row['applicability'] == 'advisory' and not presentation:
            continue
        if row['applicability'] == 'conditional' and (not duty or duty[0] not in ('assessment', 'recovery', 'qa_access')):
            continue
        previous = row
        if presentation or re.fullmatch(
                r'all schedules and indexes shall then be updated to record completion of this milestone\.?', text):
            if not prior or not all(row.get(k) and row[k] == prior.get(k)
                                    for k in ('source_id', 'page', 'clause_location')):
                continue
            context = ' '.join(prior['requirement_text'].split())
            if presentation:
                if not re.search(r'\bmeeting\b.*\bofficially start\b', context, re.I):
                    continue
                verb = 'proposes to' if row['applicability'] == 'advisory' else 'will'
                duty = 'presentation', f'Rejlers {verb} present the team and project plan briefly at kick-off.'
            elif (prior_duty := _technical_duty(context, client)) and prior_duty[0] == 'transfer':
                duty = 'transfer_record', 'After file transfer, Rejlers will update all schedules and indexes to record the handover.'
            else:
                continue
        if not duty and re.search(r'\b(?:not|never|unless|optional|except|excluded|if|may instead|only when|on request)\b', text):
            continue
        reporting = re.match(r'(daily|weekly|monthly|quarterly) (?:progress )?reports (?:shall|must)\b', text)
        if duty:
            topic, response = duty
        elif (re.match(r'(?:the )?(?:contractor|bidder|consultant|supplier) (?:shall|must) confirm\b', text)
                and 'availability' in text and re.search(r'\bshortlisted (?:candidates|personnel|staff)\b', text)
                and re.search(r'(?:submit|provide) (?:a |the )?(?:schedule|timetable)\b', text)
                and 'written tests' in text and 'interviews' in text):
            topic = 'personnel'
            response = ('Rejlers will confirm the availability of shortlisted candidates and submit the written '
                        'test and interview schedule for the selection process.')
        elif (re.match(r'revision clouds (?:shall|must) (?:remain|be retained)\b', text)
              and 'review' in text and re.search(r'removed (?:from|before|at) (?:the )?final issue', text)):
            topic = 'revision'
            response = ('Revision clouds will remain visible through drawing updates and review. '
                        'The final issue check will verify that all revision clouds have been removed.')
        elif reporting and 'progress' in text and 'performance' in text and 'monitoring' in text:
            topic = 'reporting'
            response = f'{reporting[1].capitalize()} reports will document progress and performance monitoring.'
            if option := re.search(r'(daily|weekly|monthly|quarterly) reports may use a simplified format', text):
                response += f' Where {option[1]} reports are required, a simplified format may be used.'
        else:
            continue
        responses.setdefault(topic, {}).setdefault(response, []).append(row['id'])
    return {topic: _answering(_p(text), ids) for topic, variants in responses.items()
            if len(variants) == 1 for text, ids in variants.items()}


def _duties(v, *topics):
    responses = v.get('scope_responses', {})
    return [responses[topic] for topic in topics if topic in responses]


def review_blocks(method, v):
    if not method.get('review_process'):
        return []
    blocks = [_h('Engineering review and approval'), _bullets('', _list(method, 'review_process', v))]
    return blocks + _duties(v, 'markup_issue', 'review_batch', 'issue_review', 'title_block', 'revision_block', 'clouds',
                            'revision', 'initials', 'title_issue', 'qa_access')


def document_control_blocks(method, v):
    if not method.get('document_control'):
        return []
    return [_h('Document control'), _bullets('', _list(method, 'document_control', v)),
            *_duties(v, 'file_request', 'grouping', 'transmittal', 'issue_formats', 'language', 'naming', 'final_grouping',
                     'native', 'cad_version', 'formats', 'transfer', 'transfer_record', 'order_delivery', 'handover')]


def communication_blocks(method, v):
    if not method.get('communication'):
        return []
    rows = _rows(method['communication'], v)
    reporting = v.get('scope_responses', {}).get('reporting')
    if reporting:
        for row in rows:
            if row[0].casefold() == 'progress report':
                row[1] = reporting['text'].split()[0]
    blocks = [_h(f"Communication and coordination with {v['client']}"),
              _table(['Meeting or report', 'Frequency', 'Purpose'], rows)]
    if reporting:
        blocks.append(reporting)
    return blocks + _duties(v, 'presentation', 'minutes', 'report_content', 'recovery')


def risk_blocks(method, v):
    return [_h('Project risks and mitigation'), _table(['Risk', 'Mitigation'], _rows(method['risks'], v))]


def quantity_blocks(method, v):
    """The tender's estimated quantities by format, and the total; not read: an [Insert ...] field."""
    if not v.get('quantity_rows'):   # work measured in quantities only (drafting), not studies or FEED
        return [_p(f"Estimated quantities: {v['quantities']}.")] if method.get('quantity_unit') else []
    unit = method.get('quantity_unit') or 'items'
    return [_h('Estimated quantities'),
            _p(f"The tender estimates the following {unit}; Rejlers plans resources for them and confirms each "
               f"work order's quantities at kick-off."),
            _table(['Format', 'Quantity'], [*v['quantity_rows'], ['Total', v['quantity_total']]])]


def schedule_blocks(method, v):
    """The contract duration from the tender; step durations are planning estimates, labelled as such."""
    durations = method.get('durations') or []

    def period(index):
        if index >= len(durations):
            return '[Insert duration]'
        return 'Throughout the contract' if not durations[index] else f'{durations[index]} working days'

    rows = []
    for index, (step, _, output) in enumerate(method['steps']):
        trigger = ('Agreed work-order start and available inputs' if not index
                   else 'Previous stage output: ' + _fill(method['steps'][index - 1][2], v))
        rows.append([step, period(index), trigger, _fill(output, v)])
    packages = [p for p in v.get('packages') or [] if p.get('duration')]
    blocks = [_h('Schedule and proposed durations'),
              _p(f"The overall duration of the contract is {v['duration']}. Rejlers plans each work order separately, "
                 f"from the work order date to the final issue.")]
    if packages:
        blocks.append(_table(['Scope', 'Duration stated in the tender'],
                             [[_package_name(p), p['duration']] for p in packages]))
    # The step durations are proposed durations: the review screen marks them for approval (§14);
    # the client reads them as the proposed plan, without internal labels (§8).
    return blocks + [
        *_duties(v, 'completion'),
        _p(f"Each issue for review allows {v['review_period']} for {v['client']} review; this review time is not "
           f"included in the durations below."),
        _p('The durations below are for one work order of average size and complexity. They are confirmed for each '
           'work order at kick-off, once its scope and quantities are known; steps can overlap where the work allows.'),
        {**_table(['Activity (per work order)', 'Proposed duration', 'Predecessor / start trigger',
                   'Milestone / output'], rows), 'proposed_durations': True},
        *([_p(f"Quantities: {v['quantities']}.")] if method.get('quantity_unit') else [])]


def quality_blocks(method, v):
    blocks = [_h('Quality assurance and quality control')]
    if method.get('qa'):
        blocks.append(_bullets('Quality assurance for the contract:', _list(method, 'qa', v)))
    blocks.append(_bullets(f"Quality control: every deliverable passes the following checks before it is issued to {v['client']}:",
                           _list(method, 'checks', v)))
    drafting = [name for name in v['client_standards'] if not re.search(r'safety|hse', name, re.I)]
    if drafting:
        blocks.append(_bullets(f"The checks apply the {v['client']} documents enclosed in the tender:", drafting))
    rows, answers = deliverable_check_rows(v)
    if rows:
        blocks.append(_answering(_table(['Tender deliverable', 'Project-specific check', 'Review evidence'], rows),
                                 answers))
    blocks += _duties(v, 'qa_system', 'task_quality', 'accuracy', 'scales', 'verification', 'approval',
                      'quality_records', 'audit')
    return blocks + review_blocks(method, v)


def hse_blocks(method, v):
    hse = [name for name in v['client_standards'] if re.search(r'safety|hse', name, re.I)]
    blocks = [_h('HSE management'),
              _p(f"Site work under this contract follows the {v['client']} HSE requirements"
                 + (' set out in:' if hse else '.'))]
    if hse:
        blocks.append(_bullets('', hse))
    rows = method.get('hse') or []
    blocks.append(_table(['HSE element', 'Rejlers arrangement'], _rows(rows, v)))
    return blocks + _duties(v, 'advance_access')


DELIVERABLE_FORMAT = re.compile(
    r'\b(?:native|editable|PDF|DWG|AutoCAD|Excel|Word|Access|TIFF|hard[- ]copy|printed|model|BOM)\b',
    re.I,
)
DELIVERABLE_TIMING = re.compile(
    r'\b(?:daily|weekly|monthly|quarterly|annually|within\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)'
    r'\s+(?:working|calendar)?\s*(?:days?|weeks?|months?)|before\s+[^,.;]+|after\s+[^,.;]+|'
    r'at\s+Rev(?:ision)?\.?\s*[A-Z0-9]+|at\s+(?:kick[- ]off|close[- ]out))\b',
    re.I,
)


def deliverable_remarks(text, name):
    """Keep tender timing, formats and issue conditions beside the deliverable name."""
    pieces = []
    formats = list(dict.fromkeys(value.upper() if value.casefold() in {'pdf', 'dwg', 'bom'} else value
                                 for value in DELIVERABLE_FORMAT.findall(text)))
    timing = list(dict.fromkeys(' '.join(match.group(0).split()) for match in DELIVERABLE_TIMING.finditer(text)))
    if formats:
        pieces.append('Format: ' + ', '.join(formats))
    if timing:
        pieces.append('Timing / issue: ' + '; '.join(timing))
    # Only the words after the deliverable's name; a clause the name was rewritten from is not printed.
    found = str(text).casefold().find(str(name).casefold())
    remainder = str(text)[found + len(name):] if found >= 0 and name else ''
    if not formats and not timing and re.search(r'\b(?:as built|for approval|for review|with all|including)\b',
                                                remainder, re.I):
        pieces.append(' '.join(remainder.split())[:180])
    return '; '.join(pieces) or 'As required by the tender'


def deliverable_rows(v):
    rows, answers = [], []
    for package in v.get('packages') or []:
        for item in (package.get('scope') or {}).get('deliverables') or []:
            from proposal_engine.scope_reader import deliverable_name

            name = re.sub(r'\b(?:COMPANY|OWNER|EMPLOYER)\b', v['client'], deliverable_name(item['text']))
            if name and not any(row[1].casefold() == name.casefold() for row in rows):
                rows.append([str(len(rows) + 1) + '.', name, deliverable_remarks(item['text'], name)])
            answers.extend(item.get('answers') or [])
    return rows, list(dict.fromkeys(answers))


def _deliverable_check(name):
    text = name.casefold()
    if re.search(r'\b(?:drawings?|models?|isometrics?|p&id|layouts?|diagrams?)\b', text):
        return ('Check the tender basis, current mark-up, cross-references, revision and applicable client standard; '
                'compare native and issued formats.'), 'Check print, source/mark-up reference and issue record'
    if re.search(r'\b(?:calculations?|simulations?|analys[ei]s|stud(?:y|ies)|assessments?)\b', text):
        return ('Verify inputs, units, assumptions and results; record an independent technical check against the '
                'acceptance basis.'), 'Calculation/study check sheet and independent review'
    if re.search(r'\b(?:schedules?|registers?|index(?:es)?|lists?|logs?)\b', text):
        return ('Reconcile identifiers, status, dates, dependencies, revisions and outstanding actions with the source '
                'records.'), 'Controlled register and reconciliation review'
    if re.search(r'\b(?:reports?|plans?|procedures?|specifications?|data\s*sheets?)\b', text):
        return ('Trace every applicable requirement, stated source, conclusion and action into the final document; '
                'complete editorial and technical review.'), 'Requirement trace, document review and approved issue'
    return ('Check completeness, format, source basis and current revision against the tender requirement.',
            'Controlled checklist and issue record')


def deliverable_check_rows(v):
    rows, answers = deliverable_rows(v)
    return [[name, *_deliverable_check(name)] for _, name, _ in rows], answers


def package_deliverables(package, method, v):
    """(rows, answers, from_scope) of one package: the deliverables its own scope document lists;
    none listed there: the method library's deliverables for the work type, marked for approval."""
    from proposal_engine.scope_reader import deliverable_name

    names, answers, remarks = [], [], {}
    for item in (package.get('scope') or {}).get('deliverables') or []:
        name = re.sub(r'\b(?:COMPANY|OWNER|EMPLOYER)\b', v['client'], deliverable_name(item['text']))
        if name and name.casefold() not in {n.casefold() for n in names}:
            names.append(name)
            remarks[name.casefold()] = deliverable_remarks(item['text'], name)
        if name:
            answers += item.get('answers') or []
    if 'monthly progress report' in {n.casefold() for n in names}:
        names = [n for n in names if n.casefold() != 'monthly reports']
    if names:
        return [[f'{n}.', name, remarks.get(name.casefold(), 'As required by the tender')]
                for n, name in enumerate(names, 1)], list(dict.fromkeys(answers)), True
    return [[f'{n}.', _fill(item, v), ''] for n, item in enumerate(method['deliverables'], 1)], [], False


def deliverables_blocks(method, v):
    if v.get('packages'):   # each tender package: the deliverables its own scope document lists
        packages = v['packages']
        blocks = [_h('List of deliverables')]
        for package in packages:
            rows, answers, from_scope = package_deliverables(package, method, v)
            # Every table under its package heading ("Scope n: …"): the deliverables register reads that shape.
            blocks.append(_package_heading(package, v))
            blocks.append({**_answering(_table(['Sr. No', 'Deliverable', 'Remarks'], rows), answers),
                           **({} if from_scope else {'method_deliverables': True})})
        return blocks
    # A package heading and a table: the shape the Appendix II deliverables register reads.
    return [{'type': 'heading', 'level': 2, 'text': 'Package 1 – Deliverables for each work order'},
            _table(['Sr. No', 'Deliverable', 'Remarks'],
                   [[f'{n}.', _fill(item, v), ''] for n, item in enumerate(method['deliverables'], 1)]),
            _p(f"Software: {v['software']}."), *review_blocks(method, v)]


def resources_blocks(method, v):
    blocks = [_h('Project organisation and responsibilities'),
              _table(['Role', 'Responsibility', 'Name'], [[role, _fill(duty, v), '[Insert name]'] for role, duty in method['roles']])]
    return blocks + _duties(v, 'eligibility', 'staff_language', 'personnel', 'assessment', 'shortlist', 'training',
                            'start', 'transport', 'shifts', 'replacement', 'continuity')


def mobilization_blocks(method, v):
    rows = []
    for row in method.get('mobilization') or []:
        step, activity = row[0], _fill(row[1], v)
        rows.append([step, activity, f'{row[2]} days' if len(row) > 2 else '[Insert days]'])
    return [_h('Mobilisation plan'),
            _p("Proposed planning estimates, subject to agreement. Days are counted from the letter of award."),
            {**_table(['Step', 'Activity', 'Days after award'], rows), 'proposed_durations': True}]


def software_blocks(method, v):
    names = [name.strip() for name in v['software'].split(',') if name.strip() and not name.startswith('[')]
    rows = [[name, '[Insert applicable use or alternative]', '[Insert number of licences available to Rejlers]']
            for name in names]
    rows += [['[Insert other drafting and document software]', '', ''],
             ['[Insert large-format printers and plotters]', 'Printing and plotting', '[Insert number]']]
    return [_h('Software and tools'),
            _p('Software referenced in the tender and proposed tools for the work:'),
            _table(['Software / tool', 'Basis', 'Licences / quantity'], rows)]


def capacity_blocks(method, v):
    return [_p('Team for the contract: [Insert the number of designers and engineers available for this contract].'),
            *resources_blocks(method, v)]


def assumption_blocks(method, v):
    blocks = [_h('Assumptions, exclusions and clarifications'),
              _bullets('This proposal is based on the following assumptions:', _list(method, 'assumptions', v))]
    if method.get('exclusions'):
        blocks.append(_bullets('Exclusions:', _list(method, 'exclusions', v)))
    return blocks


def contact_blocks(method, v):
    company = v.get('company') or {}
    office = company.get('office') or {}
    return [_p(f"Official contact details of {company.get('name') or 'Rejlers'} for this tender and for accounting purposes:"),
            _table(['Item', 'Details'], [
                ['Company', company.get('name') or '[Insert company name]'],
                ['Office address', office.get('address') or '[Insert office address]'],
                ['Telephone', office.get('telephone') or company.get('telephone') or '[Insert telephone]'],
                ['Fax', office.get('fax') or company.get('fax') or '[Insert fax]'],
                ['Official e-mail', office.get('email') or company.get('contact_email') or '[Insert e-mail]'],
                ['Accounts contact (name and e-mail)', '[Insert accounts contact name and e-mail]'],
                ['Authorised signatory', company.get('signatory') or '[Insert authorised signatory]']])]


def office_blocks(method, v):
    return [_p(f"Local office for {v['client']}:"),
            _table(['Item', 'Details'], [
                ['Office', '[Insert eligible local office]'],
                ['Address', '[Insert local office address]'],
                ['Telephone', '[Insert local office telephone]'],
                ['E-mail', '[Insert local office e-mail]']])]


def company_blocks(method, v):
    company = v.get('company') or {}
    return [_p(f"{company.get('name') or 'Rejlers'} provides engineering services from its "
               f"{(company.get('office') or {}).get('name') or 'office'} in the region."),
            _table(['Item', 'Details'], [
                ['Year of establishment in the region', '[Insert year]'],
                ['Business lines', '[Insert business lines from the approved company profile]'],
                ['Staff in the region (engineers and designers)', '[Insert number]'],
                [f"Capacity for {v['client']} work", '[Insert the number of designers and engineers available]']])]


def experience_blocks(method, v):
    return [_p('[Insert verified project references for similar work, including client, scope and year].')]


def why_blocks(method, v):
    return [_h('Why Rejlers'),
            _bullets(f"How the Rejlers approach serves {v['client']} on this contract:", _list(method, 'differentiators', v))]


def full_answer_blocks(method, v):
    """A complete method answer (the caller adds the subjects no other item asks for)."""
    execution = execution_blocks(method, v)
    return [*activities_once(understanding_blocks(method, v), execution), *execution]


# Items the tender asks for that the method answers, matched on the item title (first match wins).
ANSWER_WRITERS = ((re.compile(r'contact\s+details|official\s+e-?mail|accounting', re.I), contact_blocks),
                  (re.compile(r'support\s+office|local\s+office|office\s+in\b', re.I), office_blocks),
                  (re.compile(r'operation\s+history|business\s+line|company\s+history|qualification\s+statement|'
                              r'company\s+(?:profile|qualifications?)', re.I), company_blocks),
                  (re.compile(r'similar\s+experience|list\s+of\s+experience', re.I), experience_blocks),
                  (re.compile(r'mobili[sz]', re.I), mobilization_blocks),
                  (re.compile(r'key\s+personnel|\bpersonnel', re.I), resources_blocks),
                  (re.compile(r'existing\s+capacity|\bresources\b|organi[sz]ation|manpower|team\b', re.I), capacity_blocks),
                  (re.compile(r'software|tools?\b', re.I), software_blocks),
                  (re.compile(r'assumption|exclusion|clarification|deviation', re.I), assumption_blocks),
                  (re.compile(r'quality', re.I), quality_blocks),
                  (re.compile(r'\bHSE\b|safety|health', re.I), hse_blocks),
                  (re.compile(r'schedule|programme|time\s+schedule', re.I), schedule_blocks),
                  (re.compile(r'deliverable', re.I), deliverables_blocks),
                  (re.compile(r'document\s+control', re.I), document_control_blocks),
                  (re.compile(r'communication|coordination', re.I), communication_blocks),
                  (re.compile(r'\brisk', re.I), risk_blocks),
                  (re.compile(r'why|added\s+value|differentiat|capabilit', re.I), why_blocks),
                  (re.compile(r'understanding|scope\s+of\s+(?:work|services)', re.I), understanding_blocks),
                  (re.compile(r'methodolog|approach|execution|project\s+management|work\s+plan', re.I), full_answer_blocks))

# A compliance confirmation is answered with how Rejlers meets the subject, then the reviewer's confirmation.
CONFIRMATION_WRITERS = ((re.compile(r'\bHSE\b|safety', re.I), hse_blocks),
                        (re.compile(r'quality', re.I), quality_blocks),
                        (re.compile(r'scope|specification', re.I), understanding_blocks),
                        (re.compile(r'terms|conditions|contract', re.I), assumption_blocks))


def _part_kind(section, part):
    key = part['key']
    if key == 'quality' or key.endswith('-quality'):
        return 'quality'
    if 'hse' in key:
        return 'hse'
    if key == 'deliverables' or key.endswith('-deliverables'):
        return 'deliverables'
    if section.get('handler') == 'schedule':
        return 'schedule'
    return {'execution': 'execution', 'confirmation': 'confirmation', 'office_visit': 'office_visit',
            'resources': 'resources'}.get(section.get('handler'), 'answer')


REFERENCE_LIST = 'Company Reference List'   # default; the company configuration names its own (company.reference_list)
REFERENCE_ITEM = re.compile(r'list\s+of\s+experience|reference\s+list|experience\s+list|project\s+references', re.I)


def _document_key(name):
    """One key for a document the tender asks for in different words ("Submission of X" = "X")."""
    name = re.sub(r'^(?:submission\s+of|copy\s+of|to\s+provide|provide)\s+', '', name.strip(), flags=re.I)
    name = re.sub(r'\((?:completed|signed)[^)]*\)', '', name, flags=re.I)
    return re.sub(r'\W+', '', name).casefold()


def new_state():
    return {'uploads': {}, 'reference_list': False, 'enclosed': {}, 'refer': {}}


DOC_STOP = {'rejlers', 'procedure', 'list', 'and', 'the', 'of', 'company', 'document', 'for', 'pdf', 'copy', 'with',
            'to', 'in', 'a', 'an', 'valid', 'provide', 'submit', 'submission', 'bidder', 'contractor', 'along',
            'management', 'system', 'rad', 'prc', 'im', 'enterprise', 'folder', 'item'}


def _stems(text):
    return {re.sub(r'(?:ations?|ing|ions?|ed|es|s)$', '', word)
            for word in re.findall(r'[a-z]{3,}', str(text).casefold()) if word not in DOC_STOP}


def section_requests(section):
    """The documents an item asks for: its evidence list, or its title."""
    return [item_name(re.sub(r'^[A-Z]\.\s+', '', item)) for item in section.get('evidence') or [section['title']]]


def required_documents(section):
    """An authored section's optional supporting material is not a mandatory checklist."""
    if section.get('checklist'):
        return section['checklist']
    if section['kind'] == 'evidence' or (section.get('blocking') and section.get('evidence')):
        return section_requests(section)
    return []


STANDARD_ID = re.compile(r'\b(ISO|OHSAS)[\s/-]*(\d{4,5})\b', re.I)


def match_document(request, library, categories, issues=None, section=None):
    """Only a unique, eligible match can satisfy a request."""
    candidates = {}
    standards = set(STANDARD_ID.findall(request.upper()))
    if re.search(r'\b(?:project[- ]specific|for this (?:bid|project)|signed|notari[sz]ed)\b', request, re.I):
        return None
    requested = _stems(request)
    for upload, entry, state in library:
        if state not in ('valid', 'expiring'):
            continue
        info = entry['library']
        if standards and not standards <= set(STANDARD_ID.findall(info['title'].upper())):
            continue
        category = categories.get(info.get('category')) or {}
        exact = _document_key(info['title']) == _document_key(request)
        matched = any(re.search(pattern, request, re.I) for pattern in category.get('matches') or [])
        title = _stems(info['title'])
        if not (exact or matched or (len(title) >= 2 and title <= requested)):
            continue
        if info['category'] == 'organization_chart' and re.search(r'\bproject\b', request, re.I):
            continue
        if info['category'] == 'company_licence' and not exact:
            if not any(re.search(pattern, request, re.I) and re.search(pattern, info['title'], re.I)
                       for pattern in category.get('matches') or []):
                continue
        score = (exact, len(title & requested), matched)
        candidates[upload.sha256] = (score, upload, entry)
    if not candidates:
        return None
    best = max(row[0] for row in candidates.values())
    matches = [row for row in candidates.values() if row[0] == best]
    if len(matches) == 1:
        return matches[0]
    if issues is not None:
        issues.append({'severity': 'WARN', 'code': 'STATIC_ASSET_AMBIGUOUS', 'section': section,
                       'message': f'{request}: several approved documents match. Review the selection for this bid.'})
    return None


def place_company_documents(cfg, library, state, issues=None):
    """{section key: [uploads]}: each approved company document enclosed at the first tender item that
    asks for it (printed complete and unchanged); a later item asking for it again refers to that item."""
    from .company_evidence import categories

    catalogue = categories()
    placed, owners = {}, {}
    for section in cfg['sections']:
        if (section['kind'] not in ('evidence', 'authored') or section.get('shared_from')
                or section.get('evidence_mode') == 'replace' or section.get('handler') == 'tender_forms'):
            continue
        number = section.get('number') or section['title']
        requests = section_requests(section)
        if section['kind'] == 'evidence' and REFERENCE_ITEM.search(' '.join([section['title'], *requests])):
            requests.append(REFERENCE_LIST)
        for request in requests:
            found = match_document(request, library, catalogue, issues, section['key'])
            if not found:
                continue
            _, upload, entry = found
            title = entry['library']['title']
            if entry['library'].get('category') == 'reference_list':
                state['reference_list'] = True
            owner = owners.setdefault(upload.sha256, number)
            if owner == number:
                if upload not in placed.setdefault(section['key'], []):
                    placed[section['key']].append(upload)
                state['enclosed'].setdefault(section['key'], {})[_document_key(request)] = title
            else:
                state['refer'].setdefault(section['key'], {})[_document_key(request)] = (owner, title)
    return placed


def document_requests(section, items, state):
    """A missing request is owned once; a later item points to its enclosure or open request."""
    number = section.get('number') or section['title']
    enclosed = state.get('enclosed', {}).get(section['key'], {})
    refer = state.get('refer', {}).get(section['key'], {})
    for item in items:
        key = _document_key(item)
        if key in enclosed:
            continue
        if key in refer:
            yield _p(f'See item {refer[key][0]} ({refer[key][1]}).')
            continue
        owner = state['uploads'].setdefault(key, number)
        yield _p(f'Upload the {item}' if owner == number else f'See item {owner} ({item}).')


def upload_pages(section, blocks, state=None, facts=None):
    """A missing company document prints as an instruction page: "Upload the {Item Name}". A document
    the tender asks for again under a later item is requested once: the later item points to the first.
    A company document found in the library is enclosed instead (no upload line)."""
    state = state if state is not None else new_state()
    items = section_requests(section)
    out = []
    for block in blocks:
        if block.get('type') == 'placeholder' and str(block.get('text') or '').startswith('[Company evidence'):
            # A paragraph, not a placeholder block: the renderer prints no text for placeholders.
            out.extend(document_requests(section, items, state))
        else:
            out.append(block)
    if not state['reference_list'] and REFERENCE_ITEM.search(' '.join([section['title'], *items])):
        state['reference_list'] = True
        # Its own page: a page break ("\f"), then the heading and the upload line.
        name = (facts or {}).get('_reference_list') or REFERENCE_LIST
        out += [{'type': 'paragraph', 'text': '\f'}, {'type': 'part', 'text': name}, _p(f'Upload the {name}')]
    return _tidy_parts(out, section, (facts or {}).get('client') or '')


FIELD = re.compile(r'\{\{field:([^}]*)\}\}')
PARTY = re.compile(r'\bfor\s+(?:and\s+)?(?:on\s+)?(?:behalf\s+of\s+)?(?:the\s+)?([A-Za-z][\w.&() -]{1,60})', re.I)
BIDDER = re.compile(r'\b(?:contractor|tenderer|bidder|processor|supplier|vendor|consultant|service\s+provider|company\s+name)\b', re.I)


def form_values(facts, cfg, analysis):
    """Verified values a client form may ask for: the company (configuration), the tender (analysis)
    and the authorised signatory configured for the company. Signature: the stored-signature field."""
    company = cfg.get('company') or {}
    office = company.get('office') or {}
    titles = list(company.get('signatory_title') or [])
    signature = (cfg.get('submission_fields') or {}).get('signature') or '[Insert authorised signatory signature]'
    return [
        (re.compile(r'^(?:signature|signed(?:\s+by)?)$', re.I), signature),
        (re.compile(r'witness|\b(?:person|manager|representative)\s+of\b', re.I), None),
        (re.compile(r'\b(?:job\s+)?title$|position|designation|capacity', re.I), ', '.join(titles[:2]) or None),
        (re.compile(r'^(?!.*acknowledg).*(?:on\s+behalf|company|tenderer|bidder|contractor|firm)', re.I), company.get('name')),
        (re.compile(r'^name$|full\s+name|name\s+of\s+(?:the\s+)?(?:authori[sz]ed|signatory)', re.I),
         company.get('signatory')),
        (re.compile(r'address|registered\s+office', re.I), office.get('address')),
        (re.compile(r'tel|phone', re.I), office.get('telephone') or company.get('telephone')),
        (re.compile(r'fax', re.I), office.get('fax') or company.get('fax')),
        (re.compile(r'e-?mail', re.I), office.get('email') or company.get('contact_email')),
        (re.compile(r'tender\s+(?:no|number|ref)|rfq|rft', re.I), facts.get('tender_reference') or facts.get('rft_number')),
        (re.compile(r'^date$', re.I), (cfg.get('submission_fields') or {}).get('issue_date') or '[Insert date]'),
    ]


def _client_party(text, client, legal):
    names = [name for name in (client, legal, 'company', 'employer', 'owner', 'purchaser') if name]
    return any(re.search(rf'\b{re.escape(name)}\b', text, re.I) for name in names) and not BIDDER.search(text)


def fill_form(blocks, facts, cfg, analysis):
    """A client form's field markers filled with verified values; a client's own line stays blank and
    any other unknown answer is an "[Insert …]" field. Returns (blocks, open field count)."""
    rules = form_values(facts, cfg, analysis)
    client = facts.get('client') or ''
    legal = (analysis.get('client_contact') or {}).get('legal_name') or ''
    state = {'client_party': False, 'open': 0}

    def value(label):
        if state['client_party']:
            return '____________________'
        for pattern, found in rules:
            if pattern.search(label.strip()):
                if found:
                    return found
                break
        state['open'] += 1
        words = label.strip()
        return f'[Insert {words.lower()}]' if re.fullmatch(r'[A-Za-z][A-Za-z /()-]{2,40}', words or '') else '[Insert details]'

    def fill(text, party=True):
        # "RFT Title: [ THE STUDY … ]": a value the client already wrote into its bracketed blank
        text = re.sub(r'(:\s*)\[\s*((?!to be\b|insert\b|option\b)[^\[\]{}]*?\w[^\[\]{}]*?)\s*\]', r'\1\2',
                      str(text or ''), flags=re.I)
        match = PARTY.search(text) if party else None
        if match and len(text) < 160:
            state['client_party'] = _client_party(match.group(0), client, legal)
        return FIELD.sub(lambda m: value(m.group(1)), text)

    out = []
    for index, block in enumerate(blocks):
        if re.match(r'\s*(?:signed|signature)\b', str(block.get('text') or ''), re.I) or block.get('signing'):
            # "Signed by …" stands above "for and on behalf of <party>": the party below decides it.
            for later in blocks[index + 1:index + 3]:
                match = PARTY.search(str(later.get('text') or ''))
                if match and len(str(later.get('text'))) < 160:
                    state['client_party'] = _client_party(match.group(0), client, legal)
                    break
        if block.get('type') == 'figure':   # the client's own page, printed as issued
            out.append(dict(block))
            continue
        if block.get('type') == 'table' and block.get('cell_layout') and not block.get('signing'):
            table, opened = _filled_cells(block, rules)
            state['open'] += opened
            out.append({**table, 'rows': [[fill(c, False) for c in row] for row in table['rows']], 'citations': [],
                        'source': 'client_form'})
            continue
        if block.get('type') == 'table':
            # the form's own TO / TENDER NO. / TITLE lines name the tender, not who signs
            party = not block.get('label_value')
            state['open'] += block.get('open_cells', 0)
            out.append({**block, 'columns': [fill(c, party) for c in block['columns']],
                        'rows': [[fill(c, party) for c in row] for row in block['rows']], 'citations': [],
                        'source': 'client_form', 'keep_rows': True})
        elif block.get('type') == 'heading':
            layout = {key: block[key] for key in ('align', 'underline') if block.get(key)}
            out.append({'type': 'heading', 'level': 3, 'text': fill(block['text']), 'keep_case': True, **layout})
        elif block.get('type') == 'bullets':
            out.append({**block, 'items': [fill(item) for item in block.get('items') or []], 'citations': [],
                        'source': 'client_form'})
        else:
            layout = {'indent': block['indent']} if block.get('indent') else {}   # a clause's hanging indent
            out.append({'type': 'paragraph', 'text': fill(block.get('text')), 'citations': [], 'source': 'client_form',
                        **layout})
    # A signing block (Signed by / Name / Title / Date …) is kept on one page.
    for block, following in zip(out, out[1:]):
        if (block['type'] == following['type'] == 'paragraph' and SIGNING_LINE.match(block['text'].strip())
                and SIGNING_LINE.match(following['text'].strip())):
            block['keep_next'] = True
    return out, state['open']


CELL_LABEL = re.compile(r'^(?:(?:name|address) of (?:the )?)?(?:(?:contracting |bidding )?company|bidder|tenderer|contractor|'
                        r'supplier|vendor)(?:[’\x27]?s)?(?: name| address)?$|^(?:address|telephone|phone|tel|fax|e-?mail)'
                        r'(?: (?:no|number|address))?$', re.I)


def _filled_cells(block, rules):
    """A client table with its blank answer cell filled where the label beside it asks for a company
    detail RADAI holds ("Company name", "Address" …). Every other answer stays blank, for the bidder to
    complete. Returns (block, answer cells still blank)."""
    rows, layout, opened = [list(row) for row in block['rows']], block['cell_layout'], 0
    for row, cells in zip(rows, layout):
        for column, cell in enumerate(cells):
            if not cell or not cell.get('open') or str(row[column]).strip():
                continue
            left = next((c for c in range(column - 1, -1, -1) if cells[c] is not None), None)
            label = re.sub(r'\s+', ' ', str(row[left])).strip(' :.#') if left is not None else ''
            found = next((value for pattern, value in rules if pattern.search(label)), None) if CELL_LABEL.match(label) else None
            if found and '[Insert' not in found:
                row[column] = found
            else:
                opened += 1
    return {**block, 'rows': rows, **({'open_cells': opened} if opened else {})}, opened


SIGNING_LINE = re.compile(r'^(?:signed|signature|for and on behalf|on behalf|name|job title|title|designation|'
                          r'position|date|witness|company|address|e-?mail|telephone|fax)\b', re.I)


def form_section(section, analysis, facts, cfg):
    """{'blocks', 'findings'} for an item answered by the client's form(s) read from the tender, or None."""
    forms = (analysis.get('client_forms') or {}).get(str(section.get('number') or ''))
    if not forms:
        return None
    blocks, open_fields = [], 0
    for index, form in enumerate(forms):
        filled, count = fill_form(form['blocks'], facts, cfg, analysis)
        if index:
            blocks.append({'type': 'paragraph', 'text': '\f'})
        blocks += filled
        open_fields += count
    findings = [finding('WARN', 'CLIENT_FORM_OPEN_FIELDS',
                        f"{section['title']}: the client's form is populated only where data is known; "
                        f"{open_fields} answer(s) remain open.")] if open_fields else []
    spans = ', '.join('{}-{}'.format(*form['pages']) for form in forms)
    if originals := [form for form in forms if form.get('original')]:
        findings.append(finding('WARN', 'CLIENT_FORM_ORIGINAL_PAGES',
                                f"{section['title']}: {len(originals)} client form(s) print as the client's own pages "
                                f"({'; '.join(sorted({form.get('original_reason') or 'layout not reliable' for form in originals}))}); "
                                f"complete and sign them on the page."))
    findings.append(finding('INFO', 'CLIENT_FORM_REBUILT',
                            f"{section['title']}: rebuilt from {forms[0]['source']} pages {spans}."))
    return {'blocks': blocks, 'findings': findings}



DRAFT_MARK = 'Draft: Engineer Approval Required'   # earlier versions printed it; never printed now (§8)


def _within_tender_scope(blocks, tender_text):
    """Method lines naming a work type the tender never mentions (HAZOP in a drafting tender,
    as-built work in a study) are left out (RADAI_PROPOSAL_RULES §7, §14); a heading left with
    nothing under it goes too. Returns (blocks, number of lines left out)."""
    from proposal_engine.rules_check import out_of_scope

    if not tender_text:
        return blocks, 0
    out, dropped = [], 0
    for block in blocks:
        kind = block.get('type')
        if kind == 'bullets':
            items = [item for item in block.get('items') or [] if not out_of_scope(item, tender_text)]
            dropped += len(block.get('items') or []) - len(items)
            if not items:
                continue
            block = {**block, 'items': items}
        elif kind == 'table':
            rows = [row for row in block.get('rows') or [] if not out_of_scope(' '.join(map(str, row)), tender_text)]
            dropped += len(block.get('rows') or []) - len(rows)
            if not rows:
                continue
            block = {**block, 'rows': rows}
        elif kind == 'paragraph' and block.get('source') == 'generated' and out_of_scope(block.get('text'), tender_text):
            dropped += 1
            continue
        out.append(block)
    def has_body(index):
        level = out[index].get('level', 2)
        for later in out[index + 1:]:
            if later.get('type') == 'part' or (later.get('type') == 'heading' and later.get('level', 2) <= level):
                return False
            if later.get('type') != 'heading':
                return True
        return False

    return [block for index, block in enumerate(out) if block.get('type') != 'heading' or has_body(index)], dropped


def _point_to_earlier(blocks, state, number):
    """A paragraph, list or table already printed under an earlier item is not repeated (§14): it
    becomes a pointer to that item, with the heading over it."""
    if state is None:
        return blocks
    printed = state.setdefault('printed', {})
    out = []
    for block in blocks:
        words = re.findall(r'[a-z0-9]+', ' '.join(_block_strings([block])).casefold())
        key = ' '.join(words) if block.get('type') in ('paragraph', 'bullets', 'table') and len(words) >= 12 else ''
        owner = printed.get(key) if key else None
        if owner is None or owner == number:
            if key:
                printed.setdefault(key, number)
            out.append(block)
            continue
        if out and out[-1].get('pointer') == owner:
            continue
        heading = out.pop() if out and out[-1].get('type') == 'heading' else None
        if out and out[-1].get('pointer') == owner:
            # several repeated packages in a row: one pointer to the item that holds them all
            out[-1] = {**_p(f"See {_item_ref(owner, state.get('titles'))}."), 'pointer': owner}
            continue
        subject = (heading or {}).get('text') or ''
        if subject[1:2].islower():
            subject = subject[:1].lower() + subject[1:]
        where = _item_ref(owner, state.get('titles'))
        lead = 'For' if re.match(r'(?:how|what|why|who|when|where)\b', subject) else 'For the'
        out.append({**_p(f"{lead} {subject}, see {where}." if subject else f"See {where}."),
                    'pointer': owner})
    return out


# Writers that answer the part once per package of the tender ("Scope 1: …", "Scope 2: …").
SCOPE_WRITERS = frozenset({'intro_blocks', 'objective_blocks', 'services_blocks'})


def _under_part(written):
    """Sub-headings that open a part sit directly under it: the headings before the part's first
    level-2 heading are numbered 4.1, 4.2, not 4.0.1 (package headings, then "How Rejlers delivers")."""
    out, lifted = [], True
    for block in written:
        if block.get('type') == 'heading':
            if block.get('level', 2) <= 2:
                lifted = False
            elif lifted:
                block = {**block, 'level': block['level'] - 1}
        out.append(block)
    return out


def _scopes_missing(blocks, parts, packages):
    """[(part heading, ['Scope 1', …])] for each part written scope by scope that does not name every
    package of the tender, as a heading or a pointer to where it is answered (§14: nothing is left
    out silently). A part answered once for the whole tender (no scope named) is complete."""
    if len(packages) < 2 or not parts:
        return []
    texts, current = {}, None
    for block in blocks:
        if block.get('type') == 'part':
            current = block.get('text')
        elif current in parts and block.get('type') in ('heading', 'paragraph'):
            texts.setdefault(current, []).append(str(block.get('text') or '').casefold())
    out = []
    for heading in dict.fromkeys(parts):
        joined = ' '.join(texts.get(heading) or [])
        missing = [f"Scope {p['number']}" for p in packages if f"scope {str(p['number']).casefold()}:" not in joined]
        if missing and len(missing) < len(packages):
            out.append((heading, missing))
    return out


def _same_words(one, other):
    """Two headings that say the same thing in another order ("Understanding of the objectives and
    scope" under "Understanding of the Scope and Objectives")."""
    def words(text):
        return {word[:6] for word in re.findall(r'[a-z]+', str(text or '').casefold())
                if word not in {'of', 'the', 'and', 'to', 'for', 'in', 'a', 'an', 'rejlers'}}
    a, b = words(one), words(other)
    return bool(a and b) and len(a & b) / len(a | b) >= 0.6


def _item_ref(owner, titles):
    """'item 1 (Understanding of the Scope and Objectives)': the reader sees what is referred to."""
    title = (titles or {}).get(owner) or ''
    return f'item {owner} ({title})' if title and title != str(owner) else f'item {owner}'


# Subjects every proposal covers; one not asked for as its own item is written with the execution plan.
SUBJECTS = (('organisation', r'organi[sz]ation|resources|manpower|personnel|\bteam\b|capacity', 'resources_blocks'),
            ('mobilisation', r'mobili[sz]', 'mobilization_blocks'),
            ('schedule', r'schedule|programme|histogram', 'schedule_blocks'),
            ('quality', r'quality', 'quality_blocks'),
            ('hse', r'\bHSE\b|safety', 'hse_blocks'),
            ('document_control', r'document\s+control', 'document_control_blocks'),
            ('communication', r'communication|coordination|reporting', 'communication_blocks'),
            ('risks', r'\brisks?\b', 'risk_blocks'),
            ('assumptions', r'assumption|exclusion|clarification|deviation', 'assumption_blocks'),
            ('why', r'\bwhy\b|added\s+value|differentiat', 'why_blocks'))


def covered_subjects(cfg, section):
    """Subjects another item of the tender's structure asks for (written there, not here)."""
    texts = [' '.join([row['title'], *[part.get('heading') or '' for part in row.get('parts') or []]])
             for row in cfg.get('sections') or [] if row['key'] != section['key']
             and row['kind'] in ('authored', 'evidence')]
    return {key for key, pattern, _ in SUBJECTS if any(re.search(pattern, text, re.I) for text in texts)}


def plan_blocks(method, v, covered):
    """Understanding, execution and every subject the tender does not ask for elsewhere."""
    execution = execution_blocks(method, v)
    blocks = [*activities_once(understanding_blocks(method, v), execution), *execution]
    for key, _, writer in SUBJECTS:
        if key not in covered:
            blocks += globals()[writer](method, v)
    return blocks


def _has_field(blocks):
    return any('[Insert' in (block.get('text') or '') or any('[Insert' in str(cell) for row in block.get('rows') or []
                                                              for cell in row) for block in blocks)


SUBJECT_NAMES = {'understanding_blocks': 'understanding of the scope', 'execution_blocks': 'execution methodology',
                 'resources_blocks': 'project organisation', 'capacity_blocks': 'team and capacity',
                 'mobilization_blocks': 'mobilisation plan', 'schedule_blocks': 'schedule',
                 'quality_blocks': 'quality assurance and quality control', 'hse_blocks': 'HSE management',
                 'document_control_blocks': 'document control', 'communication_blocks': 'communication',
                 'risk_blocks': 'risks and mitigation', 'assumption_blocks': 'assumptions and exclusions',
                 'why_blocks': 'why Rejlers', 'software_blocks': 'software and tools',
                 'deliverables_blocks': 'deliverables', 'contact_blocks': 'contact details',
                 'office_blocks': 'office details', 'company_blocks': 'company information',
                 'experience_blocks': 'experience'}
PLAN = 'plan'


def _writer_for(section, part):
    """(part kind, writer function, PLAN or None) for one part of an authored item."""
    kind = _part_kind(section, part)
    heading = part.get('heading') or section['title']
    if len(section.get('parts') or []) > 2 and kind in ('execution', 'answer'):
        name = next((name for pattern, name in PART_WRITERS if re.search(pattern, heading, re.I)), None)
        if name:
            return 'part', globals()[name]
    if kind == 'confirmation':
        return kind, next((write for pattern, write in CONFIRMATION_WRITERS if pattern.search(heading)), None)
    if kind == 'answer':
        writer = next((write for pattern, write in ANSWER_WRITERS if pattern.search(heading)), None)
        return kind, PLAN if writer is full_answer_blocks else writer
    if kind == 'execution':
        return kind, PLAN
    return kind, {'schedule': schedule_blocks, 'quality': quality_blocks, 'hse': hse_blocks,
                  'deliverables': deliverables_blocks, 'resources': resources_blocks}.get(kind)


def subject_owners(cfg):
    """{writer name: item number}: each subject is written once, at the first item that asks for it
    directly (a compliance confirmation only when no other item asks for the subject)."""
    owners = {}
    # The tender's own item for a subject first, then a part of a multi-part plan, then a confirmation.
    for rank in (0, 1, 2):
        for section in cfg.get('sections') or []:
            if section['kind'] != 'authored' or section.get('shared_from'):
                continue
            for part in section.get('parts') or []:
                kind, writer = _writer_for(section, part)
                own = 2 if kind == 'confirmation' else 1 if kind == 'part' or len(section.get('parts') or []) > 2 else 0
                if writer is None or own != rank:
                    continue
                names = ['understanding_blocks', 'execution_blocks'] if writer == PLAN else [writer.__name__]
                for name in names:
                    owners.setdefault(name, section.get('number') or section['title'])
    return owners


def tailored_section(section, analysis, facts, cfg, state=None):
    """{'blocks', 'cited', 'findings'} for one authored section, written without AI. A subject written
    at another item is referred to, not repeated."""
    method, values = method_for(analysis), tender_values(analysis, facts)
    values['company'] = cfg.get('company') or {}
    values['clarifications'] = clarification_controls(facts.get('_requirements') or [])
    label = section['title']
    number = section.get('number') or label
    covered = covered_subjects(cfg, section)
    owners = (state if state is not None else {}).setdefault('owners', None) or subject_owners(cfg)
    titles = {s.get('number') or s['title']: s['title'] for s in cfg.get('sections') or [] if s.get('title')}
    if state is not None:
        state['owners'] = owners
        state['titles'] = titles
    blocks, findings, generated = [], [], False
    scope_parts = []   # parts written scope by scope: each must name every package

    def write(writer):
        name = writer.__name__
        owner = owners.get(name, number)
        if owner != number:
            return [_p(f"For Rejlers' {SUBJECT_NAMES.get(name, 'answer')}, see {_item_ref(owner, titles)}.")]
        return writer(method, values)

    if method and method.get('unconfirmed') and section.get('parts'):
        work = (analysis.get('classification') or {}).get('work_type') or {}
        findings.append(finding('ERROR', 'WORK_TYPE_UNCONFIRMED',
                                f"{label}: the type of work is uncertain (read as {work.get('label') or 'not found'}); "
                                f"confirm it, then generate again. Until then this section uses only the general method."))
    if method and method.get('status') != 'approved':
        drafts = [c['title'] for c in method.get('components') or [] if c.get('status') != 'approved'] or [method['title']]
        findings.append(finding('ERROR', 'METHOD_NOT_APPROVED',
                                f"{label}: uses the draft method{'s' if len(drafts) > 1 else ''} "
                                f"{', '.join(chr(34) + d + chr(34) for d in drafts)}; a named Rejlers engineer must "
                                f"approve {'them' if len(drafts) > 1 else 'it'} before the final version."))
    for part in section.get('parts') or []:
        style = part.get('heading_style') or {}
        blocks.append({'type': 'part', 'text': part['heading'], **({'align': style['align']} if style.get('align') else {})})
        kind, writer = _writer_for(section, part)
        if kind == 'confirmation':
            # How Rejlers meets the subject, then the confirmation, stated only once a person has confirmed it.
            if method is not None and writer is not None:
                blocks += write(writer)
                generated = True
            blocks.append(_p('Confirmation: [Insert the confirmation of compliance].'))
            findings.append(finding('WARN', 'COMPLIANCE_TO_CONFIRM',
                                    f'{label}: a Rejlers reviewer must confirm compliance before it is stated.'))
            continue
        if kind == 'office_visit':
            blocks.append(_p(f"Verification visit by {values['client']}: [Insert agreed visit arrangements]."))
            blocks.append(_table(['Item', 'Details'], [
                ['Office', '[Insert eligible office address for verification]'],
                ['Contact for the visit', '[Insert name and telephone]'],
                ['What can be verified', 'Office facilities, workstations, software licences, plotters and printers, '
                                         'staff records and the quality and HSE records']]))
            continue
        if method is None:
            if kind == 'answer':
                blocks.append(_p(f"[Insert Rejlers' response to item {section.get('number') or ''}: {label}]"))
                findings.append(finding('WARN', 'BID_INPUT_REQUIRED', f'{label}: write the response to this tender item.'))
            else:
                extra, missing = _no_method(label)
                blocks += extra
                findings += missing
            continue
        if writer is None:
            blocks.append(_p(f"[Insert Rejlers' response to item {section.get('number') or ''}: {label}]"))
            findings.append(finding('WARN', 'BID_INPUT_REQUIRED', f'{label}: write the response to this tender item.'))
            continue
        generated = True
        if writer == PLAN:
            if owners.get('execution_blocks', number) != number:
                blocks += write(execution_blocks)
                continue
            blocks += plan_blocks(method, values, covered)
            continue
        written = write(writer)
        if writer.__name__ in SCOPE_WRITERS and owners.get(writer.__name__, number) == number:
            scope_parts.append(part['heading'])
        # The part's own heading names the subject: the writer's title under it goes. A package
        # heading ("Scope 1: …", level 3) is content, never the title (Scope 1 under Objective).
        if written and written[0].get('type') == 'heading' and written[0].get('level', 2) <= 2 and (
                kind == 'part' or len(section.get('parts') or []) > 2
                or _same_words(written[0]['text'], part.get('heading') or label)):
            written = written[1:]
        if kind == 'part' or len(section.get('parts') or []) > 2:
            written = _under_part(written)
        blocks += written
    blocks, dropped = _within_tender_scope(blocks, facts.get('_tender_text'))
    if dropped:
        findings.append(finding('INFO', 'METHOD_LINES_OUT_OF_SCOPE',
                                f"{label}: {dropped} method line(s) name work this tender does not ask for and are "
                                f"left out; add any that apply."))
    blocks = _point_to_earlier(blocks, state, number)
    for heading, missing in _scopes_missing(blocks, scope_parts, values.get('packages') or []):
        findings.append(finding('ERROR', 'SCOPE_SECTION_MISSING',
                                f"{label} – {heading}: no section for {', '.join(missing)}; every scope of the "
                                f"tender must be answered here."))
    if generated and blocks:
        # Generated technical narrative needs engineer approval: recorded on the block and listed on
        # the review screen (METHOD_NOT_APPROVED), never printed (RADAI_PROPOSAL_RULES §8).
        blocks[0] = {**blocks[0], 'draft_mark': True}
    if _has_field(blocks):
        findings.append(finding('WARN', 'BID_INPUT_REQUIRED', f'{label}: complete the [Insert ...] fields.'))
    if values.get('quantity_unverified'):
        findings.append(finding('WARN', 'QUANTITY_ROWS_UNVERIFIED',
                                f"{label}: {values['quantity_unverified']} row(s) of the tender's quantity table did not "
                                f"add up after OCR; check the quantities against the tender."))
    return {'blocks': _tidy_parts(blocks, section, values['client']), 'cited': set(), 'findings': findings,
            'ai_parts': 0, 'ai_failed': 0}


# --- internal requirement traceability (never printed) ----------------------------------------

INSERT = re.compile(r'\[Insert[^\]]*\]|\{\{field:[^}]+\}\}')
UPLOAD_LINE = re.compile(r'^Upload the (.+)$')


def _block_strings(blocks):
    for block in blocks or []:
        if block.get('text'):
            yield str(block['text'])
        for item in block.get('items') or []:
            yield str(item)
        for row in block.get('rows') or []:
            yield from (str(cell) for cell in row)
        yield from (str(cell) for cell in block.get('header') or [])


def requirement_trace(cfg, drafted, evidence_manifest, missing=None):
    """One record per tender item, in the tender's order: what answers it, with what evidence, and
    what is still open. Internal to the build record; the client proposal never prints it."""
    rows = []
    for order, section in enumerate(cfg['sections'], 1):
        if section['kind'] in ('cover', 'toc', 'divider') or not (section.get('number') or section.get('rft')):
            continue
        blocks = (drafted.get(section['key']) or {}).get('blocks') or []
        texts = list(_block_strings(blocks))
        uploads = ([item['title'] for item in missing if item['key'] == section['key']] if missing is not None
                   else [m[1] for t in texts for m in [UPLOAD_LINE.match(t.strip())] if m])
        fields = list(dict.fromkeys(INSERT.findall(' '.join(texts))))
        evidence = [item.get('name') or '' for item in evidence_manifest.get(section['key']) or []]
        if section['kind'] == 'letter':
            kind = 'cover_letter'
        elif any(b.get('source') == 'client_form' for b in blocks):
            kind = 'client_form'
        elif section.get('shared_from') and not blocks:
            kind = 'cross_reference'
        elif evidence and not any(b.get('type') in ('heading', 'part', 'table') and b.get('source') != 'client_form'
                                  for b in blocks if not str(b.get('text') or '').startswith(('See item', 'Upload the'))):
            kind = 'company_document'
        elif uploads:
            kind = 'upload_page'
        elif any(str(t).startswith('Confirmation:') for t in texts):
            kind = 'confirmation'
        else:
            kind = 'tailored_content'
        approvals = []
        if any(b.get('draft_mark') for b in blocks):
            approvals.append('Engineer approval of the generated narrative')
        if any(str(t).startswith('Confirmation:') for t in texts):
            approvals.append('Reviewer confirmation of compliance')
        if fields:
            status = 'open_fields'
        elif uploads:
            status = 'missing_document'
        elif approvals:
            status = 'approval_required'
        elif not blocks and not evidence and kind != 'cross_reference':
            status = 'not_answered'
        else:
            status = 'complete'
        rows.append({'requirement_id': section.get('rft', {}).get('id') or section['key'],
                     'section_key': section['key'], 'item': section.get('number') or '', 'order': order,
                     'description': section['title'], 'response_type': kind, 'evidence': evidence,
                     'generated': section['key'] if blocks or evidence else (section.get('shared_from') or [''])[0],
                     'shared_from': section.get('shared_from') or [], 'status': status,
                     'missing_documents': uploads, 'open_fields': fields, 'approvals': approvals})
    return rows


def response_units(drafted, evidence_manifest=None, kinds=None):
    """{section key: [response unit]}: what each written section says (sentences, bullets with their
    lead, table rows) plus the names of the documents it encloses. Cover, contents and dividers say
    nothing in response to a requirement."""
    from proposal_engine.response_check import block_units

    out = {}
    for key, value in drafted.items():
        if kinds and kinds.get(key) in ('cover', 'toc', 'divider', 'letter'):
            continue
        units = block_units(value.get('blocks') or [])
        units += [f"Enclosed: {item.get('name') or ''}" for item in (evidence_manifest or {}).get(key) or []
                  if item.get('name') and item.get('reuse_status') != 'pending_approval']
        if units:
            out[key] = units
    return out


def check_responses(requirements, drafted, cfg, evidence_manifest=None, client=''):
    """{requirement id: {'status': 'answered'|'needs_checking', 'sections', 'response', 'terms'}}.
    Answered only where a section's text takes up the requirement's own subject (§14)."""
    from proposal_engine.response_check import check_responses as check, compatible_constraints

    kinds = {section['key']: section['kind'] for section in cfg.get('sections') or []}
    party = re.findall(r'[A-Za-z]+', str(client or ''))
    units = response_units(drafted, evidence_manifest, kinds)
    responses = check(requirements, units, extra_stop=party)
    for row in requirements:
        if row.get('candidate_outcome') == 'incomplete_fragment':
            responses[row['id']].update(status='needs_checking', sections=[], response='')
    # A paraphrased client decision can have little word overlap. Recheck every derived
    # sentence against the current draft, not the stored block IDs left by a previous edit.
    decisions = {}
    for control in clarification_controls(requirements).values():
        for rid in control['answers']:
            decisions.setdefault(rid, []).append(control['text'])
    sources = {row['id']: row['requirement_text'] for row in requirements}
    for block in _scope_responses(requirements, client).values():
        for rid in block['answers']:
            decisions[rid] = [block['text']] if compatible_constraints(sources[rid], block['text']) else []
    paragraphs = {key: {b.get('text') for b in drafted[key].get('blocks') or []
                        if b.get('type') == 'paragraph' and b.get('source') != 'client_form' and not b.get('internal_only')}
                  for key in units}
    for rid, texts in decisions.items():
        keys = [key for key, lines in paragraphs.items() if texts and all(texts) and lines.issuperset(texts)]
        responses[rid].update(status='answered' if keys else 'needs_checking', sections=keys,
                              response=' '.join(texts)[:300] if keys else '', constraint_review=not keys)
    # A single paragraph can answer a duty across sentences. Offer it for inspection only:
    # neither shared terms nor stored answer IDs establish compliance.
    from proposal_engine.response_check import is_response, sentences, unit_stems

    passages = []
    for key, section in drafted.items():
        if kinds.get(key) in ('cover', 'toc', 'divider', 'letter', 'form'):
            continue
        for block in section.get('blocks') or []:
            if block.get('type') != 'paragraph' or block.get('internal_only') or block.get('source') == 'client_form':
                continue
            text = block.get('text') or ''
            if is_response(text) and len(sentences(text)) > 1:
                passages.append((key, text, unit_stems(text)))
    for row in requirements:
        match = responses[row['id']]
        if (match['sections'] or match['constraint_review'] or row.get('source_role') != 'scope'
                or row.get('candidate_outcome') != 'validated' or len(match['terms']) < 3):
            continue
        wanted = set(match['terms'])
        for key, text, words in passages:
            if wanted <= words and compatible_constraints(row['requirement_text'], text):
                match['possible_coverage'] = {'section': key, 'excerpt': text[:300]}
                break
    return responses
