"""Kick-off meeting agenda built from the tender analyses RADAI already holds (no AI).

Sources: the opportunity analysis (tender evaluation), the proposal's own tender analysis and the
proposal's tender scope, when they exist. Every agenda fact keeps the file and page it came from.
An item with no facts says so instead of guessing (RADAI_PROPOSAL_RULES §3). Optional items are
included only when the tender has facts for them, so each tender gets its own set of sections; the
bid team may include or leave out an optional item. Item keys are stable, so notes, the team's
include choice and decisions survive an agenda refresh.
"""
from __future__ import annotations

import re

from proposal_engine.tender_analysis import RISKS

from . import kom_outline, kom_quantities

_RISK_SIGNALS = {label: re.compile(pattern, re.I) for label, pattern in RISKS}

MAX_FACTS = 10
ITEM_LIMITS = {'scope': 20, 'facilities': 14, 'disciplines': 12, 'schedule': 12}
MAX_TEXT = 500         # one long tender sentence and its label (kom_outline.SENTENCE_ROOM)
MAX_NARRATIVE = 700
CUT_CLAUSE = 200       # a risk detail longer than this with no closing mark was cut by the reader
SHORT_VALUE = 60      # a labelled value ('Contract duration: 36 months'), not a sentence
DOCUMENT_WITHIN = 6    # words from the start of a deliverable title where it names the document
LOCATION_WORDS = 12    # a location longer than this is a sentence, not a place
MIN_LISTED = 5       # deliverables register entries that make the analysis's deliverable sentences redundant
NOT_FOUND = 'Not found in the tender analysis: confirm in the meeting.'
STRATEGY_PROMPT = ('Agree the proposal qualifications, scope assumptions, schedule basis and win themes. '
                   'Record each as a decision below.')

# (key, title, kind, optional, prompt). kind 'tender': facts from the tender; 'discussion': the bid team
# decides (facts, when any, are background). The 12 KOM components Sales asked for are always included
# (one without tender facts says so); an optional item (risks) is included only when it has facts.
ITEMS = (
    ('basic_info', 'Basic information', 'tender', False, ''),
    ('introduction', 'Project introduction', 'tender', False, ''),
    ('background', 'Project background', 'tender', False, ''),
    ('objectives', 'Project objectives', 'tender', False, ''),
    ('scope', 'Scope of work', 'tender', False, 'Confirm the work packages and the scope boundaries.'),
    ('approach', 'Technical approach', 'discussion', False,
     'Agree the execution strategy, design options and key technical decisions. Record each as a decision.'),
    ('facilities', 'Facilities', 'tender', False, 'Confirm which facilities are existing, new or modified.'),
    ('disciplines', 'Discipline activities', 'tender', False,
     'Confirm the disciplines and their lead engineers; record each in the action list.'),
    ('requirements', 'Critical technical requirements', 'tender', False,
     'Set the compliance status of each requirement in the compliance summary.'),
    ('deliverables', 'Engineering deliverables', 'tender', False, ''),
    ('inputs', 'Inputs required', 'discussion', False,
     'Agree the man-hours basis, technical inputs, assumptions, exclusions and specialist inputs. '
     'Record owners and dates in the action list.'),
    ('risks', 'Risks and concerns', 'tender', True, ''),
    ('schedule', 'Bid schedule and milestones', 'tender', False,
     'Agree the internal review milestones; record them in the action list.'),
    ('strategy', 'Proposal qualifications and strategy', 'discussion', False, STRATEGY_PROMPT),
)
ITEM_KEYS = tuple(item[0] for item in ITEMS)
# Item keys of earlier agenda versions, for notes and decisions copied into a new revision.
LEGACY_KEYS = {'overview': 'basic_info', 'key_dates': 'schedule', 'submission': 'requirements',
               'qualification': 'requirements', 'clarifications': ''}
GAP_STATUSES = {'capability_gap': 'Capability gap', 'subcontract_needed': 'Subcontracting needed'}

STORED_PREFIX = re.compile(r'^[0-9a-f]{12}_')   # de-duplication prefix of stored analysis file names
OVERVIEW_MAX = 160
SHORT_MAX = 150
_LEADER = re.compile(r'\.{4,}|…{2,}|_{4,}')
_PLACEHOLDER = re.compile(r'\bBOOKMARK NOT DEFINED\b|\[(?:TBA|TBC|TBD)\]', re.I)
# Tender-portal invitation e-mails and definition clauses: extracted text, never a tender fact.
_MESSAGE = re.compile(r'\bsubject\s*:|\bhas invited you\b|\bsourcing site\b|\bmessage id\b|\brealm\s*[:=]'
                      r'|\bevent doc|\bthe term\b.{0,60}\bshall (?:mean|include)\b', re.I)
_LIST_MARKER = re.compile(r'^\(?(?:[a-z]|[ivx]{1,4}|\d{1,2})[.)]\s+', re.I)
_CUT_END = re.compile(r'(?::|\b(?:and|or|of|to|the|a|an|with|for|at|in|on|by|from|as|that|which|shall|will|be)'
                      r'|\(?\b[a-z]\))$', re.I)
_CUT_START = re.compile(r'^(?:but|and|or|so|whereas|which|please|kindly)\b', re.I)   # 'Please …': a question
_MODAL = re.compile(r'\b(?:shall|will|should|must|may)\b', re.I)
_END_MARK = re.compile(r'[.!?;)\]”"\']$')
CLIPPED_WORDS = 12     # a short requirement without an end mark is a clipped table cell
_SHORT_START = re.compile(r'^(?:for|of|to|with|by|from|in|at)\b', re.I)
_SENTENCE = re.compile(r'\b(?:shall|will|we|our|you|your|must)\b|\bin case\b', re.I)
_CHECK = re.compile(r'^(?:verify|ensure|check|confirm)\b', re.I)
FILE_FORMATS = {'pdf', 'dwg', 'dxf', 'tif', 'tiff', 'jpg', 'jpeg', 'png', 'doc', 'docx', 'xls', 'xlsx', 'native',
                'native files', 'hard copy', 'hard copies'}


def current_key(key):
    """The current item key of a key from this or an earlier agenda version ('' when it has none)."""
    return key if key in ITEM_KEYS else LEGACY_KEYS.get(key, '')


def _text(value):
    return ' '.join(str(value or '').split())


def _fact(text, source_file='', source_page='', limit=MAX_TEXT):
    text = _text(text)
    if not text:
        return None
    text = kom_outline._clip(text, limit)   # at its last full sentence when it is long
    page = _text(source_page)
    if page.isdigit():
        page = f'p. {page}'
    return {'text': text, 'source_file': STORED_PREFIX.sub('', _text(source_file))[:200], 'source_page': page[:120]}


def _clean(value):
    """The text without its leading list marker ('b) ', '(ii) ', '3. ')."""
    return _LIST_MARKER.sub('', _text(value).lstrip('•*-– '))


def _noise(text):
    """A cut sentence (ends on ':' or 'and', starts on 'But'), a portal e-mail or a definition clause."""
    return bool(_CUT_END.search(text) or _CUT_START.match(text) or _MESSAGE.search(text)
                or text.count(')') > text.count('('))


def _fragment(value):
    """Extraction pieces that are not a fact on their own: a sentence cut mid-way, a heading, a stub."""
    text = _clean(value)
    clipped = bool(_MODAL.search(text)) and not _END_MARK.search(text) and len(text.split()) <= CLIPPED_WORDS
    return (len(text.split()) < 3 or text[:1].islower() or not any(char.islower() for char in text)
            or bool(_LEADER.search(text)) or bool(_PLACEHOLDER.search(text)) or _noise(text) or clipped)


def _short(value):
    """A short tender value (a standard, a software name, a site): no contents-page leader, not a sentence."""
    text = _clean(value)
    return (bool(text) and len(text) <= SHORT_MAX and not _LEADER.search(text) and not _PLACEHOLDER.search(text)
            and not _noise(text) and not _SHORT_START.match(text) and not _SENTENCE.search(text))


def _location(value):
    """A short site or location name, not a clause ('The CONTRACTOR shall obtain …')."""
    text = _text(value)
    return (_short(text) and len(text.split()) <= LOCATION_WORDS
            and not re.search(r'\b(?:contractor|consultant|shall|must|obtain|located in)\b', text, re.I))


def _standard(value):
    """A standard's name: not a form title in capitals, not a sentence ('… as per the client standards.')."""
    text = _clean(value)
    return (_short(text) and not text.endswith('.')
            and (any(char.islower() for char in text) or len(text.split()) <= 5))


def _software(value):
    """A software name, not a file format."""
    return _short(value) and _clean(value).casefold() not in FILE_FORMATS


# 'The Consultant shall issue ' before the document a statement names.
_STATEMENT_LEAD = re.compile(r'^(?:the\s+)?(?:\w+\s+){1,2}?(?:shall|will|must)\s+(?:be\s+)?(?:\w+\s+)?', re.I)


def deliverable_title(value):
    """A deliverable's title, not a checklist step ('Verify that …') or a lone column heading."""
    text = _clean(value)
    letters = [char for char in text if char.isalpha()]
    # A title mostly in capitals is a heading of the list; a title that names no document near its start
    # is a step or a setting ('Guest Account is disabled', 'Alternate resources … without affecting the
    # schedule'), and 'this package' is no document either.
    body = re.sub(r'\bthis package\b', '', _STATEMENT_LEAD.sub('', text), flags=re.I)
    head = ' '.join(body.split()[:DOCUMENT_WITHIN])
    return (len(text.split()) > 1 and not _CHECK.match(text) and not _LEADER.search(text)
            and not re.search(r'[•▪→]', text)
            and sum(char.isupper() for char in letters) <= 0.6 * len(letters)
            and bool(kom_outline.DOCUMENT_WORDS.search(head)))


def _cited(rows, label='', limit=None, statement=False):
    """Opportunity-analysis facts ({finding|value, source_file, source_page}) as agenda facts.

    `statement`: only sentences that state something; an entry of an abbreviation or reference list
    ('Inherently Safer Design (ISD)') is no scope or risk."""
    facts = []
    for row in rows or []:
        value = _clean(row.get('finding') or row.get('value') or row.get('text'))
        if not value or (not label and _fragment(value)) or (label and (value[:1].islower() or _noise(value))):
            continue
        if value.endswith(',') or (statement and not (kom_outline.STATES.search(value)
                                                      and re.search(r'[.;)]$', value))):
            continue   # a statement is a finished sentence that states something
        if _LEADER.search(value) or (limit and len(value) > limit):
            continue
        fact = _fact(f'{label}: {value}' if label else value, row.get('source_file'), row.get('source_page'))
        if fact:
            facts.append(fact)
    return facts


def _outside(row, pages):
    """True when a field was read outside the scope documents' pages (a submission instruction read as
    scope); a source the scope map does not hold (a bulletin) is kept."""
    ranges = (pages or {}).get(_text(row.get('source')))
    match = re.search(r'\d+', str(row.get('page') or row.get('location') or ''))
    if not ranges or not match:
        return False
    page = int(match.group())
    return not any(first <= page <= last for first, last in ranges)


def _fields(analysis, key, label='', *, short=False, limit=None, pages=None):
    """Proposal tender-analysis fields ({value, source, page}) as agenda facts.

    `short`: False, True (a short value) or a check of its own (`_standard`, `_software`).
    `pages`: kom_outline.scope_pages; fields read outside those pages are left out."""
    check = short if callable(short) else _short
    facts = []
    for row in ((analysis or {}).get('fields') or {}).get(key) or []:
        value = _clean(row.get('value'))
        if not value or (short and not check(value)) or (not short and _fragment(value)) or _outside(row, pages):
            continue
        if limit and len(value) > limit:
            continue
        facts.append(_fact(f'{label}: {value}' if label else value, row.get('source'),
                           row.get('page') or row.get('location')))
    return facts


def _source(rows):
    row = (rows or [{}])[0] if rows else {}
    return (row.get('source') or row.get('source_file') or '', row.get('page') or row.get('source_page')
            or row.get('location') or '')


def _unique(facts, limit=MAX_FACTS):
    seen, result = set(), []
    for fact in facts:
        if not fact:
            continue
        key = fact['text'].casefold()
        if key not in seen:
            seen.add(key)
            result.append(fact)
    return result[:limit]


def _scope_source(scope):
    return f"Proposal tender scope v{scope['version']}" if scope else ''


def _label(classification, key):
    entry = (classification or {}).get(key) or {}
    confirmed = entry.get('confirmed') or {}
    if confirmed.get('labels'):
        return ', '.join(confirmed['labels']) + ' (confirmed)'
    return _text(entry.get('label'))


def _outline(rows):
    """Outline reader output [(text, file, page)] as agenda facts."""
    return [_fact(text, source, page) for text, source, page in rows or []]


def _mentioned(value, text):
    """True when a short tender value (a site name) occurs in the tender's own text."""
    value = _clean(value).casefold()
    return bool(value) and re.search(r'(?<!\w)' + re.escape(value) + r'(?!\w)', text) is not None


def _units_text(outline, topics):
    return ' '.join(unit['text'] for section in outline if set(section['topics']) & topics
                    for unit in section['units']).casefold()


def _facts_by_item(evaluation, scope, record, tender, registers, milestones=()):
    summary = evaluation.get('opportunity_summary') or {}
    project = summary.get('project_facts') or {}
    content = (scope or {}).get('content') or {}
    analysis = (tender or {}).get('analysis') or {}
    outline = (tender or {}).get('outline') or []
    classification = analysis.get('classification') or {}
    scope_source = _scope_source(scope)
    tender_source = 'Proposal tender analysis'
    registers = registers or {}
    items = {key: [] for key in ITEM_KEYS}

    # 1 Basic information
    for label, value in record or ():
        if not _text(value):
            if label == 'Location':   # a missing project location is said, not skipped
                items['basic_info'].append(_fact('Location: Not stated in the opportunity record; confirm in the '
                                                 'meeting', 'Opportunity record'))
            continue
        if label == 'Location' and not _location(value):
            # A sentence typed into the location field is not a location; the team confirms it.
            items['basic_info'].append(_fact('Location: To be confirmed (the opportunity value needs review)',
                                             'Opportunity record'))
            continue
        items['basic_info'].append(_fact(f'{label}: {value}', 'Opportunity record'))
    for key, label in (('work_type', 'Type of work'), ('contract_type', 'Contract type')):
        value = _label(classification, key)
        if value and value.casefold() != 'unknown':
            items['basic_info'].append(_fact(f'{label}: {value}', tender_source))
    items['basic_info'] += _fields(analysis, 'reference', 'Tender reference', short=True)[:1]
    for key, label in (('project_name', 'Project'), ('client', 'Client'), ('contract_type', 'Contract type'),
                       ('commercial_model', 'Commercial model')):
        items['basic_info'] += _cited((project.get(key) or [])[:2], label, OVERVIEW_MAX)

    # 2 Project introduction: what the client is buying, in the scope documents' own words
    items['introduction'] += _fields(analysis, 'title', 'Tender title', short=True)[:1]
    items['introduction'] += _outline(kom_outline.introduction(outline))
    if not outline:
        items['introduction'] += [_fact(f"Scope package {row.get('number') or index}: {_text(row.get('title'))}",
                                        scope_source)
                                  for index, row in enumerate(content.get('scope_packages') or [], 1)
                                  if _text(row.get('title'))]
    items['introduction'] += _cited(project.get('scope'), limit=300, statement=True)[:3]

    # 3–4 Background and objectives: the scope documents' own sections, else their clauses
    items['background'] += _outline(kom_outline.background(outline))
    items['objectives'] += _outline(kom_outline.objectives(outline))
    for narrative in (tender or {}).get('narratives') or []:
        key = 'background' if narrative['heading'] == 'Project background' else 'objectives'
        if items[key]:
            continue
        for block in narrative.get('blocks') or []:
            # Each block is cited where it was read, not at the narrative's first source.
            source = (block.get('sources') or [narrative.get('source') or {}])[0]
            text = block.get('text') or ''
            if block.get('items'):
                text = (text + ' ' if text else '') + '; '.join(block['items'])
            items[key].append(_fact(text, source.get('source_file'), source.get('source_page'), MAX_NARRATIVE))

    # 5 Scope of work: the tender's package quantity sheets (how many were read, or which could not be
    # read reliably) lead, so a long package list never cuts them off; then the work packages; counts last.
    items['scope'] += [_fact(text, source_file, source_page)
                       for text, source_file, source_page in kom_quantities.scope_facts(
                           registers.get('package_quantities'))]
    quantity_facts = len(items['scope'])
    items['scope'] += _outline(kom_outline.packages(outline))
    if len(items['scope']) == quantity_facts:
        items['scope'] += [_fact(f"Work package: {_text(row.get('title'))}", scope_source)
                           for row in content.get('scope_packages') or [] if _text(row.get('title'))]
    for table in analysis.get('quantity_tables') or []:
        if table.get('total') and table.get('rows') and not table.get('unverified'):
            split = '; '.join(f'{name}: {value:,}' for name, value in (table.get('columns') or {}).items()
                              if isinstance(value, (int, float)))
            pages = table.get('pages') or []
            items['scope'].append(_fact(
                f"Estimated quantities in the tender: {table['total']:,} ({table.get('quantity_column') or 'quantity'}, "
                f"{table['rows']} rows)" + (f'; by format: {split}' if split else ''), table.get('source'),
                f"pp. {pages[0]}–{pages[-1]}" if len(pages) > 1 else (pages[0] if pages else '')))
    scope_map = kom_outline.scope_pages(analysis) if outline else None
    # A heading read as scope ('Appendix-A Scope of Work') states nothing.
    items['scope'] += [fact for fact in _fields(analysis, 'scope', limit=300, pages=scope_map)
                       if kom_outline.STATES.search(fact['text'])][:4]
    items['scope'] += _cited(project.get('scope'), limit=300, statement=True)
    counts = (registers.get('requirements') or {}).get('counts') or {}
    if counts.get('scope'):
        items['scope'].append(_fact(f"Scope requirements in the tender: {counts['scope']} "
                                    f"({counts.get('scope_mandatory', 0)} mandatory)", tender_source))

    # 6 Technical approach: the methods, verification and review stages the tender states
    items['approach'] += _outline(kom_outline.approach(outline))
    items['approach'] += _outline(kom_outline.review_stages(outline))
    value = _label(classification, 'work_type')
    if value and value.casefold() != 'unknown':
        items['approach'].append(_fact(f'Type of work identified in the tender: {value}', tender_source))

    # 7 Facilities: the facilities the tender describes; a site name only when the tender text names it
    items['facilities'] += _outline(kom_outline.facilities(outline))
    named = _units_text(outline, {'facilities', 'background', 'introduction', 'scope', 'packages'})
    sites = _fields(analysis, 'sites', 'Site', short=_location) + _cited(project.get('locations'), 'Location',
                                                                          OVERVIEW_MAX)
    items['facilities'] += [fact for fact in sites if _location(fact['text'].partition(': ')[2])
                            and (not outline or _mentioned(fact['text'].partition(': ')[2], named))]

    # 8 Discipline activities: what each discipline (or study package) does, from the register
    for row in registers.get('disciplines') or []:
        activities = '; '.join(_text(activity.get('text')) for activity in (row.get('activities') or [])[:2])
        if not activities:
            parts = [f"{count} {noun}{'' if count == 1 else 's'}"
                     for count, noun in ((row.get('requirements'), 'tender requirement'),
                                         (row.get('deliverables'), 'deliverable')) if count]
            activities = ', '.join(parts) or 'named in the tender scope'
        items['disciplines'].append(_fact(f"{row['name']}: {activities}", row.get('source') or tender_source))

    # 9 Critical technical requirements
    items['requirements'] += _fields(analysis, 'standards', 'Standard', short=_standard)
    software = _outline(kom_outline.software(outline))
    items['requirements'] += software or _fields(analysis, 'software', 'Software', short=_software)
    items['requirements'] += [_fact(f'Software: {_text(name)}', 'Opportunity analysis')
                              for name in (evaluation.get('capability_assessment') or {}).get('required_software') or []
                              if _software(name) and not software]
    if counts.get('mandatory'):
        items['requirements'].insert(0, _fact(
            f"Mandatory requirements: {counts['mandatory']}; evidence required: {counts.get('evidence_required', 0)}; "
            f"compliance to confirm: {counts.get('confirm_compliance', 0)} (see the compliance summary)", tender_source))
    for dimension in (evaluation.get('rejlers_review') or {}).get('dimensions') or []:
        if dimension.get('key') != 'qualification_compliance':
            continue
        for check in dimension.get('items') or []:
            for evidence in (check.get('evidence') or [])[:1]:
                items['requirements'].append(_fact(f"{check.get('label')}: {_text(evidence.get('text'))}",
                                                   evidence.get('source_file'), evidence.get('source_page')))
    special = (evaluation.get('scope_analysis') or {}).get('special_requirements') or []
    items['requirements'] += [_fact(text, 'Opportunity analysis') for text in special if not _fragment(text)]

    # 10 Engineering deliverables
    for package in content.get('deliverables') or []:
        titles = [_clean(item.get('title')) for item in package.get('items') or [] if deliverable_title(item.get('title'))]
        if titles:
            items['deliverables'].append(_fact(f"{_text(package.get('package')) or 'Deliverables'}: "
                                               + '; '.join(titles[:12]), scope_source))
    listed = registers.get('deliverables') or []
    if listed:
        noun = 'entry' if len(listed) == 1 else 'entries'
        items['deliverables'].insert(0, _fact(f'Deliverables register: {len(listed)} {noun} from the tender '
                                              '(see the register)', tender_source))
    items['deliverables'] += _outline(kom_outline.deliverable_notes(outline))
    if len(listed) < MIN_LISTED:
        # The analyses' deliverable sentences only when the register lists few deliverables itself.
        items['deliverables'] += _fields(analysis, 'deliverables', limit=300)[:4]
        items['deliverables'] += _cited(project.get('deliverables'), limit=300)

    # 11 Inputs required: tender facts the estimate and specialist inputs depend on (people and roles)
    items['inputs'] += _outline(kom_outline.manpower(outline))
    items['inputs'] += [fact for fact in _fields(analysis, 'manpower', 'Manpower', limit=300)
                        if kom_outline.ROLE_WORDS.search(fact['text'].partition(': ')[2])][:4]
    items['inputs'] += [_fact(f'Required role: {_text(role)}', 'Opportunity analysis')
                        for role in (evaluation.get('resource_assessment') or {}).get('required_roles') or []
                        if _short(role) and len(_text(role)) <= 60][:4]
    for row in (evaluation.get('capability_evidence') or {}).get('requirements') or []:
        label = GAP_STATUSES.get(row.get('status'))
        if label:
            items['inputs'].append(_fact(f"{label}: {_text(row.get('requirement'))}", row.get('source_file'),
                                         row.get('source_page')))

    # 12 Risks and concerns
    # The tender's own risk signals first, then the opportunity analysis' risk statements.
    for issue in analysis.get('issues') or []:
        if issue.get('kind') in ('risk', 'conflict') and _text(issue.get('title')):
            detail = _clean(issue.get('detail'))
            if detail and (_noise(detail) or _PLACEHOLDER.search(detail) or not any(c.islower() for c in detail)):
                continue   # a cut or placeholder detail: the issue's other entries carry it
            if _misread_risk(issue, detail):
                continue
            text = f"{_text(issue['title'])}: {detail}" if detail else issue['title']
            # A contract clause is often long: room for the whole clause, so it is not cut mid-sentence.
            items['risks'].append(_fact(text, *_source(issue.get('sources')), MAX_NARRATIVE))
    items['risks'] += _cited(project.get('key_risks'), 'Risk', statement=True)

    # 13 Bid schedule and milestones: the opportunity's verified dates first, then the tender's
    items['schedule'] += [_fact(f'{label}: {value}', source) for label, value, source in milestones or ()
                          if _text(value)]
    items['schedule'] += _outline(kom_outline.schedule(outline))
    items['schedule'] += _fields(analysis, 'closing_date', 'Closing date', short=True)[:2]
    items['schedule'] += _cited(project.get('submission_details'), 'Submission')
    items['schedule'] += _cited(project.get('clarification_deadline'), 'Clarification deadline')
    items['schedule'] += _fields(analysis, 'duration', 'Contract duration', short=True)[:2]
    period = content.get('completion_period') or {}
    if period.get('text'):
        items['schedule'].append(_fact(f"Completion period: {period['text']}", period.get('source'),
                                       period.get('location')))
    review = (analysis.get('governing') or {}).get('review_cycle') or {}
    if _short(review.get('value')):
        items['schedule'].append(_fact(f"Client review cycle: {review['value']}", review.get('source'),
                                       review.get('page')))
    items['schedule'] += _cited(project.get('timeline'), 'Timeline')
    items['schedule'] = _distinct_durations(items['schedule'])
    # A sentence the introduction shares with a more specific item (the tender's aim, its facilities)
    # belongs to that item, as long as the introduction keeps one sentence of its own.
    specific = {_key(fact['text']) for key in ('background', 'objectives', 'facilities') for fact in items[key]}
    own = [fact for fact in items['introduction'] if _key(fact['text']) not in specific]
    if len(own) > 1:
        items['introduction'] = own
    # A scope statement belongs to the scope of work, whatever the introduction keeps.
    scope_keys = {_key(fact['text']) for fact in items['scope'] if fact}
    items['introduction'] = [fact for fact in items['introduction'] if fact and _key(fact['text']) not in scope_keys]
    # Each fact once: an item later in the agenda does not repeat a sentence an earlier one shows.
    result, shown = {}, set()
    for key in ITEM_KEYS:
        # The discipline item mirrors the discipline register row by row, so it keeps every row.
        facts, own = [], set()
        for fact in _unique(items[key], 10 ** 6):
            text_key = _key(fact['text'])
            if key != 'disciplines' and (text_key in shown or text_key in own):
                continue
            own.add(text_key)
            facts.append(fact)
        result[key] = facts[:ITEM_LIMITS.get(key, MAX_FACTS)]
        if key != 'basic_info':
            shown.update(_key(fact['text']) for fact in result[key])
    return result


def _key(text):
    """The same sentence however it was cut, punctuated or labelled ('Timeline: …')."""
    text = re.sub(r'^[A-Z][A-Za-z ]{2,24}: (?=[A-Z])', '', text)
    return ' '.join(re.sub(r'[^\w%]+', ' ', text.casefold()).split())[:120]


def _distinct_durations(facts):
    """Schedule facts without a short value that repeats a duration already shown ('Contract duration:
    36 months' after the tender's '… is 36 months.')."""
    kept, durations = [], set()
    for fact in facts:
        found = {' '.join(match.lower().split()) for match in kom_outline.DURATION.findall(fact['text'])}
        if found and found <= durations and len(fact['text']) <= SHORT_VALUE:
            continue
        durations |= found
        kept.append(fact)
    return kept


_CODE_START = re.compile(r'^[A-Z]{2,}[A-Z0-9]*[-/][A-Z0-9][A-Z0-9/-]*\b')   # 'AGPS-SD-HSE-001 …', 'HSE-MS-CP01 …'
_UNIT = re.compile(r'\b(days?|weeks?|months?|years?|hours?|%)', re.I)
_ACCESS_ISSUE = re.compile(r'shutdown|permit|access|site entry', re.I)
# 'Shutdown' is a site constraint for a plant shutdown, not for a control system's shutdown commands.
_ACCESS_WORDS = re.compile(r'\b(?:access|permit|gate|pass(?:es)?|turnaround|entry|escort|induction|working hours|'
                           r'restricted|(?:plant|planned|unplanned|scheduled|during)\s+shutdowns?|'
                           r'shutdowns?\s+(?:window|period|schedule|notice|opportunit))', re.I)
# A definition clause of the contract ('"CONSEQUENTIAL LOSS" has the meaning given …') is no risk.
_DEFINITION = re.compile(r'^\W*[“"\'][^”"\']{2,60}[”"\']\s+(?:means|has the meaning|shall mean)\b|\bhas the meaning\b',
                         re.I)


def _misread_risk(issue, detail):
    """A risk the analysis misread: a standard's code read as a constraint, a definition clause, a
    sentence cut at its start or at its end (a long clause with no closing mark: '… to any person em'),
    a conflict between values in different units ('5 years' against '15 days'), or a site-access risk
    with no access words. A short label ('Copy of Tender Bond') needs no closing mark."""
    if detail and (_CODE_START.match(detail) or _DEFINITION.search(detail) or detail[:1].islower()
                   or re.match(r'\d+\s*\(', detail)
                   or (len(detail) > CUT_CLAUSE and not re.search(r'[.;:)!?"”\'’]\s*$', detail))):
        return True
    title = _text(issue.get('title'))
    if detail and issue.get('kind') == 'risk' and title in _RISK_SIGNALS and not _RISK_SIGNALS[title].search(detail):
        return True   # the detail is not the sentence that raised the risk
    if issue.get('kind') == 'conflict' and detail:
        units = {match.lower().rstrip('s') for match in _UNIT.findall(detail)}
        if len(units) > 1:
            return True
    return bool(_ACCESS_ISSUE.search(title) and detail and not _ACCESS_WORDS.search(detail))


def build_agenda(evaluation, scope=None, previous=None, record=None, tender=None, registers=None, milestones=None):
    """Agenda items in the fixed order.

    `scope`: {'version', 'content'} of the proposal's tender scope. `tender`: the proposal's tender
    analysis (kom_sources.proposal_tender). `registers`: kom_registers.build_registers output.
    `previous`: an earlier agenda; its notes and the team's include choices are kept by item key.
    `record`: (label, value) pairs from the opportunity record, listed first under basic information.
    `milestones`: (label, date, source) bid dates from the opportunity record, listed first under the
    bid schedule.
    """
    kept = {}
    for item in previous or []:
        if isinstance(item, dict) and current_key(item.get('key')):
            entry = kept.setdefault(current_key(item['key']), {'notes': [], 'included': None})
            if item.get('notes'):
                entry['notes'].append(item['notes'])
            if item.get('include_set'):
                entry['included'] = bool(item.get('included'))
    facts = _facts_by_item(evaluation or {}, scope, record, tender, registers, milestones or ())
    agenda = []
    for key, title, kind, optional, prompt in ITEMS:
        found = facts[key]
        team = (kept.get(key) or {}).get('included')
        included = True if not optional else (team if team is not None else bool(found))
        agenda.append({'key': key, 'title': title, 'kind': kind, 'optional': optional, 'included': included,
                       'include_set': optional and team is not None, 'facts': found, 'prompt': prompt,
                       'empty_note': '' if found or kind == 'discussion' else NOT_FOUND,
                       'notes': '\n\n'.join((kept.get(key) or {}).get('notes') or [])})
    return agenda
