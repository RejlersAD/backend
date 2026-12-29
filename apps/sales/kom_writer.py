"""AI writer for the bid kick-off meeting (KOM) presentation (approved 2026-12-25).

Turns the KOM record's facts and the tender's own sections into short slide content: one AI request
per slide, run in parallel. Every item cites the excerpts it uses. The code keeps an item only when
its citations exist and every number in it appears in a cited excerpt; quantities in tables come
from the tender sheet reader (kom_quantities), never from the AI. A slide that fails, or every slide
when the AI is off or fails, is rendered from the record's facts as before (no-AI mode).

The result is stored in the record (registers['kom_writer']) with the excerpts it cites, so an
approved revision renders exactly as approved. It is reused while its inputs are unchanged: a repeat
refresh with the same tender data makes no AI request.
"""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor

from django.utils import timezone

WRITER_VERSION = 1
MAX_WORKERS = 6
CALL_CHARS = 40_000          # tender text per request (the provider input limit is 120 kB with the schema)
CHUNK = 2400                 # characters of one section excerpt
MAX_TEXT = 320               # an item longer than this is rejected (slides hold short phrases)
MAX_LABEL = 70
NOTE_TEXT = 300              # characters of a cited excerpt kept in the record for the speaker notes
RECORD = 'Opportunity record'
REGISTER = 'RADAI tender registers'

_HASH_PREFIX = re.compile(r'^[0-9a-f]{12}_')
_NUMBER = re.compile(r'\d+(?:\.\d+)?')
_THOUSANDS = re.compile(r'(?<=\d),(?=\d{3}\b)')
_SUBSCRIPTS = str.maketrans('₀₁₂₃₄₅₆₇₈₉⁰¹²³⁴⁵⁶⁷⁸⁹', '01234567890123456789')


def _text(value):
    return ' '.join(str(value or '').split())


def source_name(name):
    """A stored file name without RADAI's storage prefix."""
    return _HASH_PREFIX.sub('', _text(name))


_WORDS = {word: str(value) for value, word in enumerate(
    'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen '
    'seventeen eighteen nineteen twenty'.split())}
_WORDS.update({'thirty': '30', 'forty': '40', 'fifty': '50', 'sixty': '60', 'seventy': '70', 'eighty': '80',
               'ninety': '90', 'hundred': '100'})
_NUMBER_WORD = re.compile(r'\b(' + '|'.join(_WORDS) + r')\b', re.I)


def numbers(text, words=True):
    """The numbers a text states (subscripts read as digits, thousands separators ignored). With `words`,
    number words count too ('sixteen' is 16), so a number cannot slip past the check in letters."""
    text = _THOUSANDS.sub('', _text(text).translate(_SUBSCRIPTS))
    found = set(_NUMBER.findall(text))
    if words:
        found |= {_WORDS[word.lower()] for word in _NUMBER_WORD.findall(text)}
    return found


# --- schemas -----------------------------------------------------------------------------------

_S = {'type': 'string'}
_CITES = {'type': 'array', 'items': {'type': 'string'}}


def _obj(**properties):
    return {'type': 'object', 'additionalProperties': False, 'required': list(properties),
            'properties': properties}


def _rows(*fields):
    return {'type': 'array', 'items': _obj(**{field: _S for field in fields}, cites=_CITES)}


_ITEMS = {'type': 'array', 'items': _obj(text=_S, cites=_CITES)}
_GROUPS = {'type': 'array', 'items': _obj(heading=_S, bullets=_ITEMS)}

SCHEMAS = {
    'introduction': _obj(groups=_GROUPS, glance=_rows('label', 'value'), basic=_rows('label', 'value')),
    'background': _obj(rows=_rows('area', 'item', 'description'), why=_ITEMS),
    'objectives': _obj(groups=_GROUPS),
    'packages': _obj(packages=_rows('package', 'name', 'area'), groups=_GROUPS, notes=_ITEMS),
    'checks': _obj(clarifications=_rows('question')),
    'approach': _obj(steps=_rows('title', 'detail'), groups=_GROUPS),
    'facilities': _obj(rows=_rows('area', 'existing', 'change'), common=_ITEMS),
    'disciplines': _obj(rows=_rows('discipline', 'activities', 'deliverables')),
    'support': _obj(rows=_rows('function', 'activities', 'outputs'), personnel=_rows('experience', 'roles')),
    'requirements': _obj(rows=_rows('topic', 'requirement'), software=_rows('discipline', 'software')),
    'deliverables': _obj(rows=_rows('discipline', 'groups')),
    'inputs': _obj(groups=_GROUPS),
    'schedule': _obj(rows=_rows('milestone', 'status')),
}
LABEL_FIELDS = {'label', 'area', 'item', 'topic', 'discipline', 'function', 'experience', 'milestone', 'title',
                'heading', 'package', 'name'}

COMMON = ('Write for slides: short phrases, no full stops at the end of bullets, the tender\'s own terms '
          'and abbreviations. Never copy a tender sentence; summarise it. Cite excerpt ids in "cites". ')
INSTRUCTIONS = {
    'introduction': (
        'Slide "Project introduction". groups: 2 or 3 groups, each a heading of 2 to 4 words and 2 or 3 bullets '
        'of at most 14 words, covering what the client intends, what it is buying, and the split of work between '
        'the parties when the tender states it. glance: 4 to 7 rows "tender at a glance" (label at most 4 words, '
        'value at most 8 words) for key facts the excerpts state, such as the number of packages, the areas or '
        'assets, the execution period, the design life and the contract interfaces. basic: up to 6 rows for the '
        'basic information table, only tender facts that the record excerpts do not already give (for example '
        'the project number, the scope of services, the governing scope document with its revision and date, '
        'the site location, the project schedule); label at most 4 words, value at most 14 words.'),
    'background': (
        'Slide "Project background": the existing facilities and why the work is needed. rows: 6 to 12 rows of '
        'existing infrastructure: area = the asset, field or site group the tender names (at most 3 words, the '
        'same spelling for one area), item = the facility type (at most 4 words), description = what exists, at '
        'most 12 words. why: 2 or 3 bullets of at most 16 words on why the client needs the work, only as the '
        'tender states it.'),
    'objectives': (
        'Slide "Project objectives": exactly 3 groups: the client\'s objectives, the engineering scope the tender '
        'asks the consultant to perform, and the expected outcomes the client receives. Headings of at most 4 '
        'words; 3 or 4 bullets each of at most 12 words.'),
    'packages': (
        'Slide "Scope of work". Keep the answer short. packages: one row for each package excerpt of kind register '
        '(ids starting with P), in the same order, citing only that P id plus at most one section id; package = the '
        'package code exactly as written there (for example "2A" or "7.1"); '
        'name = a plain name of at most 6 words (work type and location; tender abbreviations allowed); area = the '
        'asset, field or area the package belongs to as the tender names it (at most 3 words, the same spelling for '
        'every package of one area; "" when not stated). Never write quantities. When there are no package '
        'excerpts but the tender lists packages or lots, give one row per package from the tender sections. '
        'groups: only when the tender has no packages, 2 or 3 groups summarising the scope of work; otherwise []. '
        'notes: up to 2 lines of at most 25 words, such as abbreviations used and package numbers the tender '
        'leaves unused.'),
    'checks': (
        'Clarification questions for the client: up to 3 questions of at most 30 words, each where the excerpts '
        'disagree with each other (for example a package scope that names an item or location its quantity '
        'sheet does not list, or totals that do not add up). Cite the excerpts that disagree. Never repeat a '
        'question from the "already raised" excerpt; [] when there is none.'),
    'approach': (
        'Slide "Technical approach": the proposed execution route for this tender, drawn from what the tender '
        'requires (it is the bidder\'s proposal for review). steps: 4 to 6 steps in order, title at most 3 words, '
        'detail at most 10 words. groups: 2 groups (such as key decision points, and reviews or quality gates) '
        'of 3 bullets of at most 12 words.'),
    'facilities': (
        'Slide "Facilities". rows: 4 to 8 rows, one per asset or site group: area (at most 4 words), existing = '
        'what exists today (at most 10 words), change = the new or modified facilities the tender requires there '
        '(at most 14 words). common: up to 6 labels of at most 5 words for engineering services common to all '
        'areas.'),
    'disciplines': (
        'Slide "Discipline activities": one row per engineering discipline the excerpts cover (6 to 11 rows, '
        'related disciplines may share a row): activities = the key activities, at most 18 words as short '
        'phrases separated by commas; deliverables = the main deliverable types the tender names for it, at '
        'most 14 words, or "TBC".'),
    'support': (
        'Slide "Discipline activities: management and support". rows: 3 to 7 non-design functions the tender '
        'requires (only those it states, such as project management, planning and controls, quality, document '
        'control, procurement support, digital engineering): activities at most 14 words, outputs at most 10 '
        'words. personnel: the key personnel minimum experience groups exactly as the tender states them '
        '(experience such as "15 years", roles at most 20 words); [] when not stated.'),
    'requirements': (
        'Slide "Critical technical requirements". rows: 5 to 9 rows, topic at most 3 words, requirement at most 16 '
        'words: the governing standards, design life, special service or safety requirements, mandatory studies, '
        'model reviews and procurement specifications the tender makes mandatory, with document numbers exactly '
        'as written. software: up to 9 rows of the software the tender requires, by discipline, names exactly as '
        'written; [] when not stated.'),
    'deliverables': (
        'Slide "Engineering deliverables": 5 to 9 rows, discipline (or two related disciplines) and groups = the '
        'main deliverable groups the tender names, at most 22 words. Never count or estimate quantities or hours.'),
    'inputs': (
        'Slide "Inputs required": exactly 2 groups: what the bid team must prepare for the bid (inputs, '
        'submittals, plans), and what must be obtained or clarified from the client (missing attachments, data, '
        'dates, open quantities). 3 to 6 bullets each, at most 16 words.'),
    'schedule': (
        'Slide "Bid schedule and milestones": 4 to 9 rows in time order: milestone at most 6 words; status = the '
        'date or duration as stated, or "TBC" with who confirms it (at most 8 words). Use the record\'s bid '
        'dates, the tender\'s issue date, execution period and review stages; leave out sales follow-up tasks.'),
}


# --- excerpts ----------------------------------------------------------------------------------

def _pages(values):
    pages = sorted({int(value) for value in values if str(value).isdigit()})
    if not pages:
        return ''
    return f'p. {pages[0]}' if pages[0] == pages[-1] else f'pp. {pages[0]}–{pages[-1]}'


def _excerpt(excerpt_id, text, source='', location='', kind='tender'):
    return {'id': excerpt_id, 'kind': kind, 'source': source_name(source), 'location': _text(location),
            'text': _text(text)}


def _kind(source):
    if source == RECORD:
        return 'record'
    if re.match(r'^(?:proposal tender|tender scope)', source or '', re.I):
        return 'register'
    return 'tender'


class _Collect:
    """Excerpts of one request, up to a character budget; an excerpt is added once."""

    def __init__(self, limit=CALL_CHARS):
        self.items, self.ids, self.used, self.limit = [], set(), 0, limit

    def add(self, excerpt):
        if not excerpt['text'] or excerpt['id'] in self.ids:
            return True
        size = len(excerpt['text']) + 60
        if self.used + size > self.limit:
            return False
        self.items.append(excerpt)
        self.ids.add(excerpt['id'])
        self.used += size
        return True

    def extend(self, excerpts):
        for excerpt in excerpts:
            self.add(excerpt)


def _section_head(section):
    path = section.get('path') or [section.get('title')]
    parent = f'{path[-2]} > ' if len(path) > 1 else ''
    return f"{section['number']} {parent}{section['title']}"


def _section(index, section, limit=None):
    """A section's text as excerpts of at most CHUNK characters (`limit`: characters in all)."""
    head = _section_head(section)
    chunks, text, pages, used = [], '', [], 0
    for unit in section.get('units') or []:
        piece = _text(unit.get('text'))
        if not piece:
            continue
        if text and len(text) + len(piece) > CHUNK:
            chunks.append((text, pages))
            text, pages = '', []
        text = f'{text} {piece}'.strip()
        pages.append(unit.get('page'))
        used += len(piece)
        if limit and used >= limit:
            break
    if text:
        chunks.append((text, pages))
    excerpts = []
    for number, (body, chunk_pages) in enumerate(chunks):
        if limit:
            body = body[:max(200, limit - sum(len(item['text']) for item in excerpts))]
        excerpts.append(_excerpt(f'S{index}' + (f'.{number}' if number else ''), f'{head}: {body}',
                                 section.get('source_file'), _pages(chunk_pages or [section.get('page')])))
    return excerpts


def _in_packages(section):
    return 'packages' in (section.get('parent_topics') or [])


def _topics(section):
    return set(section.get('topics') or [])


def _discipline(section):
    from .kom_outline import discipline_of

    if _in_packages(section) or 'scope' not in set(section.get('parent_topics') or []) | _topics(section):
        return ''
    for title in reversed(section.get('path') or [section.get('title')]):
        name = discipline_of(title)
        if name:
            return name
    return ''


def _agenda_facts(agenda, *keys):
    excerpts = []
    for item in agenda:
        if item['key'] not in keys:
            continue
        for number, fact in enumerate(item.get('facts') or [], 1):
            source = fact.get('source_file') or ''
            excerpts.append(_excerpt(f"A-{item['key']}-{number}", fact.get('text'), source,
                                     fact.get('source_page'), _kind(source)))
    return excerpts


def _sheet_excerpts(quantities):
    from .kom_quantities import sheet_line

    excerpts = []
    for sheet in (quantities or {}).get('sheets') or []:
        package, scopes, stated = sheet_line(sheet, '; ')
        notes = ' '.join(f"{note['number']}) {note['text']}" if note.get('number') else note['text']
                         for note in sheet.get('notes') or [])
        text = (f"Package {sheet['package']} quantity sheet: {package}. Quantities by scope: {scopes or 'none read'}."
                + (f' Quantities in the notes: {stated}.' if stated else '')
                + (f' Tender notes: {notes}' if notes else '')
                + (f" Totals disagree: {'; '.join(sheet['issues'])}" if sheet.get('issues') else ''))
        excerpts.append(_excerpt(f"P{sheet['package']}", text, sheet.get('source_file'), sheet.get('source_page'),
                                 'register'))
    return excerpts


def _register_excerpts(registers):
    disciplines = [_excerpt(f'D{number}', f"{row['name']} (tender activities): "
                            + '; '.join(_text(activity['text']) for activity in row.get('activities') or []),
                            (row.get('activities') or [{}])[0].get('source_file') or REGISTER,
                            (row.get('activities') or [{}])[0].get('source_page') or '', 'register')
                   for number, row in enumerate(registers.get('disciplines') or [], 1)]
    deliverables = [_excerpt(f'L{number}', f"Deliverable: {row['title']}" + (f" ({row['package']})" if row.get('package')
                                                                           else ''),
                             row.get('source_file') or REGISTER, row.get('source_page'), 'register')
                    for number, row in enumerate(registers.get('deliverables') or [], 1)]
    requirements = [_excerpt(f'T{number}', f"Mandatory requirement: {row['text']}", row.get('source_file'),
                             row.get('source_page'))
                    for number, row in enumerate(((registers.get('requirements') or {}).get('items') or []), 1)]
    return disciplines, deliverables, requirements


def build_requests(agenda, registers, tender, raised=()):
    """{slide: payload} for the AI requests. Pure: the same record and tender give the same payloads."""
    outline = (tender or {}).get('outline') or []
    sections = list(enumerate(outline))
    quantities = (registers or {}).get('package_quantities') or {}
    sheets = _sheet_excerpts(quantities)
    disciplines, deliverables, requirements = _register_excerpts(registers or {})

    def pick(test, limit=None):
        return [excerpt for index, section in sections if test(section) for excerpt in _section(index, section, limit)]

    def top(*topics, depth=3, packages=False):
        return lambda section: (bool(_topics(section) & set(topics)) and section['depth'] <= depth
                                and (packages or not _in_packages(section)))

    package_intros = pick(lambda s: _in_packages(s) and 'introduction' in _topics(s), 1400)
    package_titles = [_excerpt(f'S{index}', _section_head(section), section.get('source_file'),
                               _pages([section.get('page'), section.get('end_page')]))
                      for index, section in sections if _in_packages(section) and section['depth'] == 2]
    files = sorted(({source_name(section.get('source_file')) for section in outline}
                    | {source_name(sheet.get('source_file')) for sheet in (quantities.get('sheets') or [])}) - {''})
    supplied = [_excerpt('F', 'Tender files read by RADAI: ' + '; '.join(files), REGISTER, '', 'register')] if files else []
    already = [_excerpt('C', 'Already raised: ' + ' | '.join(_text(question) for question in raised), RECORD, '',
                        'record')] if raised else []
    by_discipline = {}
    for index, section in sections:
        name = _discipline(section)
        if name:
            by_discipline.setdefault(name, []).extend(_section(index, section, 900))
    discipline_text = [excerpt for rows in by_discipline.values() for excerpt in rows[:6]]

    plan = {
        'introduction': [_agenda_facts(agenda, 'basic_info', 'introduction', 'objectives'),
                         pick(top('introduction', 'objectives', depth=1)), pick(top('design_basis', depth=2), 900),
                         pick(top('scope', depth=1), 1500), pick(top('schedule', depth=2), 900), package_titles],
        'background': [_agenda_facts(agenda, 'background'), pick(top('background', 'facilities')),
                       pick(top('introduction', depth=1), 2500)],
        'objectives': [_agenda_facts(agenda, 'objectives', 'introduction'), pick(top('introduction', 'objectives',
                                                                                     depth=1)),
                       pick(top('approach', depth=2), 1200), pick(top('scope', depth=1), 1500),
                       pick(top('deliverables', depth=2), 800)],
        # Kept light: a long request makes the model reason past its output budget.
        'packages': [sheets, already, pick(top('introduction', depth=1), 3000),
                     pick(lambda s: _in_packages(s) and 'introduction' in _topics(s), 700)
                     or package_titles],
        'approach': [_agenda_facts(agenda, 'approach', 'strategy'), pick(top('approach', depth=3), 1800),
                     pick(top('review', depth=3), 1200), pick(top('scope', depth=1), 1500),
                     pick(lambda s: _in_packages(s) and 'approach' in _topics(s), 900)],
        'facilities': [_agenda_facts(agenda, 'facilities'), pick(top('facilities', 'background'), 1500),
                       pick(lambda s: 'facilities' in _topics(s) and not _in_packages(s), 1200), package_intros],
        'disciplines': [disciplines, discipline_text, pick(top('deliverables', depth=3), 600)],
        'support': [_agenda_facts(agenda, 'inputs'), pick(top('manpower', depth=3)), pick(top('review', depth=3), 1200),
                    pick(lambda s: 'approach' in set(s.get('parent_topics') or []) | _topics(s)
                         and s['depth'] <= 3 and not _in_packages(s) and 'procure' in s['title'].lower(), 1500),
                    pick(top('software', depth=3), 1500), pick(top('schedule', depth=3), 900)],
        'requirements': [_agenda_facts(agenda, 'requirements'), pick(top('design_basis', depth=3)),
                         pick(top('software', depth=3)), requirements],
        'deliverables': [_agenda_facts(agenda, 'deliverables'), deliverables,
                         pick(top('deliverables', depth=3)), pick(lambda s: _in_packages(s) and 'deliverables'
                                                                  in _topics(s), 600)],
        'inputs': [_agenda_facts(agenda, 'inputs', 'risks'), already, supplied, pick(top('manpower', depth=3), 1500),
                   [item for item in sheets if 'Totals disagree' in item['text']],
                   pick(lambda s: re.search(r'attachments?', s['title'], re.I) and s['depth'] <= 2, 2000)],
        'schedule': [_agenda_facts(agenda, 'schedule'), pick(top('schedule', depth=3), 1200),
                     pick(top('review', depth=3), 900), pick(top('introduction', depth=1), 1200)],
    }
    plan['checks'] = plan['packages']
    requests = {}
    for slide, parts in plan.items():
        collect = _Collect()
        for part in parts:
            collect.extend(part)
        if slide in ('packages', 'checks') and not sheets and not package_titles:
            continue
        if collect.items:
            requests[slide] = {'slide': slide, 'excerpts': collect.items}
    return requests


# --- checks ------------------------------------------------------------------------------------

def _clean_item(item, excerpts, strings, issues, slide):
    """The item with its strings cleaned, or None when its citations or numbers are not supported."""
    cites = [cite for cite in item.get('cites') or [] if cite in excerpts]
    if not cites:
        issues.append(f'{slide}: an item without a valid citation was left out')
        return None
    cited = ' '.join(excerpts[cite]['text'] for cite in cites)
    known = numbers(cited)
    clean = {'cites': sorted(set(cites))}
    for field in strings:
        value = _text(item.get(field)).rstrip('.')
        limit = MAX_LABEL if field in LABEL_FIELDS else MAX_TEXT
        if len(value) > limit or '…' in value:
            issues.append(f'{slide}: an item longer than a slide line was left out')
            return None
        missing = numbers(value) - known
        if missing:
            issues.append(f"{slide}: an item stating {', '.join(sorted(missing))} without a cited source was left out")
            return None
        clean[field] = value
    if not any(clean.get(field) for field in strings):
        return None
    return clean


def _clean_list(values, excerpts, strings, issues, slide):
    return [clean for clean in (_clean_item(item, excerpts, strings, issues, slide) for item in values or [])
            if clean is not None]


def _clean_groups(groups, excerpts, issues, slide):
    result = []
    for group in groups or []:
        bullets = _clean_list(group.get('bullets'), excerpts, ('text',), issues, slide)
        heading = _text(group.get('heading')).rstrip('.:')
        cited = ' '.join(excerpts[cite]['text'] for bullet in bullets for cite in bullet['cites'])
        if bullets and len(heading) <= MAX_LABEL and not numbers(heading) - numbers(cited):
            result.append({'heading': heading, 'bullets': bullets})
    return result


MINIMUM = {   # the least a slide needs to replace its no-AI version
    'introduction': lambda c: len(c['groups']) >= 2,
    'background': lambda c: len(c['rows']) >= 3,
    'objectives': lambda c: len(c['groups']) >= 2,
    'packages': lambda c: len(c['packages']) >= 2 or len(c['groups']) >= 2,
    'approach': lambda c: len(c['steps']) >= 3,
    'facilities': lambda c: len(c['rows']) >= 2,
    'disciplines': lambda c: len(c['rows']) >= 3,
    'support': lambda c: len(c['rows']) >= 2 or len(c['personnel']) >= 2,
    'requirements': lambda c: len(c['rows']) >= 3,
    'deliverables': lambda c: len(c['rows']) >= 3,
    'inputs': lambda c: len(c['groups']) >= 1,
    'checks': lambda c: True,
    'schedule': lambda c: len(c['rows']) >= 3,
}


def check(slide, proposal, payload):
    """(content or None, issues): the AI answer for one slide with every unsupported item left out."""
    excerpts = {item['id']: item for item in payload['excerpts']}
    issues = []
    proposal = proposal if isinstance(proposal, dict) else {}
    content = {}
    for field, spec in SCHEMAS[slide]['properties'].items():
        item = spec['items']
        if 'bullets' in item['properties']:
            content[field] = _clean_groups(proposal.get(field), excerpts, issues, slide)
        else:
            strings = [name for name in item['properties'] if name != 'cites']
            content[field] = _clean_list(proposal.get(field), excerpts, strings, issues, slide)
    if slide == 'packages':
        codes = {item['id'][1:] for item in payload['excerpts'] if item['kind'] == 'register' and item['id'].startswith('P')}
        if codes:   # a package row must name a package sheet; one row per package
            seen, rows = set(), []
            for row in content['packages']:
                if row['package'] in codes and row['package'] not in seen:
                    seen.add(row['package'])
                    rows.append(row)
            content['packages'] = rows
    if not MINIMUM[slide](content):
        return None, issues + [f'{slide}: too little supported content; the no-AI version is used']
    cited = sorted({cite for value in content.values() for entry in value
                    for cite in (entry.get('cites') or [c for b in entry.get('bullets', []) for c in b['cites']])})
    content['refs'] = {cite: {'source': excerpts[cite]['source'], 'location': excerpts[cite]['location'],
                              'kind': excerpts[cite]['kind'], 'text': excerpts[cite]['text'][:NOTE_TEXT]}
                       for cite in cited}
    return content, issues


# --- writer ------------------------------------------------------------------------------------

def _input_hash(requests, model):
    blob = json.dumps({'version': WRITER_VERSION, 'model': model, 'requests': requests,
                       'instructions': INSTRUCTIONS, 'common': COMMON}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def suggested_questions(writer):
    """Clarification questions the writer found (origin 'ai'), for the team to keep or drop."""
    from .kom_registers import _QUESTION_PREFIX, stable_id

    rows = []
    packages = ((writer or {}).get('slides') or {}).get('checks') or {}
    for entry in packages.get('clarifications') or []:
        ref = (packages.get('refs') or {}).get(entry['cites'][0]) or {}
        rows.append({'id': stable_id('Q', _QUESTION_PREFIX.sub('', entry['question'])), 'question': entry['question'],
                     'source_file': ref.get('source') or '', 'source_page': ref.get('location') or '',
                     'origin': 'ai'})
    return rows


def write_slides(agenda, registers, tender, previous=None, raised=()):
    """The writer's record entry: {'version', 'input_hash', 'status', 'model', 'generated_at', 'slides',
    'fallback', 'issues', 'message', 'ai_usage'}. status: ai (every slide), partial, no_ai."""
    from .email_ai_provider import analyze_kick_off_sources, email_ai_configuration
    from .technical_proposal_authoring import BLOCKED_REASONS, ProviderStop, _call, ai_usage_summary

    requests = build_requests(agenda, registers, tender, raised)
    config = email_ai_configuration()
    digest = _input_hash(requests, config.get('model') or '')
    previous = previous if isinstance(previous, dict) else {}
    reuse = previous.get('input_hash') == digest and previous.get('version') == WRITER_VERSION
    done = dict(previous.get('slides') or {}) if reuse else {}
    # Slides that failed for a provider reason are asked again; those the checks rejected are not.
    rejected = {slide: reason for slide, reason in (previous.get('fallback') or {}).items()
                if reuse and reason == 'rejected'}
    todo = [slide for slide in requests if slide not in done and slide not in rejected]
    base = {'version': WRITER_VERSION, 'input_hash': digest, 'model': config.get('model') or ''}
    if not requests:
        return {**base, 'status': 'no_ai', 'generated_at': timezone.now().isoformat(), 'slides': {}, 'fallback': {},
                'issues': [], 'message': 'No tender text to write the slides from; the no-AI text is shown.',
                'ai_usage': ai_usage_summary([])}
    if not todo:
        return {**previous, 'reused': True}
    if todo and not config.get('ready'):
        reason = config.get('error_code') or 'disabled'
        fallback = {**rejected, **{slide: reason for slide in todo}}
        return {**base, 'status': 'partial' if done else 'no_ai', 'generated_at': timezone.now().isoformat(),
                'slides': done, 'fallback': fallback, 'issues': previous.get('issues', []) if reuse else [],
                'message': ('AI writer not used: ' + BLOCKED_REASONS.get(reason, 'the AI writer is unavailable')
                            + '. The no-AI text is shown for these slides.'),
                'ai_usage': ai_usage_summary([])}

    stop = ProviderStop()

    def run(slide):
        from django.db import connection

        try:
            return slide, _call(requests[slide], SCHEMAS[slide], COMMON + INSTRUCTIONS[slide], stop,
                                analyze=analyze_kick_off_sources, concise='Be brief: fewer rows and shorter phrases.')
        finally:
            connection.close()   # this worker thread's own connection

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = list(pool.map(run, todo))
    slides, fallback, issues = done, dict(rejected), list(previous.get('issues', []) if reuse else [])
    for slide, result in results:
        if result.get('status') != 'completed':
            fallback[slide] = result.get('error_code') or 'provider_failed'
            continue
        content, found = check(slide, result.get('proposal'), requests[slide])
        issues += found
        if content is None:
            fallback[slide] = 'rejected'
        else:
            slides[slide] = content
    failed = sorted(slide for slide, reason in fallback.items() if reason != 'rejected')
    message = ''
    if stop.tripped:
        message = stop.message
    elif failed:
        message = f"AI writer failed for: {', '.join(failed)}; the no-AI text is shown there."
    status = 'ai' if not fallback else ('partial' if slides else 'no_ai')
    return {**base, 'status': status, 'generated_at': timezone.now().isoformat(), 'slides': slides,
            'fallback': fallback, 'issues': issues[:60], 'message': message,
            'ai_usage': ai_usage_summary(stop.calls)}
