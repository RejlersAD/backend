"""Kick-off registers from the tender (no AI): discipline breakdown, deliverables register,
requirements for the compliance summary, clarification questions and suggested bid actions.

Registers come from the proposal's tender scope when it exists, otherwise from the proposal's tender
analysis (requirement matrix). Every row keeps its source. Compliance is never set here: the bid
team sets it (RADAI_PROPOSAL_RULES §7). Suggested actions have no owner or date unless the tender
or the opportunity record states the date.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter

from .kom_agenda import STORED_PREFIX, _LEADER, _PLACEHOLDER, _noise, _text, deliverable_title
from .kom_outline import DISCIPLINES, discipline_of, discipline_rows
from .kom_outline import deliverables as outline_deliverables

MAX_DELIVERABLES = 150
MIN_LISTED_DELIVERABLES = 5   # fewer listed deliverables than this: add the matrix's deliverable statements
MAX_REQUIREMENTS = 60
MAX_ACTIVITIES = 4
MAX_CLARIFICATIONS = 30
MAX_ITEM_TEXT = 320
COMPLIANCE = {'open': 'Open', 'comply': 'Comply', 'deviation': 'Deviation', 'clarify': 'Clarification needed',
              'not_applicable': 'Not applicable'}
STATUS_ORDER = ('confirm_compliance', 'evidence_required', 'to_answer')
STATUS_LABELS = {'confirm_compliance': 'Compliance to confirm', 'evidence_required': 'Evidence required',
                 'to_answer': 'To answer in the proposal'}
# Catalogue tags that are not engineering disciplines of their own.
TAG_WORDS = {'hse': re.compile(r'\bhse\b|safety|hazop|hazid|environment|health', re.I),
             'cost estimate and others': re.compile(r'\bcost|estimat|\bmto\b|quantit|bill of material', re.I)}
_QUESTION_PREFIX = re.compile(r'^\s*please confirm(?: which value governs)?\s*:\s*', re.I)
_STATEMENT = re.compile(r'^[A-Z0-9(]')


def stable_id(prefix, text):
    return f"{prefix}-{hashlib.sha1(_text(text).casefold().encode('utf-8')).hexdigest()[:10]}"


def _clip(text, limit=MAX_ITEM_TEXT):
    text = _text(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _usable(text, minimum=25):
    text = _text(text)
    return (len(text) >= minimum and bool(_STATEMENT.match(text)) and not _LEADER.search(text)
            and not _PLACEHOLDER.search(text) and any(char.islower() for char in text) and not _noise(text))


def _file(name):
    return STORED_PREFIX.sub('', _text(name))[:200]


def _page(row):
    page = row.get('page') or row.get('location') or ''
    return f'p. {page}' if str(page).isdigit() else _text(page)[:120]


def _matrix(tender):
    return ((tender or {}).get('analysis') or {}).get('matrix') or []


def _discipline_words(name):
    """The words that show a requirement belongs to a catalogued discipline tag (None: tag unknown)."""
    for known, pattern in DISCIPLINES:
        if known.casefold() == name.casefold() or pattern.search(name):
            return pattern
    return TAG_WORDS.get(name.casefold())


def _disciplines(tender, scope):
    """Discipline rows: the scope documents' own discipline (or package) sections first, then the
    proposal's tender scope, then the catalogued tags of the requirement matrix. A broad tag ('HSE')
    counts only the requirements whose text names it, and a row shows no activity whose text names
    another discipline, so an electrical row never shows a corrosion line."""
    rows = discipline_rows((tender or {}).get('outline') or [], set((tender or {}).get('work_types') or []))
    if rows:
        return rows
    content = (scope or {}).get('content') or {}
    tags = (tender or {}).get('disciplines') or {}
    matrix = [row for row in _matrix(tender) if row.get('kind') in ('technical_scope', 'engineering_deliverable')]
    requirement_count, deliverable_count, activities = Counter(), Counter(), {}
    for row in matrix:
        text = _text(row.get('requirement'))
        named = discipline_of(text)
        for name in tags.get(row.get('id')) or []:
            words = _discipline_words(name)
            if name.casefold() in TAG_WORDS and not words.search(text):
                continue
            requirement_count[name] += 1
            if row.get('kind') == 'engineering_deliverable':
                deliverable_count[name] += 1
            fits = not named or (words is not None and bool(words.search(text)))
            if (fits and row.get('mandatory') and row.get('part') == 'scope'
                    and len(activities.get(name, [])) < MAX_ACTIVITIES and _usable(row.get('requirement'), 40)):
                activities.setdefault(name, []).append({'text': _clip(row['requirement'], 240),
                                                        'source_file': _file(row.get('source')),
                                                        'source_page': _page(row)})
    scope_names = [_text(row.get('name')) for row in content.get('disciplines') or [] if _text(row.get('name'))]
    if scope_names:
        scope_deliverables = Counter(_text(item.get('discipline')) for package in content.get('deliverables') or []
                                     for item in package.get('items') or [])
        source = f"Proposal tender scope v{scope['version']}"
        return [{'name': name, 'requirements': requirement_count.get(name, 0),
                 'deliverables': scope_deliverables.get(name, 0) or deliverable_count.get(name, 0),
                 'activities': activities.get(name, []), 'source': source} for name in scope_names]
    return [{'name': name, 'requirements': count, 'deliverables': deliverable_count.get(name, 0),
             'activities': activities.get(name, []), 'source': 'Proposal tender analysis'}
            for name, count in requirement_count.most_common()]


def _deliverables(tender, scope):
    """The deliverables the scope documents list and the proposal's tender scope holds; the
    requirement matrix's deliverable statements only when those list fewer than
    MIN_LISTED_DELIVERABLES."""
    content = (scope or {}).get('content') or {}
    # A deliverable is one per package: the same title in two packages is two deliverables, a title
    # repeated in one package is one. A title the tender's own deliverables section lists is not repeated.
    rows, seen, sectioned = [], set(), set()
    for entry in outline_deliverables((tender or {}).get('outline') or []):
        key = (_text(entry['package']).casefold(), entry['title'].casefold())
        if key in seen:
            continue
        seen.add(key)
        sectioned.add(entry['title'].casefold())
        rows.append({'id': stable_id('D', f"{entry['package']}|{entry['title']}"), 'package': _clip(entry['package'], 120),
                     'title': _clip(entry['title']), 'discipline': entry['discipline'], 'remarks': '',
                     'source_file': _file(entry['source_file']), 'source_page': f"p. {entry['page']}",
                     'origin': 'tender_section'})
    for package in content.get('deliverables') or []:
        for item in package.get('items') or []:
            title = _text(item.get('title'))
            key = (_text(package.get('package')).casefold(), title.casefold())
            # A title in capitals is a heading of the deliverables list, not a deliverable.
            if (title and deliverable_title(title) and any(char.islower() for char in title)
                    and key not in seen and title.casefold() not in sectioned):
                seen.add(key)
                rows.append({'id': stable_id('D', f"{package.get('package')}|{title}"),
                             'package': _text(package.get('package')), 'title': _clip(title),
                             'discipline': _text(item.get('discipline')), 'remarks': _clip(item.get('remarks'), 200),
                             'source_file': f"Proposal tender scope v{scope['version']}", 'source_page': '',
                             'origin': 'tender_scope'})
    if len(rows) >= MIN_LISTED_DELIVERABLES:
        return rows[:MAX_DELIVERABLES]
    tags = (tender or {}).get('disciplines') or {}
    for row in _matrix(tender):
        text = _text(row.get('requirement'))
        key = (_text(row.get('part_title')).casefold(), text.casefold())
        if (row.get('kind') != 'engineering_deliverable' or not _usable(text) or not deliverable_title(text)
                or key in seen or text.casefold() in sectioned):
            continue
        seen.add(key)
        rows.append({'id': row.get('id') or stable_id('D', text), 'package': _text(row.get('part_title')),
                     'title': _clip(text), 'discipline': ', '.join(tags.get(row.get('id')) or []) or discipline_of(text),
                     'remarks': '', 'source_file': _file(row.get('source')), 'source_page': _page(row),
                     'origin': 'tender_statement'})
    return rows[:MAX_DELIVERABLES]


def _requirements(tender):
    matrix = _matrix(tender)
    counts = Counter()
    for row in matrix:
        counts['total'] += 1
        counts['mandatory'] += bool(row.get('mandatory'))
        counts[row.get('status') or 'other'] += 1
        if row.get('part') == 'scope' or row.get('kind') == 'technical_scope':
            counts['scope'] += 1
            counts['scope_mandatory'] += bool(row.get('mandatory'))
    candidates, seen = [], set()
    for row in matrix:
        text = _text(row.get('requirement'))
        status = row.get('status')
        if (not row.get('mandatory') or status not in STATUS_ORDER or row.get('kind') == 'contractual'
                or not _usable(text) or text.casefold() in seen):
            continue
        seen.add(text.casefold())
        # The scope of work's own requirements first (not site-access or general client procedures).
        candidates.append((0 if row.get('part') == 'scope' else 1, STATUS_ORDER.index(status), len(candidates), {
            'id': row.get('id') or stable_id('R', text), 'text': _clip(text), 'kind': row.get('kind') or '',
            'status': status, 'status_label': STATUS_LABELS[status], 'section': _text(row.get('section_number')),
            'source_file': _file(row.get('source')), 'source_page': _page(row)}))
    candidates.sort(key=lambda entry: entry[:3])
    return {'counts': dict(counts), 'items': [entry[3] for entry in candidates[:MAX_REQUIREMENTS]],
            'listed_of': len(candidates)}


def build_registers(tender, scope):
    """{'disciplines', 'deliverables', 'requirements', 'package_quantities'} for the kick-off record.
    'package_quantities': the tender's package quantity sheets (kom_quantities), as read; {} when none."""
    disciplines, deliverables = _disciplines(tender, scope), _deliverables(tender, scope)
    listed = Counter(row['discipline'] for row in deliverables if row.get('discipline'))
    for row in disciplines:
        row['deliverables'] = row.get('deliverables') or listed.get(row['name'], 0)
    return {'disciplines': disciplines, 'deliverables': deliverables, 'requirements': _requirements(tender),
            'package_quantities': (tender or {}).get('package_quantities') or {}}


# A question about contract terms is for the commercial team, not the bid kick-off.
_CONTRACT_TERMS = re.compile(r'terminat|indemn|liabilit|payment|invoice|warrant|negotiat|force majeure|'
                             r'liquidated damages|insurance|guarantee|\btax(?:es|ation)?\b|retention|penalt', re.I)
# A question that asks for a fact the opportunity record already states.
KNOWN_FACT_QUESTIONS = {
    'closing_date': re.compile(r'closing date|submission (?:date|deadline)|due date|bid due|deadline for submission',
                               re.I),
    'duration': re.compile(r'\b(?:contract|project) duration\b|completion period', re.I),
    'reference': re.compile(r'\b(?:tender|rfq|rfp|enquiry) (?:reference|number|no\.?)\b', re.I),
}


_BULLET_BREAK = re.compile(r'\s+[▪•●◦■□►‣∙]\s*')
_VALUE_UNIT = re.compile(r'\b\d+\s*(days?|weeks?|months?|years?|hours?)\b', re.I)


def _mixed_units(text):
    """A 'which value governs' question between values in different units ('5 years; 15 days'): two
    different facts read as one, not a conflict to clarify."""
    if 'different values' not in text.lower():
        return False
    return len({unit.lower().rstrip('s') for unit in _VALUE_UNIT.findall(text)}) > 1


def _part_role(analysis, source):
    name = _text(source.get('source') or source.get('source_file'))
    match = re.search(r'\d+', str(source.get('page') or source.get('source_page') or source.get('location') or ''))
    if not name or not match:
        return ''
    page = int(match.group())
    for part in (analysis or {}).get('parts') or []:
        other = _text(part.get('source'))
        if other and (other.endswith(name) or name.endswith(other)) and int(part.get('from') or 0) <= page <= int(
                part.get('to') or 0):
            return part.get('role') or ''
    return ''


def tender_questions(tender, evaluation, known=()):
    """Clarification questions the tender analyses raise: [{'id', 'question', 'source_file', 'source_page'}].

    `known`: KNOWN_FACT_QUESTIONS keys the opportunity record already answers; those questions and
    questions on contract terms (from the contract or commercial parts) are left out."""
    from .kom_quantities import questions as quantity_questions

    rows, seen = [], set()
    analysis = (tender or {}).get('analysis') or {}
    # Totals that disagree with their rows first: specific, source-linked and never corrected by RADAI.
    for row in quantity_questions((tender or {}).get('package_quantities')):
        seen.add(row['question'].casefold())
        rows.append({'id': stable_id('Q', row['question']), 'question': _clip(row['question'], 500),
                     'source_file': row['source_file'], 'source_page': row['source_page']})
    candidates = [(row.get('question'), (row.get('sources') or [{}])[0] if row.get('sources') else {})
                  for row in analysis.get('client_questions') or []]
    for row in (evaluation or {}).get('critical_clarifications') or []:
        evidence = (row.get('evidence') or [{}])[0] if row.get('evidence') else {}
        candidates.append((row.get('question') or row.get('why_material'), evidence))
    for question, source in candidates:
        # A question read across a list ends where the next list item starts.
        question = _BULLET_BREAK.split(_text(question))[0].rstrip(' ,;:')
        body = _QUESTION_PREFIX.sub('', question)
        if (len(body.split()) < 4 or not any(char.islower() for char in body) or _PLACEHOLDER.search(body)
                or body.casefold() in seen or _mixed_units(body)):
            continue
        if (_CONTRACT_TERMS.search(body) or _part_role(analysis, source) in ('contract', 'commercial')
                or any(KNOWN_FACT_QUESTIONS[key].search(body) for key in known if key in KNOWN_FACT_QUESTIONS)):
            continue
        seen.add(body.casefold())
        rows.append({'id': stable_id('Q', body), 'question': _clip(question, 500),
                     'source_file': _file(source.get('source') or source.get('source_file')),
                     'source_page': _page({'page': source.get('page') or source.get('source_page'),
                                           'location': source.get('location')})})
    return rows[:MAX_CLARIFICATIONS]


def merge_clarifications(existing, questions):
    """The team's list with new questions added; the team's wording and choices are kept. A question
    carries its origin: 'tender' (the analyses, the default) or 'ai' (suggested by the KOM writer).

    A RADAI question (tender or ai) that is no longer raised is dropped only when the team has not touched
    it: its wording still gives its own id (as written by RADAI) and it is still included."""
    current = {question['id'] for question in questions}

    def untouched_stale(row):
        return (row.get('origin') in ('tender', 'ai') and row.get('id') not in current and row.get('include', True)
                and row.get('id') == stable_id('Q', _QUESTION_PREFIX.sub('', _text(row.get('question')))))

    rows = [dict(row) for row in existing or [] if not untouched_stale(row)]
    known = {row.get('id') for row in rows}
    for question in questions:
        if question['id'] not in known:
            known.add(question['id'])
            rows.append({**question, 'origin': question.get('origin') or 'tender', 'include': True})
    return rows[:MAX_CLARIFICATIONS * 2]


def suggested_actions(registers, record_due=None, clarifications=0):
    """Bid-preparation actions the tender calls for. Owners and dates are left to the bid team, except the
    submission date that the opportunity record states."""
    actions = []

    def add(task, key, due=''):
        actions.append({'id': stable_id('A', task), 'task': task, 'owner': '', 'due': due, 'status': 'open',
                        'agenda_key': key, 'origin': 'suggested'})

    for row in registers.get('disciplines') or []:
        add(f"{row['name']}: confirm scope, deliverables and man-hours input", 'disciplines')
    counts = (registers.get('requirements') or {}).get('counts') or {}
    if (registers.get('requirements') or {}).get('items'):
        add('Set the compliance status of the key mandatory requirements (compliance summary)', 'requirements')
    if counts.get('evidence_required'):
        count = counts['evidence_required']
        add(f"Collect the evidence the tender requires ({count} requirement{'' if count == 1 else 's'})",
            'requirements')
    if clarifications:
        add('Agree and send the clarification questions to the client', 'schedule')
    if registers.get('deliverables'):
        add('Review the deliverables register against the tender scope', 'deliverables')
    add('Prepare the man-hour estimate and the resource plan', 'inputs')
    add('Internal technical review of the proposal', 'schedule')
    add('Submit the proposal', 'schedule', record_due or '')
    return actions
