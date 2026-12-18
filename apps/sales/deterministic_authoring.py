"""Technical proposal drafting without AI (DEC-TP-001, "deterministic" author mode).

RFT-driven drafts use Rejlers wording, current bid facts and source-backed project responses.
Source excerpts remain available to reviewers and every drafted part requires editorial review.
Older configurations retain their quoted-clause drafting behaviour.
"""
from __future__ import annotations

import re
from collections import Counter

from .technical_proposal_authoring import finding, package_register, _main_document_rank, _register_title

MAX_CLAUSE_CHARS = 2200
MAX_QUOTED_REQUIREMENTS = 10
MAX_DELIVERABLES = 80
NUMBERED_HEADING = re.compile(r'^\s*(?:\d{1,2}(?:\.\d{1,2}){0,3}\.?|[A-H]\.)\s+[A-Z][^\n]{2,90}$')
LIST_MARK = re.compile(r'^\s*(?:[•\-–o▪●■\uf0b7]|\(?[a-z]\)|\(?[ivx]{1,4}\)|\d{1,3}[.)])\s+')
_DELIVERABLE_HEADING = re.compile(
    r'^(?:\d+(?:\.\d+)*\.?\s+)?(?:[\w/&-]+\s+){0,7}(?:deliverables?|deliverable list|list of deliverables)\s*:?$', re.I)
_LIST_ONLY = re.compile(r'^(?:[•▪●■\uf0b7]|\d{1,3}[.)]|\(?[a-zA-Z][.)])$')
_DELIVERABLE_NAME = re.compile(
    r'\b(?:reports?|drawings?|calculations?|registers?|models?|data\s?sheets?|stud(?:y|ies)|'
    r'list|dossier|specifications?|schedules?|estimates?|layouts?|diagrams?|documents?|software files|'
    r'plans?|philosophy|design basis|schematics?|PFDs?|MTO|material take[- ]off|GADs?|P&IDs?)\b', re.I)


def placeholder(text):
    return {'type': 'paragraph', 'text': f'[To be written by the proposal engineer: {text}]', 'citations': []}


# --- tender clauses -----------------------------------------------------------------------

def _documents(pool):
    """Tender text windows grouped per document, in reading order: {source: [items]}."""
    documents = {}
    for item in pool:
        if item.get('kind') == 'tender' and not item.get('requirement'):
            documents.setdefault(item.get('source_path') or item.get('source') or '', []).append(item)
    return documents


PAGE_LINE = re.compile(r'^\s*(?:page\s*:?\s*)?\d{1,3}\s*(?:of|/)\s*\d{1,3}\s*$', re.I)
TOC_LINE = re.compile(r'\.{4,}|…{2,}|\s\d{1,3}\s*$')
_SPLIT_NUMBER = re.compile(r'(?m)^(\s*\d{1,2}(?:\.\d{1,2}){0,3}\.?)[ \t]*\n[ \t]*(?=[A-Z])')
_SPLIT_MARK = re.compile(r'(?m)^(\s*(?:\(?[a-z]\)|\(?[ivx]{1,4}\)|\d{1,3}[.)]|[•\-–▪●■]))[ \t]*\n[ \t]*(?=\S)')


def normalise(text):
    """PDF text with heading numbers and list markers joined to the line they belong to
    ('5.5\\nFEED DELIVERABLES' -> '5.5 FEED DELIVERABLES', 'a)\\nHSE Plan' -> 'a) HSE Plan')."""
    return _SPLIT_MARK.sub(r'\1 ', _SPLIT_NUMBER.sub(r'\1 ', text or ''))


def _heading_like(line):
    """A heading line: numbered, or mostly capitals and short."""
    line = line.strip()
    if re.match(r'^\d{1,2}(?:\.\d{1,2}){0,3}\.?\s', line):
        return True
    letters = [ch for ch in line if ch.isalpha()]
    return len(line) <= 90 and bool(letters) and sum(ch.isupper() for ch in letters) / len(letters) >= 0.7


def _is_heading(line):
    """A clause heading: decimal-numbered ('4.0', '2.6.1') or numbered and in capitals.

    Numbered list items ('1. Process Design Basis') are not headings.
    """
    line = line.strip()
    if not NUMBERED_HEADING.match(line):
        return False
    number, _, title = line.partition(' ')
    letters = [ch for ch in title if ch.isalpha()]
    capitals = bool(letters) and sum(ch.isupper() for ch in letters) / len(letters) >= 0.7
    return bool(re.match(r'^\d{1,2}\.\d', number)) or capitals


def _depth(line):
    """Numbering depth of a heading ('3.0' and '3' -> 1, '3.2' -> 2), None when unnumbered."""
    match = re.match(r'^\s*(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s', line)
    if not match:
        return None
    parts = match.group(1).split('.')
    while len(parts) > 1 and parts[-1] == '0':
        parts.pop()
    return len(parts)


def find_clause(items, pattern, max_chars=MAX_CLAUSE_CHARS):
    """The clause of a document whose heading line matches `pattern`: (title, text, citations) or None.

    The clause runs from its heading to the next numbered heading (or `max_chars`).
    """
    heading = re.compile(rf'^\s*(?:\d{{1,2}}(?:\.\d{{1,2}}){{0,3}}\.?\s+)?(?:[A-Z][A-Za-z&/-]* )?(?:{pattern})\b[^\n]{{0,80}}$',
                         re.I | re.M)
    offsets, text = [], ''
    for item in items:
        offsets.append((len(text), item['id']))
        text += normalise(item['text']) + '\n'
    # The first real heading: numbered or in capitals (not a sentence that mentions the word), and
    # not its table-of-contents entry ("5.5 FEED DELIVERABLES ....... 15").
    candidates = [m for m in heading.finditer(text) if not TOC_LINE.search(m.group(0)) and _heading_like(m.group(0))]
    # A numbered clause first: capitals alone also match cover-page titles ("SCOPE OF WORK").
    match = next((m for m in candidates if _depth(m.group(0)) is not None), candidates[0] if candidates else None)
    if not match:
        return None
    # Page headers and footers repeat on every page; they are not part of any clause.
    counts = {}
    for line in text.splitlines():
        key = ' '.join(line.split())
        if key:
            counts[key] = counts.get(key, 0) + 1
    repeated = {key for key, count in counts.items() if count >= 3}
    body_start = match.end()
    end = min(len(text), body_start + max_chars)
    level = _depth(match.group(0))
    if level is None:
        first = next((line for line in text[body_start:end].splitlines() if line.strip()), '')
        child_depth = _depth(first)
        if child_depth and child_depth > 1 and _is_heading(first):
            level = child_depth - 1
    for line in re.finditer(r'[^\n]+', text[body_start:end]):
        # The clause includes its own sub-clauses (3.1, 3.2 under 3.0) and ends at a sibling or parent.
        if line.start() > 0 and _is_heading(line.group(0)) and (level is None or (_depth(line.group(0)) or 1) <= level):
            end = body_start + line.start()
            break
    body = '\n'.join(line for line in text[body_start:end].splitlines()
                     if ' '.join(line.split()) not in repeated and not PAGE_LINE.match(line)).strip()
    if len(body) < 20:
        return None
    citations = [identifier for index, (start, identifier) in enumerate(offsets)
                 if start < end and (offsets[index + 1][0] if index + 1 < len(offsets) else len(text)) > match.start()]
    return ' '.join(match.group(0).split()), body, citations


def _paragraphs(text):
    """Quoted clause text as paragraphs and bullet lists (line breaks of the PDF joined)."""
    blocks, paragraph, items = [], [], []

    def flush():
        if paragraph:
            blocks.append(('p', ' '.join(paragraph)))
            paragraph.clear()
        if items:
            blocks.append(('l', list(items)))
            items.clear()

    for raw in text.splitlines():
        line = ' '.join(raw.split())
        if not line:
            flush()
            continue
        if LIST_MARK.match(line):
            if paragraph:
                blocks.append(('p', ' '.join(paragraph)))
                paragraph.clear()
            items.append(LIST_MARK.sub('', line))
        elif items and not line[:1].isupper():
            items[-1] += f' {line}'          # a list item continued on the next line
        else:
            if items:
                blocks.append(('l', list(items)))
                items.clear()
            paragraph.append(line)
    flush()
    return blocks


def quote_clause(clause, source):
    """Blocks quoting a tender clause verbatim, every block citing its excerpts."""
    from proposal_engine.inputs import refuse

    refuse('Quoted tender text as proposal content')
    title, body, citations = clause
    blocks = [{'type': 'paragraph', 'citations': citations,
               'text': f'The tender ({source.rsplit("/", 1)[-1]}, {title}) states:'}]
    for kind, value in _paragraphs(body):
        if kind == 'p':
            blocks.append({'type': 'paragraph', 'text': value[:4000], 'citations': citations})
        else:
            blocks.append({'type': 'bullets', 'text': '', 'items': [v[:1000] for v in value[:60]], 'citations': citations})
    return blocks


def _primary_documents(pool):
    """Primary tender documents, Request for Tender and bulletins first."""
    documents = _documents(pool)
    ranked = sorted(documents.items(), key=lambda pair: (
        -((pair[1][0].get('rank') or {}).get('tier') == 0), not pair[1][0].get('primary'), pair[0]))
    return [(source, items) for source, items in ranked if items[0].get('primary')]


def _fact_citations(pool, *values):
    from proposal_engine.precedence import fact_order

    candidates = fact_order([item for item in pool if item.get('kind') == 'tender'
                             and not item.get('requirement') and item.get('primary')])
    references = []
    for value in filter(None, values):
        match = next((item['id'] for item in candidates if value.casefold() in ' '.join(item['text'].split()).casefold()), None)
        if match and match not in references:
            references.append(match)
    return references


def definitions_part(part, pool, facts):
    """The approved opening form, populated from the current bid rather than a package TOR."""
    client = facts.get('client') or ''
    company = facts.get('company') or ''
    rft = facts.get('rft_number') or ''
    project = facts.get('tender_title') or ''
    services = ('Study & FEED Services' if re.search(r'\bstudy\s*(?:&|and)\s*FEED\b', project, re.I)
                else 'Services under the RFT')
    rows = [['COMPANY', ':', client.upper()], ['ENGINEERING CONTRACTOR (EC)', ':', company],
            ['RFT NO.', ':', rft], ['PROJECT', ':', project.upper()], ['SERVICES', ':', services]]
    missing = [label for label, _, value in rows if not value]
    citations = _fact_citations(pool, rft, project, client)
    return {'blocks': [{'type': 'table', 'text': '', 'columns': ['Term', 'Separator', 'Definition'],
                        'rows': rows, 'header': False, 'table_layout': 'definitions',
                        'source': 'generated', 'citations': citations}], 'cited': set(citations),
            'findings': [finding('ERROR', 'PROPOSAL_DEFINITIONS_INCOMPLETE',
                                 f"{part['heading']}: confirm {', '.join(missing)}.")] if missing else []}


_PACKAGE_TITLE = re.compile(r'^(?:project|package|work package)\s+title\s*[:–-]\s*(.*)', re.I)
_ENGINEERING_CENTRE = re.compile(r'^technical cent(?:er|re)\s*\(engineering\)', re.I)
_TITLE_END = re.compile(r'^(?:(?:project|document|contract)\s+(?:no\.?|number)\b|scope of work\s*$|'
                        r'(?:terms of reference|revision|date|page)\s*[:.]\s*)', re.I)
_TITLE_PREAMBLE = re.compile(r'^(?:engineering projects|(?:terms of reference|scope of work) for)\s*$', re.I)


def _package_title(entry, number):
    """Read the governing package's document title, never its storage filename."""
    if entry.get('resolved_title'):
        return entry['resolved_title']
    from proposal_engine.precedence import sort_key, source_rank

    path = entry['items'][0]['source_path']
    rank = _main_document_rank(path)
    covers = [item for item in entry['items'] if not item.get('requirement')
              and re.fullmatch(r'page\s+1(?:,\s+part\s+1)?', item['location'], re.I)
              and _main_document_rank(item.get('source_path')) == rank]
    covers.sort(key=lambda item: (sort_key(item.get('rank') or source_rank(item.get('source_path'))),
                                  item.get('source_path') != path))
    for cover in covers:
        title_lines = []
        collecting = False
        for line in filter(None, (line.strip() for line in cover['text'].splitlines())):
            field = _PACKAGE_TITLE.match(line)
            if field or _ENGINEERING_CENTRE.match(line):
                collecting = True
                if field and field[1]:
                    title_lines = [field[1]]
                continue
            if collecting and _TITLE_END.match(line):
                break
            if collecting and not _TITLE_PREAMBLE.match(line):
                title_lines.append(line)
        value = ' '.join(' '.join(title_lines).split())
        if 8 <= len(value) <= 160 and not re.search(r'\.pdf\b|\b(?:revised|issued) for\b|\[', value, re.I):
            return value, cover['id'], True
        compact = re.search(r'^terms of reference for\s+([^,;\n]{8,155})(?=,|;|$)', cover['text'], re.I | re.M)
        if compact:
            return compact[1].strip(' .'), cover['id'], True
    code = entry.get('code')
    return (f'Work Package {code}' if code else f'Work Package {number}'), entry['items'][0]['id'], False


def _company_narrative(part, pool, facts):
    project = facts.get('tender_title') or ''
    citations = _fact_citations(pool, facts.get('rft_number'), project)
    from .proposal_package_mapping import governing_packages
    register = facts.get('_governing_packages')
    if register is None:
        register = governing_packages(pool)
    if part['key'] == 'objective':
        outputs = []
        for term, name in [('EPC package', 'EPC tender packages'), ('cost estimate', 'cost estimates'),
                           ('recommendations', 'engineering recommendations')]:
            hit = next((item for entry in register for item in entry['items']
                        if term.casefold() in ' '.join(item['text'].casefold().split())), None)
            if hit:
                outputs.append(name)
                citations.append(hit['id'])
        goal = f'Rejlers will undertake the engineering services for {project}.' if project else (
            'Rejlers will deliver the engineering work defined in the governing tender packages.')
        if re.search(r'\bstudy\s*(?:&|and)\s*feed\b', project, re.I):
            goal = ('Rejlers will undertake the studies and front-end engineering design required by each work '
                    'package and develop engineering solutions for the affected facilities.')
        if outputs:
            joined = ', '.join(outputs[:-1]) + ' and ' + outputs[-1] if len(outputs) > 1 else outputs[0]
            goal += f' Where required by the package scope, we will prepare {joined}.'
        blocks = [{'type': 'paragraph', 'text': goal,
                   'source': 'generated', 'citations': citations}]
    else:
        blocks = [{'type': 'paragraph', 'text': f"This proposal sets out Rejlers’ approach to {project}." if project
                   else 'This proposal sets out Rejlers’ approach to delivering the services defined in the RFT.',
                   'source': 'generated', 'citations': citations}]
        if register:
            # Every package, in tender order and numbered as in Section 4 and Appendix II; one whose
            # governing document is unresolved keeps its place with a field (never silently dropped).
            titles = [_package_title(entry, number) if entry['items'] else
                      (f"{entry['key']} [Insert title: the governing tender document could not be resolved]", None, False)
                      for number, entry in enumerate(register, 1)]
            blocks.append({'type': 'bullets', 'text': 'The scope comprises the following work packages.',
                           'items': [f"{title} ({entry['code']})" if entry.get('resolved_title') else title
                                     for entry, (title, _, _) in zip(register, titles)],
                           'markers': ['number'] * len(register),
                           'citations': [reference for _, reference, _ in titles if reference]})
    return blocks, {ref for block in blocks for ref in block['citations']}, []


_SOURCE_FURNITURE = re.compile(r'^(?:adnoc classification|security code|page\s*:|document\s+(?:no\.?|number)|'
                               r'project\s+no\.?\s*:|date\s*:|revision\s*:|rev\.?\s*:)', re.I)


def _project_context(clause):
    """Select complete factual sentences, leaving tender instructions and extraction debris to review."""
    _, body, references = clause
    lines = [line.strip() for line in body.splitlines() if not _SOURCE_FURNITURE.match(line.strip())
             and not PAGE_LINE.match(line) and not _is_heading(line) and not re.match(r'^\d+(?:\.\d+)*\.?$', line.strip())]
    sentences = []
    for kind, value in _paragraphs('\n'.join(lines)):
        if kind != 'p':
            continue
        for sentence in re.split(r'(?<=\.)\s+(?=[A-Z])', value):
            if (35 <= len(sentence) <= 420 and sentence.endswith('.') and sentence[0].isupper()
                    and not re.search(r'\b(?:shall|must|bidder|tenderer|section|appendix)\b|\[|\.pdf\b', sentence, re.I)):
                sentences.append(sentence)
    return [{'type': 'paragraph', 'text': ' '.join(sentences[:2]), 'citations': references}] if sentences else []


_NARRATIVE_PATTERNS = {
    'Project background': (r'PROJECT BACKGROUND', r'BACKGROUND', r'DESCRIPTION OF EXISTING FACILITIES',
                           r'EXISTING FACILIT[A-Z]*', r'INTRODUCTION'),
    'Project objectives': (r'PROJECT OBJEC?TIVES?', r'PURPOSE(?: OF THIS DOCUMENT)?', r'OBJEC?TIVES?'),
    'Project scope': (r'PROJECT SCOPE', r'(?:DETAILED |GENERAL )?SCOPE OF (?:WORK|SERVICES)', r'WORK SCOPE',
                      # "5. Cathodic Protection Scope of Work" names the subject before the heading words.
                      r'(?:[A-Za-z&/-]+\s+){1,3}SCOPE OF (?:WORK|SERVICES)'),
}
# Where a sub-heading's text ends inside a longer clause (an introduction that also states the objectives).
_NARRATIVE_STOP = {
    'Project background': r'(?:project\s+)?objec?tives?|purpose|(?:project\s+)?scope\b|definitions?|abbreviations?',
    'Project objectives': r'(?:project\s+)?scope\b|definitions?|abbreviations?|references?\b|codes and standards',
    'Project scope': r'deliverables?|definitions?|abbreviations?|references?\b|codes and standards|schedule\b',
}
# Other headings named "objectives" (HSE, quality) are not the package's objectives.
_NARRATIVE_FOREIGN = re.compile(r'\b(?:HSE|SAFETY|QUALITY|HEALTH|ENVIRONMENT\w*)\b', re.I)
_FIGURE_INSTRUCTION = re.compile(r'\brefer(?:s|red)?\b[^.]{0,40}\b(?:fig\w*|attachment|appendix|annex\w*|below|above)\b|'
                                 r'\bfig(?:ure)?\s*[.-]?\s*\d', re.I)
_COVER_PAGE = re.compile(r'\bORIGINATOR\b|\bTable of Contents\b|\bSHEETS INDEX\b|\bREV\.\s+DATE\b', re.I)
_OBLIGATION_SENTENCE = re.compile(r'\b(?:CONTRACTOR|CONSULTANT|BIDDER|TENDERER)\s+(?:shall|must|should)\b', re.I)
MAX_NARRATIVE_CHARS = 1800
MAX_SCOPE_CHARS = 6000
_CONTINUES = re.compile(r'(?:[,/&(-]|\b(?:the|of|and|or|to|in|for|with|a|an|at|on|by|from|including|as|per|'
                        r'into|between|such|its|their|all|any|each)\b)\s*$', re.I)


def _narrative_lines(body, heading):
    """Clause lines without page furniture, ended at the next sub-heading's topic, list items rejoined."""
    stop = re.compile(rf'^\W*(?:\d+(?:\.\d+)*\.?\s*)?(?:{_NARRATIVE_STOP[heading]})', re.I)
    lines = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or _SOURCE_FURNITURE.match(line) or PAGE_LINE.match(line) or TOC_LINE.search(line) \
                or re.fullmatch(r'\d+(?:\.\d+)*\.?', line):
            continue
        if (_is_heading(line) or _heading_like(line)) and stop.match(line):
            break
        if _is_heading(line):
            continue
        previous = lines[-1] if lines else ''
        # A list item wrapped onto a new line ("relocation of the Equipment,\nComponents ..."). A line that
        # follows a complete item ("... V-6703 and V-6706\nAn eMOC was raised ...") starts a new sentence.
        if previous and LIST_MARK.match(previous) and not LIST_MARK.match(line) and (
                line[:1].islower() or _CONTINUES.search(previous)):
            lines[-1] = f'{previous} {line}'
            continue
        lines.append(line)
    return lines


_MODIFIED = re.compile(r'\bSection\s+(\d+(?:\.\d+)*)\s*(?:Bullet\s*#?\s*([A-Za-z0-9]{1,3})\)?\s*)?'
                       r'has been modified as follows\s*:\s*', re.I)
_PACKAGE_CODE = re.compile(r'\bP\d{5}[A-Z]?\b')


def bulletin_modifications(pool):
    """{package code: {'sections': [...], 'actions': [...]}} that Tender Bulletin forms state.

    TB-03 of RFT 6000116210: "Section 6.0 has been modified as follows: …" for P14462, and
    "ACTION REQUIRED: Include the study and FEED scope for …". A bulletin naming one package only.
    """
    from .technical_proposal_authoring import is_package_document

    result = {}
    for path, items in _documents(pool).items():
        rank = items[0].get('rank') or {}
        if rank.get('tier') != 4 or is_package_document(items[0]):
            continue
        text = ' '.join(' '.join(item['text'].split()) for item in items)
        codes = set(_PACKAGE_CODE.findall(text))
        matches = list(_MODIFIED.finditer(text))
        if len(codes) != 1 or not matches:
            continue
        entry = result.setdefault(codes.pop(), {'sections': [], 'actions': []})
        authority, citations = rank.get('label') or 'Tender Bulletin', [item['id'] for item in items]
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            body = re.split(r'\bACTION REQUIRED\s*:|\bAuthori[sz]ed Signature\b', text[match.end():end])[0].strip()
            if body:
                entry['sections'].append({'section': match.group(1), 'bullet': match.group(2) or '', 'text': body,
                                          'authority': authority, 'citations': citations})
        action = re.search(r'\bACTION REQUIRED\s*:\s*(.+?)(?:\bAuthori[sz]ed Signature\b|$)', text)
        if action:
            entry['actions'] += [{'text': sentence.strip(), 'authority': authority, 'citations': citations}
                                 for sentence in re.split(r'(?<=\.)\s+(?=[A-Z])', action.group(1)) if len(sentence) > 20]
    return result


def _section_number(title):
    match = re.match(r'^\s*(\d+(?:\.\d+)*)', title or '')
    return re.sub(r'(?:\.0)+$', '', match.group(1)) if match else ''


def _clause_narrative(items, heading, used, modifications=None):
    """The package document's own background, objectives or scope clause, as paragraphs and lists.

    The package's background and objectives are stated in full; one ranked sentence loses the
    problem statement and the objective list. Clause text already used by another sub-heading of
    the same package is not repeated. Returns [] when the document has no such clause.
    """
    for pattern in _NARRATIVE_PATTERNS.get(heading, ()):
        clause = find_clause(items, pattern)
        # A cover page or contents page titled "SCOPE OF WORK" is not the clause.
        if not clause or _NARRATIVE_FOREIGN.search(clause[0]) or _COVER_PAGE.search(clause[1]):
            continue
        _, body, refs = clause
        if heading == 'Project scope':
            # The full scope clause, not its first 2,200 characters.
            clause = find_clause(items, pattern, max_chars=MAX_SCOPE_CHARS) or clause
            _, body, refs = clause
        # A Tender Bulletin that re-issues this section ("Section 6.0 has been modified as follows")
        # governs: its wording replaces the original clause.
        section = _section_number(clause[0])
        modified = next((m for m in (modifications or {}).get('sections') or []
                         if section and not m['bullet'] and _section_number(m['section']) == section), None)
        if modified:
            body, refs = modified['text'], list(modified['citations'])
        limit = MAX_SCOPE_CHARS if heading == 'Project scope' else MAX_NARRATIVE_CHARS
        blocks, size = [], 0
        for kind, value in _paragraphs('\n'.join(_narrative_lines(body, heading))):
            if size >= limit:
                break
            if kind == 'p':
                # Instructions pointing at the tender's own figures and attachments do not read as a proposal,
                # and a background states the situation, not the contractor's obligations.
                value = re.sub(r'\s*\((?:ref\b|refer|see)[^)]*\)', '', value, flags=re.I)
                value = ' '.join(sentence for sentence in re.split(r'(?<=\.)\s+(?=[A-Z])', value)
                                 if not _FIGURE_INSTRUCTION.search(sentence)
                                 and not (heading == 'Project background' and _OBLIGATION_SENTENCE.search(sentence)))
                if len(value) < 30 or not value[:1].isupper() or re.search(r'\.pdf\b|\[', value, re.I):
                    continue
                if not value.rstrip().endswith(('.', ':', ';')):
                    value = value.rstrip(' ,') + '.'
                blocks.append({'type': 'paragraph', 'text': value[:limit], 'citations': refs})
                size += len(value)
            else:
                entries = [entry.strip() for entry in value
                           if len(entry.strip()) >= 4 and not _FIGURE_INSTRUCTION.search(entry)][:40]
                if entries:
                    blocks.append({'type': 'bullets', 'text': '', 'items': entries, 'citations': refs})
                    size += sum(map(len, entries))
        key = ' '.join(block.get('text') or ' '.join(block.get('items') or []) for block in blocks)[:300]
        if blocks and key not in used:
            used.add(key)
            if modified:
                blocks.append({'type': 'paragraph', 'citations': list(modified['citations']),
                               'text': f"Section {modified['section']} of the scope of work as modified by "
                                       f"{modified['authority']}."})
            actions = (modifications or {}).get('actions') or []
            if heading == 'Project scope' and actions:
                blocks.append({'type': 'bullets', 'citations': list(actions[0]['citations']),
                               'text': f"{actions[0]['authority']} adds the following to this package:",
                               'items': [action['text'] for action in actions]})
            return blocks
    return []


def _package_context(items, title, heading, clause):
    """Rank technical sentences in the package's own clauses, filtering administrative and field-location text."""
    terms = set(re.findall(r'[a-z0-9]{3,}', title.casefold())) - {
        'the', 'and', 'for', 'study', 'engineering', 'design', 'feed', 'scope', 'project', 'existing', 'works'}
    if heading == 'Project background':
        patterns = (r'PROJECT BACKGROUND|DESCRIPTION OF EXISTING FACILITIES', r'PROJECT OBJEC?TIVES?', r'INTRODUCTION')
        role = r'\b(?:existing|current|lack|failure|observed|experienc\w*|maintenance|corro\w*)\b'
    elif heading == 'Project objectives':
        patterns = (r'PROJECT OBJEC?TIVES?', r'PURPOSE OF THIS DOCUMENT', r'PROJECT SCOPE')
        role = r'\b(?:objectiv\w*|purpose|intends?|aims?|to (?:replace|assess|develop)|shall be carried out)\b'
    else:
        patterns = (r'PROJECT SCOPE', r'PROJECT COMPONENTS', r'DETAILED SCOPE OF (?:WORK|SERVICES)')
        role = r'\b(?:scope|include[sd]?|design|engineer\w*|assess\w*|modif\w*|replace\w*)\b'
    candidates = []
    for part in [find_clause(items, pattern) for pattern in patterns] + [clause]:
        if not part:
            continue
        _, body, refs = part
        lines = [line.strip() for line in body.splitlines() if not _SOURCE_FURNITURE.match(line.strip())
                 and not _is_heading(line) and not PAGE_LINE.match(line) and line.strip()]
        for sentence in re.split(r'(?<=[.!?])\s+|[▪•\uf0b7]', ' '.join(lines)):
            words = set(re.findall(r'[a-z0-9]{3,}', sentence.casefold()))
            relevance = len(terms & words)
            if (relevance and 30 <= len(sentence) <= 450 and sentence[:1].isupper() and sentence.endswith('.')
                    and re.search(role, sentence, re.I) and not re.search(
                        r'\b(?:transmittal|document control|monthly progress|located.*kilomet|field covers an area|'
                        r'km (?:south|north)|section \d|figure \d)\b|\.{3}', sentence, re.I)):
                candidates.append((relevance, sentence, refs))
    if not candidates:
        return []
    _, text, refs = max(candidates, key=lambda c: c[0])
    return [{'type': 'paragraph', 'text': text, 'citations': refs}]


# --- parts ------------------------------------------------------------------------------------

def _standard_part(part, standard, pool, det, *, quote_requirements=True):
    from proposal_engine.inputs import refuse

    refuse('The stored standard methodology text (taken from an earlier bid)')
    chapters = set(part.get('standard') or [])
    pattern = (det.get('standard_sections') or {}).get(part['key'])
    items = [item for item in standard if item['chapter'] in chapters
             and (not pattern or re.search(pattern, item.get('section') or '-', re.I))]
    blocks, current = [], None
    for item in items:
        section = (item.get('section') or '').rstrip(':')
        if section and section != current:
            blocks.append({'type': 'heading', 'level': 2, 'text': section})
            current = section
        blocks.append({'type': 'paragraph', 'text': item['text'], 'citations': [item['id']]})
    # The tender's own requirements for this part, quoted, so the compliance matrix links them.
    categories = set(part.get('categories') or [])
    requirements = [item for item in pool if quote_requirements and item.get('requirement') and item.get('primary')
                    and categories & set(item.get('categories') or [])][:MAX_QUOTED_REQUIREMENTS]
    if requirements:
        blocks.append({'type': 'heading', 'level': 2, 'text': 'Tender requirements for this part'})
        blocks.append({'type': 'bullets', 'text': 'Rejlers will comply with the following tender requirements (quoted):',
                       'items': [item['text'] for item in requirements], 'citations': [item['id'] for item in requirements]})
    return blocks, {item['id'] for item in items} | {item['id'] for item in requirements}


def _recover_deliverables(documents, disciplines):
    """Read clearly titled lists and explicit FEED dossier commitments within a package."""
    rows, refs, reviewed = [], set(), []
    seen = set()
    for path, items in documents.items():
        lines = [(' '.join(line.split()), item) for item in items for line in normalise(item['text']).splitlines()
                 if line.strip()]
        counts = Counter(line for line, _ in lines)
        for index, (title, item) in enumerate(lines):
            if (not _DELIVERABLE_HEADING.fullmatch(title) or TOC_LINE.search(title)
                    or not (title[:1].isupper() or title[:1].isdigit())):
                continue
            reviewed.append({'source': path, 'location': item['location'], 'heading': title})
            previous = lines[index - 1][0] if index else ''
            level = _depth(title) or (_depth(previous + ' heading') if re.fullmatch(r'\d[\d.]*', previous) else None)
            block = []
            pending_heading = False
            for line, origin in lines[index + 1:]:
                if _DELIVERABLE_HEADING.fullmatch(line) and line[:1].isupper():
                    break
                numbered = re.fullmatch(r'\d+(?:\.\d+)+\.?', line)
                depth = _depth(line + ' heading') if numbered else _depth(line) if _is_heading(line) else None
                if depth is not None and (level is None or depth <= level):
                    break
                if depth is not None and not numbered:
                    block.append(('', origin))
                    continue
                if pending_heading:
                    pending_heading = False
                    block.append(('', origin))
                    continue
                if numbered:
                    pending_heading = True
                    continue
                if counts[line] >= 3 and not _LIST_ONLY.fullmatch(line):
                    continue
                if re.match(r'^(?:Page:|Project No\.:|Document No\.:|Revision:|Date:|ADNOC Classification:)', line, re.I):
                    continue
                block.append((line, origin))
            pending, origins, entries = '', set(), []
            for line, origin in block:
                if _LIST_ONLY.fullmatch(line) or (marker := LIST_MARK.match(line)):
                    if pending.strip():
                        entries.append((pending, origins))
                    pending = ' ' if _LIST_ONLY.fullmatch(line) else line[marker.end():]
                    origins = {origin['id']}
                elif pending and line and not re.match(r'^(?:CONSULTANT|COMPANY|CONTRACTOR)\s+(?:shall|will|must)\b', line):
                    pending += ' ' + line
                    origins.add(origin['id'])
                else:
                    if pending.strip():
                        entries.append((pending, origins))
                    pending, origins = '', set()
            if pending.strip():
                entries.append((pending, origins))
            plain = ' '.join(line for line, _ in block)
            # A register heading can state named outputs before listing discipline details.
            if re.search(r'\ba list of the main FEED deliverables shall be produced\b', plain, re.I):
                entries.append(('Main FEED deliverables list', {item['id']}))
            if re.search(r'\bsoftware files along with FEED dossier documents shall\b', plain, re.I) and re.search(
                    r'\bnative format\b', plain, re.I):
                entries.append(('FEED dossier documents and software files in native format', {item['id']}))
            for entry, origins in entries:
                title_text = entry.strip(' .;')
                if not _named_output(title_text) or title_text in seen:
                    continue
                if re.match(r'^(?:carry out|to evaluate|comply with|perform|verify|provide input to)\b', title_text, re.I):
                    continue
                seen.add(title_text)
                discipline = next((name for name, pattern in disciplines.items()
                                   if re.search(pattern, title_text, re.I)), 'General')
                rows.append([str(len(rows) + 1), title_text, discipline])
                refs.update(origins)
    grouped = {}
    for _, title, discipline in rows:
        grouped.setdefault(discipline, []).append(title)
    grouped_rows = []
    for letter, (discipline, titles) in zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', grouped.items()):
        grouped_rows.append([letter + '.', discipline, ''])
        grouped_rows.extend([str(number), title, ''] for number, title in enumerate(titles, 1))
    return grouped_rows, sorted(refs), reviewed


def _package_parts(part, pool, det, label, *, intelligence=False, deliverable_audit=None, requirements=(),
                   register=None, mapping=None):
    """Scope or deliverables per tender package, quoted from each package's own documents."""
    findings, blocks, cited = [], [], set()
    if register is None:
        from .proposal_package_mapping import governing_packages
        register = governing_packages(pool) if intelligence else package_register(pool)
    if not register:
        return [placeholder('the scope packages; no SOW/TOR folder structure was found in the tender')], set(), [
            finding('WARN', 'TENDER_CLAUSE_NOT_FOUND', f'{label}: the tender has no scope package folders')], []
    clauses = det['package_clauses'] if part['key'] != 'deliverables' else {'Deliverables': det['clauses']['deliverables']}
    packages = []
    # Sections a Tender Bulletin re-issues for one package (TB-03: P14462 section 6.0).
    modifications = bulletin_modifications(pool) if intelligence else {}
    for number, entry in enumerate(register, 1):
        if not entry['items']:
            title = entry['key']
            packages.append({'title': title, 'key': title, 'citations': [], 'items': []})
            blocks.append({'type': 'heading', 'level': 2, 'text': f'SCOPE {number}: {title}'})
            # The package is never dropped: it stays numbered, with a field that blocks publication.
            blocks.append({'type': 'paragraph', 'citations': [], 'source': 'generated',
                           'text': f'[Insert the {"deliverables" if part["key"] == "deliverables" else "scope"} of '
                                   f'{title}: its governing tender document could not be resolved]'})
            if deliverable_audit is not None:
                deliverable_audit[title] = {'status': 'needs_tender_review', 'citations': [],
                                            'document_paths': entry['candidate_paths']}
            findings.append(finding('ERROR', 'PACKAGE_GOVERNING_SOURCE_UNRESOLVED',
                                    f'{entry["key"]}: competing package sources: {", ".join(entry["candidate_paths"])}'))
            continue
        if intelligence:
            title, reference, resolved = _package_title(entry, number)
            if not resolved and part['key'] == 'scope':
                findings.append(finding('ERROR', 'PACKAGE_TITLE_REVIEW_REQUIRED',
                                        f'{title}: the title could not be read from the governing package cover.'))
        else:
            title, reference = _register_title(entry), entry['items'][0]['id']
        packages.append({'title': title, 'key': entry['key'], 'citations': [reference], 'items': entry['items']})
        cited.add(reference)
        display_title = f"{title} ({entry['code']})" if entry.get('resolved_title') else title
        blocks.append({'type': 'heading', 'level': 2, 'text': f'SCOPE {number}: {display_title.upper()}'})
        package_requirements = [row for row in requirements if entry['key'] in row['package_keys']]
        documents = {}
        narrative_used = set()
        package_modifications = modifications.get(entry.get('code') or entry['key'])
        for item in entry['items']:
            if not item.get('requirement'):
                documents.setdefault(item.get('source_path') or item.get('source') or '', []).append(item)
        for heading, pattern in clauses.items():
            notes = ((mapping or {}).get(entry['key']) or {}).get(heading)
            if notes:
                citations = list(dict.fromkeys(ref for note in notes for ref in note['citations']))
                if part['key'] == 'deliverables':
                    rows = _discipline_rows([note['text'] for note in notes], det['disciplines'])
                    blocks.append({'type': 'table', 'text': '', 'columns': ['Sr. No', 'Deliverable Title', 'Remarks'],
                                   'rows': rows, 'citations': citations})
                    deliverable_audit[entry['key']] = {'status': 'source_mapped_review_required', 'citations': citations,
                                                       'document_paths': list(documents)}
                else:
                    blocks.append({'type': 'heading', 'level': 3, 'text': heading})
                    blocks.extend(notes)
                cited.update(citations)
                continue
            clause, source = None, ''
            for source, items in documents.items():
                clause = find_clause(items, pattern)
                if clause:
                    break
            if part['key'] == 'deliverables':
                if clause:
                    rows = deliverable_rows(clause[1], det['disciplines'])
                    if intelligence:
                        rows = _discipline_rows([row[1] for row in rows if row[0].isdigit()
                                                 and _named_output(row[1])], det['disciplines'])
                    if rows:
                        blocks.append({'type': 'table', 'text': '', 'columns': ['Sr. No', 'Deliverable Title', 'Remarks'],
                                       'rows': rows, 'citations': clause[2]})
                        cited |= set(clause[2])
                        if deliverable_audit is not None:
                            deliverable_audit[entry['key']] = {'status': 'listed', 'citations': clause[2]}
                        continue
                if intelligence:
                    rows, citations, reviewed = _recover_deliverables(documents, det['disciplines'])
                    deliverable_audit[entry['key']] = {
                        'status': 'named_outputs_recovered_review_required' if rows else 'needs_tender_review',
                        'citations': citations, 'clauses_reviewed': reviewed, 'document_paths': list(documents),
                    }
                    if rows:
                        blocks.append({'type': 'table', 'text': 'Rejlers will prepare the following documented outputs.',
                                       'columns': ['Sr. No', 'Deliverable Title', 'Remarks'], 'rows': rows,
                                       'citations': citations})
                        cited.update(citations)
                        findings.append(finding('WARN', 'DELIVERABLE_REGISTER_REVIEW',
                                                f'{title}: named tender outputs recovered. Confirm the full discipline lists.'))
                        continue
                    blocks.append(placeholder(f'the deliverables for {title}; confirm the package requirements against its tender sources'))
                    findings.append(finding('ERROR', 'DELIVERABLE_REGISTER_UNRESOLVED',
                                            f'{title}: no reliable deliverable list recovered from the selected package sources.'))
                    continue
                blocks.append(placeholder(f'the deliverables of scope {number}; no deliverables clause was found'))
                findings.append(finding('WARN', 'TENDER_CLAUSE_NOT_FOUND',
                                        f'{label} – scope {number}: no deliverables clause in the package documents'))
                continue
            blocks.append({'type': 'heading', 'level': 3, 'text': heading})
            if intelligence and heading == 'Project scope':
                from .proposal_commitments import engineering_responses

                eligible = [r for r in package_requirements
                            if (r.get('source_path') in documents or
                                (not r.get('source_path') and r['package_keys'] == [entry['key']]))
                            and not re.search(r'\b(?:monthly progress|transmittal|document control)\b',
                                              r['requirement_text'], re.I)]
                # The package's own scope clause, as the TOR states it (not summarised or reworded). Only a
                # package without a scope clause falls back to responses built from its requirements.
                response = _clause_narrative(entry['items'], heading, narrative_used, package_modifications)
                if not response:
                    response = (_package_context(entry['items'], title, heading, clause)
                                + engineering_responses(eligible, 12, group_by_subject=False))
            elif intelligence:
                response = (_clause_narrative(entry['items'], heading, narrative_used, package_modifications)
                            or _package_context(entry['items'], title, heading, clause))
            else:
                response = quote_clause(clause, source) if clause else []
            if response:
                blocks.extend(response)
                cited.update(ref for block in response for ref in block['citations'])
            elif intelligence:
                # Keep the review finding even when there is no safe company-facing prose.
                findings.append(finding('ERROR', 'PACKAGE_NARRATIVE_REVIEW_REQUIRED',
                                        f'{title}: confirm the {heading.lower()} against the governing package sources.'))
            else:
                blocks.append(placeholder(f'{heading.lower()} of scope {number}; the tender has no such clause'))
                findings.append(finding('WARN', 'TENDER_CLAUSE_NOT_FOUND',
                                        f'{label} – scope {number}: no "{heading}" clause in the package documents'))
    return blocks, cited, findings, packages


def deliverable_rows(text, disciplines):
    """Deliverables of a clause as register rows, grouped by discipline in tender order."""
    items = []
    for raw in text.splitlines():
        line = ' '.join(raw.split())
        cleaned = LIST_MARK.sub('', line).strip(' .;')
        if LIST_MARK.match(line) and 4 <= len(cleaned) <= 200 and not cleaned.endswith(':'):
            items.append(cleaned)
        elif items and line and not line[:1].isupper() and len(items[-1]) < 200:
            items[-1] = f'{items[-1]} {line}'.strip(' .;')
    if not items:
        # A deliverables table: one title per line, no list markers.
        items = [' '.join(raw.split()).strip(' .;') for raw in text.splitlines()]
        items = [item for item in items if 4 <= len(item) <= 120 and item[:1].isupper() and not item.endswith(':')
                 and not re.match(r'^(?:sr\.?|s\.?\s?no|no\.|item|deliverables?|description|remarks?)\b', item, re.I)
                 and not re.search(r'\b(?:shall|will|should|must)\b', item, re.I)]
    return _discipline_rows(items[:MAX_DELIVERABLES], disciplines)


def _named_output(text):
    return (_DELIVERABLE_NAME.search(text) and len(text.split()) <= 18
            and not re.search(r'\b(?:shall|currently|ability|is a|will|workflow)\b', text, re.I))


def _discipline_rows(items, disciplines):
    groups = {}
    for item in dict.fromkeys(items):
        name = next((discipline for discipline, pattern in disciplines.items() if re.search(pattern, item, re.I)),
                    'General')
        groups.setdefault(name, []).append(item)
    order = list(disciplines) + ['General']
    rows = []
    for letter, name in zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', [n for n in order if n in groups]):
        rows.append([f'{letter}.', name, ''])
        rows += [[str(index), item, ''] for index, item in enumerate(groups[name], 1)]
    return rows


# --- bid inputs the tender does not contain (V23 review) -------------------------------------
# Structured responses whose values only the bid team can supply. Every open value is an
# "[Insert ...]" field: the review shows it and publication stays blocked (UNRESOLVED_PROPOSAL_FIELD)
# until a reviewer completes it. No historical nominee, subcontractor or date is reused.

KEY_PERSONNEL_ROLES = (
    'Project Manager', 'Engineering / Study Manager', 'Project Controls Lead', 'Process Lead', 'Mechanical Lead',
    'Piping Lead', 'Electrical Lead', 'Instrumentation and Control Lead', 'Civil and Structural Lead',
    'HSE / Technical Safety Lead', 'Document Controller')
# Six columns fit the portrait page (eight wrapped mid-word in Rev 27: "Nam e", "Qualificati ons").
KEY_PERSONNEL_COLUMNS = ['Proposed role', 'Name', 'Qualifications', 'Experience (total / ADNOC / similar)',
                         'Location and availability', 'CV reference']
SCHEDULE_ITEMS = (
    'Kick-off meeting and mobilisation', 'Site visits and existing-data verification',
    'Work-package engineering phases (per scope)', 'Internal discipline checks and inter-discipline reviews',
    'COMPANY review periods and comment incorporation', 'HAZID / HAZOP and other workshops, where applicable',
    'Final study / FEED dossiers and EPC tender packages', 'Close-out')
# A drafting tender (as-built drafting, by the tender's own title, any client): the company's
# call-off drafting workflow; no study, FEED, EPC or HAZID/HAZOP rows. Review periods are the tender's.
CALL_OFF_SCHEDULE_ITEMS = (
    'Call-off / release order received and kick-off', 'Redline validation and existing-data review',
    'Site verification, where required', 'Drafting / CAD conversion / modelling',
    'Two-stage internal check', 'First issue to COMPANY', 'COMPANY review and comment incorporation',
    'As-built issue and drawing index update')
DRAFTING_WORK = re.compile(r'\bas[\s-]?built\b|\bdrafting\b', re.I)


def _drafting_tender(facts):
    facts = facts or {}
    return bool(DRAFTING_WORK.search(f"{facts.get('tender_title') or ''} {facts.get('rft_title') or ''}"))


def _client_neutral(text, facts):
    """Standard company text never names another client: any configured client other than this
    tender's reads COMPANY."""
    from proposal_engine.authored import other_client_names

    others = other_client_names(facts or {})
    if not others:
        return text
    return re.sub(r'(?:' + others.pattern + r')(?:\s*/\s*COMPANY\b)?', 'COMPANY', text, flags=re.I)


def _generated(text, citations=()):
    return {'type': 'paragraph', 'text': text, 'citations': list(citations), 'source': 'generated'}


def bid_input_part(part, pool, facts):
    """(blocks, cited, findings) for parts answered by bid-team inputs, or None for other parts."""
    key, label = part['key'], part['heading']
    open_input = finding('WARN', 'BID_INPUT_REQUIRED', f'{label}: complete the [Insert ...] fields before publication.')
    if key == 'key_personnel':
        rows = [[role, '[Insert name]', '[Insert qualifications]', '[Insert years total / ADNOC / similar projects]',
                 '[Insert location and availability]', '[Insert CV reference]']
                for role in KEY_PERSONNEL_ROLES]
        return ([_generated('Rejlers proposes the following key personnel for this assignment. The CV of each '
                            'nominee is enclosed with this section.'),
                 {'type': 'table', 'columns': KEY_PERSONNEL_COLUMNS, 'rows': rows, 'citations': [], 'source': 'generated'}],
                set(), [open_input])
    if key == 'subcontractors':
        return ([{'type': 'paragraph', 'citations': [], 'source': 'generated',
                  'text': '[Insert the proposed subcontractors with name, scope and ADNOC approval status, or confirm '
                          'that no subcontractors are proposed and that specialist services (for example HAZID/HAZOP '
                          'chairpersons, surveys, geotechnical investigation, underground services detection, '
                          'specialist studies and OEM support) will be nominated subject to ADNOC approval]'}],
                set(), [open_input])
    if key == 'experience_reference':
        return ([_generated("Rejlers' relevant previous experience is enclosed at the end of this section: the FEED "
                            'experience list and the Middle East reference list.')], set(), [])
    if key == 'schedule':
        from proposal_engine.quality import duration_months

        blocks, cited = [], set()
        completion = (facts or {}).get('completion_period')
        if duration_months(completion):
            citations = _fact_citations(pool, completion)
            cited.update(citations)
            blocks.append(_generated(f'The tender requires completion of the work within {completion}.', citations))
        else:
            # A package's own duration never stands in for the overall one.
            blocks.append(_generated('[Insert the overall duration the tender sets for all work packages]'))
        planning = [item for item in pool if item.get('kind') == 'planning']
        findings_ = [open_input]
        if planning:
            planned = re.search(r'Planned duration:\s*([\d.]+)\s*months', planning[0]['text'])
            governing = duration_months(completion)
            if not planned or not governing or duration_months(planned[0]) != governing:
                # A Planning baseline set up from a superseded duration (Rev 26: 4.0082 months) is not the bid's.
                findings_.append(finding('ERROR', 'PLANNING_DURATION_MISMATCH',
                                         f'{label}: the connected Planning project plans {planned[1] if planned else "an unconfirmed number of"} months; '
                                         f'the governing tender duration is {completion}. Update the Planning baseline.'))
            else:
                cited.add(planning[0]['id'])
                blocks.append({'type': 'paragraph', 'text': planning[0]['text'], 'citations': [planning[0]['id']]})
        items = CALL_OFF_SCHEDULE_ITEMS if _drafting_tender(facts) else SCHEDULE_ITEMS
        blocks.append(_generated('Rejlers will issue a Level 2 / Level 3 work schedule in Primavera P6, resource '
                                 'loaded per work package, covering the following activities and milestones:'))
        blocks.append({'type': 'table', 'columns': ['Activity / milestone', 'Planned start', 'Planned finish'],
                       'rows': [[item, '[Insert date]', '[Insert date]'] for item in items],
                       'citations': [], 'source': 'generated'})
        return blocks, cited, findings_
    if part.get('rft_row'):
        return applicability_part(part, pool, facts)
    return None


_NOT_APPLICABLE = re.compile(r'^(?:n/?a|not applicable)\.?$', re.I)


def applicability_part(part, pool, facts):
    """An RFT outline section answered from its own row: the requirement, its applicability basis
    and Rejlers' position. A position the sources do not state is an "[Insert …]" field."""
    row = part['rft_row']
    rft = (f"{(facts or {}).get('rft_kind') or 'RFT'} {facts['rft_number']}" if (facts or {}).get('rft_number')
           else 'the tender')
    number, title = row['number'], row['title']
    instruction, applicability = row.get('instructions') or '', row.get('applicability') or ''
    citations = _fact_citations(pool, instruction if len(instruction) > 12 else row.get('source_title') or title)
    # The tender's own table name; else its technical bid structure (no fixed appendix number).
    where = (f"Item {number} of the {row['outline_name']} of {rft}" if row.get('outline_name')
             else f'Section {number} of the technical bid structure of {rft}')
    if _NOT_APPLICABLE.match(instruction):
        basis = f' ("{applicability}")' if applicability else ''
        blocks = [_generated(f'Not applicable. Basis: {where} marks this section{basis} as "{instruction}" for this '
                             f'tender. Rejlers therefore submits no {title}.', citations)]
        return blocks, set(citations), []
    blocks = [_generated(f'{where} requires the following' + (f' ({applicability.lower()})' if applicability else '')
                         + f': "{instruction}"', citations)]
    if row.get('position'):
        position = row['position']
    elif applicability:
        position = (f"[Insert Rejlers' position on {title}: the details and supporting documents the RFT requires, "
                    f'or the statement that this section does not apply to Rejlers and the basis]')
    else:
        position = f"[Insert Rejlers' response to {title}, or the statement that there is none]"
    blocks.append(_generated(position))
    return blocks, set(citations), [finding('WARN', 'BID_INPUT_REQUIRED',
                                            f'{title}: complete the [Insert ...] field before publication.')]


def _clause_part(part, pool, det, label, *, company_style=False, facts=None):
    if company_style:
        answered = bid_input_part(part, pool, facts)
        if answered is not None:
            return answered
    pattern = (det.get('clauses') or {}).get(part['key'])
    if pattern:
        for source, items in _primary_documents(pool):
            clause = find_clause(items, pattern)
            if clause:
                if company_style:
                    blocks = _project_context(clause)
                    if blocks:
                        return blocks, set(clause[2]), []
                    continue
                return quote_clause(clause, source), set(clause[2]), []
    planning = [item for item in pool if item.get('kind') == 'planning']
    if part['key'] == 'schedule' and planning:   # older (non RFT-driven) configurations
        return ([{'type': 'paragraph', 'text': planning[0]['text'], 'citations': [planning[0]['id']]}],
                {planning[0]['id']}, [])
    return [placeholder(f'the {label.lower()} part; the tender has no matching clause')], set(), [
        finding('WARN', 'TENDER_CLAUSE_NOT_FOUND', f'{label}: no matching tender clause was found')]


def draft_part_deterministic(part, pool, standard, facts, config):
    """Draft one part without AI. Returns {'blocks', 'cited', 'findings'} like draft_part."""
    det = config.get('deterministic') or {}
    label = part['heading']
    findings = [finding('INFO', 'DRAFTED_WITHOUT_AI', f'{label}: drafted from company and tender sources (no AI).')]
    if config.get('rft_driven') and part['key'] in {'introduction', 'objective'}:
        blocks, cited, extra = _company_narrative(part, pool, facts)
    elif part.get('mode') == 'packages':
        audit = facts.setdefault('_deliverable_audit', {}) if config.get('rft_driven') and part['key'] == 'deliverables' else None
        blocks, cited, extra, packages = _package_parts(part, pool, det, label, intelligence=bool(config.get('rft_driven')),
                                                       deliverable_audit=audit, requirements=facts.get('_requirements', ()),
                                                       register=facts.get('_governing_packages'), mapping=facts.get('_package_mapping'))
        if packages:
            facts.setdefault('_scope_packages', ({'status': 'completed', 'register': True}, packages))
    elif part.get('standard'):
        blocks, cited = _standard_part(part, standard, pool, det, quote_requirements=not config.get('rft_driven'))
        if config.get('submission_form'):
            for block in blocks:
                if block.get('type') == 'paragraph':
                    block['text'] = _client_neutral(block['text'], facts)
        extra = [] if blocks else [finding('WARN', 'TENDER_CLAUSE_NOT_FOUND', f'{label}: no approved standard text')]
        if not blocks:
            blocks = [placeholder(label.lower())]
    else:
        blocks, cited, extra = _clause_part(part, pool, det, label, company_style=bool(config.get('rft_driven')), facts=facts)
    findings += extra
    findings.append(finding('WARN', 'EDITORIAL_REVIEW_REQUIRED',
                            f'{label}: verify the drafted response against the governing tender before submission.'))
    return {'blocks': blocks, 'cited': cited, 'findings': findings}
