"""Tender outline for the kick-off meeting (no AI): the scope documents' own numbered sections.

Read from the page text the proposal's tender analysis already holds (summary 'read_sources'). A
document is read whole when only general or scope parts surround its scope part, otherwise only on
its scope pages (contract terms, forms and client procedures stay out). Page headers and contents
pages are left out. Numbered headings are found with the opportunity analysis' heading reader and
kept only when they follow the document's numbering, so numbered list items are not taken for
sections. Each section keeps its sentences and list items with their page, and is tagged by what
its heading says; the kick-off builders read those tags, never a tender-specific rule.
"""
from __future__ import annotations

import re
from collections import Counter

from .evidence.tender_facts import SECTION_NUMBER, _section_heading

MAX_SECTIONS = 600
MAX_UNITS = 120
MAX_UNIT = 600
SENTENCE_ROOM = 420   # room for one long tender sentence, so it is not cut mid-sentence
_PAGE = re.compile(r'^\s*page\s+(\d{1,4})\b', re.I)
_COUNTER = re.compile(r'^(?:page\s*:?\s*)?\d{1,4}\s*(?:of|/)\s*\d{1,4}$', re.I)
_LEADER_LINE = re.compile(r'(?:\.{4,}|…{2,})\s*\d*\s*$')
_BULLET = re.compile(r'^[▪•·●○◦■□➢►✓\-–*o]$')
_BULLET_LEAD = re.compile(r'^[▪•·●○◦■□➢►✓\-–*]\s*(?=\S)')
_ITEM_CODE = re.compile(r'^(?:[A-Z]{1,2}\d{1,2}|\d{1,2}[.)]?|[a-z][.)]|\((?:[a-z]|[ivx]{1,4}|\d{1,2})\)|[ivx]{1,4}[.)])$')
_CODE_LEAD = re.compile(r'^[A-Z]{1,2}\d{1,2}[.)]?\s+(?=[A-Z])')
_CLAUSE_LEAD = re.compile(r'^\d{1,2}(?:\.\d{1,2}){1,3}\.?(?:\s+(?=[A-Z(])|$)')
_SENTENCE_END = re.compile(r'(?<=[a-z0-9)%\]][.!?])\s+(?=[A-Z(“"])')
_HEADING_VERB = re.compile(r'\b(?:shall|will|must|should)\b', re.I)

# What a heading is about. A section may have several topics; EXCLUDED ones give no kick-off content.
EXCLUDED = re.compile(r'definition|abbreviation|acronym|\breferences?\b|order of precedence|units? of measure|'
                      r'climat|payment|invoice|terms and conditions|conditions of contract|guarantee|warrant|'
                      r'liabilit|insurance|confidential|\battachments?\b|\bappendi|table of contents|exclusion|'
                      r'contract release|contract administration|representative|performance evaluation', re.I)
TOPICS = {
    'introduction': re.compile(r'\bintroduction\b|\boverview\b|\bproject description\b|\bgeneral description\b|'
                               r'^general$', re.I),
    'objectives': re.compile(r'\bobjectives?\b|\bpurpose\b|\bgoals?\b', re.I),
    'background': re.compile(r'\bbackground\b|\bexisting\b|\bhistory\b', re.I),
    'facilities': re.compile(r'facilit|\bplants?\b|\bsites?\b(?!\s*visit)|\bassets?\b|\blocations?\b|\bclusters?\b|'
                             r'\bcomplex\b|\bterminals?\b', re.I),
    'scope': re.compile(r'\bscope\b', re.I),
    'packages': re.compile(r'\b(?:work\s*)?packages?\b|\blots?\s+[A-Z0-9]|\bscope parts?\b|\bpart\s*\d', re.I),
    'approach': re.compile(r'methodolog|\bexecution\b|\bapproach\b|engineering services|\bdetail(?:ed)? engineering\b|'
                           r'technical verification|site (?:visit|survey)|data collection|provision of services|'
                           r'\bwork ?flow\b|procurement support|\bstudies\b|\bworkshops?\b', re.I),
    'review': re.compile(r'\breviews?\b|\bapprovals?\b|acceptance criteria|quality assurance|quality control|'
                         r'\bqa\s*/?\s*qc\b', re.I),
    'deliverables': re.compile(r'deliverables?|documentation|submittals?|drawing types', re.I),
    'software': re.compile(r'software|smart ?(?:plant|system)|modell?ing requirements|\bhardware\b', re.I),
    'design_basis': re.compile(r'design life|basis of design|design basis|design criteria|design conditions|'
                               r'codes? and standards', re.I),
    'schedule': re.compile(r'schedule|duration|milestones?|completion|time ?line|programme', re.I),
    'manpower': re.compile(r'\bteam\b|personnel|manpower|resources|staff|organi[sz]ation|job description|'
                           r'candidates', re.I),
}
# Engineering disciplines named by a section heading (their sub-sections are its activities).
DISCIPLINES = (
    ('Process', re.compile(r'\bprocess\b(?!\s*safety)', re.I)),
    ('Piping', re.compile(r'\bpiping\b', re.I)),
    ('Pipeline', re.compile(r'\bpipelines?\b', re.I)),
    ('Materials & Corrosion', re.compile(r'\bcorrosion\b|\bcathodic\b|\bmaterials? (?:selection|engineering)\b', re.I)),
    ('Mechanical', re.compile(r'\bmechanical\b|\brotating equipment\b|\bstatic equipment\b|\bhvac\b', re.I)),
    ('Electrical', re.compile(r'\belectrical\b|\bpower system', re.I)),
    ('Instrumentation & Control', re.compile(r'\binstrument|\bcontrol systems?\b|\bi\s*&\s*c\b|\bscada\b|\bdcs\b',
                                             re.I)),
    ('Telecommunication', re.compile(r'\btelecom', re.I)),
    ('Civil & Structural', re.compile(r'\bcivil\b|\bstructur|\bgeotechnical\b|\btopograph', re.I)),
    ('Technical Safety', re.compile(r'\btechnical safety\b|\bloss prevention\b|\bprocess safety\b|\bfire (?:and|&) gas\b',
                                    re.I)),
    ('Architectural', re.compile(r'\barchitectur', re.I)),
)
NOT_DISCIPLINE = re.compile(r'\bexisting\b|\bdescription\b|\bbackground\b|deliverables?', re.I)


def _text(value):
    return ' '.join(str(value or '').split())


def _page_number(location):
    match = _PAGE.match(str(location or ''))
    return int(match.group(1)) if match else None


def scope_pages(analysis):
    """{source name: None (whole document) | [(first, last) page ranges]} of the scope documents."""
    by_source = {}
    for part in (analysis or {}).get('parts') or []:
        source = str(part.get('source') or '')
        if source:
            by_source.setdefault(source, []).append(part)
    result = {}
    for source, parts in by_source.items():
        scope = [part for part in parts if part.get('role') == 'scope']
        if not scope:
            continue
        if all(part.get('role') in ('general', 'scope') for part in parts):
            result[source] = None
        else:
            result[source] = [(int(part.get('from') or 0), int(part.get('to') or 0)) for part in scope]
    return result


def _same_source(name, source):
    return bool(name and source) and (name == source or name.endswith(source) or source.endswith(name))


def _pages(read_source, ranges):
    """[(page, [lines])] of one document, limited to the ranges; a new range is marked (page, None) first."""
    pages = {}
    for chunk in read_source.get('chunks') or []:
        if not isinstance(chunk, dict):
            continue
        page = _page_number(chunk.get('location'))
        if page is None:
            continue
        lines = [_text(line) for line in str(chunk.get('text') or '').splitlines()]
        pages.setdefault(page, []).extend(line for line in lines if line)
    numbers = sorted(pages)
    if ranges is None:
        return [(number, pages[number]) for number in numbers], [numbers[0]] if numbers else []
    kept, starts = [], []
    for first, last in sorted(ranges):
        inside = [number for number in numbers if first <= number <= last]
        if inside:
            starts.append(inside[0])
            kept.extend((number, pages[number]) for number in inside)
    return kept, starts


def _furniture(pages):
    """Lines repeated on many pages: the page header and footer."""
    counts = Counter()
    for _, lines in pages:
        counts.update(set(lines))
    limit = max(3, 0.4 * len(pages))
    # Bullet glyphs and letter markers repeat on most pages too; they are structure, not a header.
    # (A repeated number may be a header; a section number that opens a page is kept by _strip.)
    return {line for line, count in counts.items() if count >= limit
            and not (_BULLET.match(line) or re.fullmatch(r'\(?[a-z]\)|[a-z]\.', line))}


def _strip(lines, furniture):
    def furniture_line(index):
        return lines[index] in furniture or bool(_COUNTER.match(lines[index]))

    start = 0
    while start < len(lines) and furniture_line(start):
        # A bare section number before a title begins the body (the '1' of '1 INTRODUCTION').
        if SECTION_NUMBER.fullmatch(lines[start]) and start + 1 < len(lines) and not furniture_line(start + 1):
            break
        start += 1
    end = len(lines)
    while end > start and furniture_line(end - 1):
        end -= 1
    return lines[start:end]


def _contents_page(lines):
    return sum(1 for line in lines if _LEADER_LINE.search(line)) >= 3


_CODED_TITLE = re.compile(r'[A-Z][^\n!?;]{2,90}')
_HEADING_LINE = re.compile(r'(' + SECTION_NUMBER.pattern + r')\s+(.+)')
_SENTENCE_OPENER = re.compile(r'(?:if|when|whenever|where|whereas|unless|any|each|all|no|such|this|these|'
                              r'those|it|they|in case|in the event)\b', re.I)
MAX_STEP = 3
LIST_LINES = 12


def _heading(lines, index):
    """'6.1 Title' for a numbered heading; also titles that carry a code ('Package-2A: Scope of Work').
    A title that opens like a sentence ('If any ...') is a clause, not a heading."""
    found = _section_heading(lines, index)
    if not found:
        line = lines[index]
        if _LEADER_LINE.search(line):
            return ''
        match = _HEADING_LINE.fullmatch(line)
        if match:
            number, title = match[1], match[2]
        elif SECTION_NUMBER.fullmatch(line) and index + 1 < len(lines):
            number, title = line, lines[index + 1]
        else:
            return ''
        title = title.strip().rstrip(':').strip()
        if (not _CODED_TITLE.fullmatch(title) or title.endswith(('.', ',')) or len(title.split()) > 12
                or not re.search(r'[A-Za-z]{3}', title.split()[0])):
            return ''
        found = f"{number.rstrip('.)')} {title}"
    return '' if _SENTENCE_OPENER.match(found.partition(' ')[2]) else found


_CLAUSE = re.compile(r'(\d{1,2}(?:\.\d{1,2}){1,3})\.?(?:\s+(.+))?')


def _clause(lines, index):
    """'6.1' when a line starts a numbered clause ('6.1 The CONTRACTOR shall ...'), else ''."""
    match = _CLAUSE.fullmatch(lines[index])
    if not match:
        return ''
    text = match[2] or (lines[index + 1] if index + 1 < len(lines) else '')
    return match[1] if re.match(r'[A-Z(]', text or '') and len(text.split()) >= 4 else ''


def _parts(number):
    return tuple(int(value) for value in re.findall(r'\d+', number))


def _follows(previous, following):
    """True when a heading number can come next in a document's numbering (2.3 -> 2.4, 2.3.1, 3 ...)."""
    if len(following) == len(previous) + 1 and following[:-1] == previous:
        return following[-1] <= MAX_STEP
    depth = len(following)
    if depth > len(previous):
        return False
    return following[:-1] == previous[:depth - 1] and previous[depth - 1] < following[-1] <= previous[depth - 1] + MAX_STEP


def _numbered(candidates):
    """The longest run of candidate headings that follows one numbering; list items drop out.

    candidates: [(position, parts, marked, heading, listed)] in reading order; marked when a
    top-level number is written '3.' or '3)', heading False for a numbered clause, listed when the
    document's contents page names the title. A document writes its top-level headings one way, so
    the run uses one style only (lists written the other way drop out). Returns the kept positions."""
    runs = [_chain([(position, parts, heading, listed) for position, parts, marked, heading, listed in candidates
                    if len(parts) > 1 or marked == style]) for style in (False, True)]
    return max(runs, key=lambda run: run[0])[1]


def _weight(candidates, index):
    """Numbers a few lines apart (table rows, list items) weigh less than spaced-out sections; a
    title the contents page lists weighs most."""
    position, parts, heading, listed = candidates[index]
    if not heading:
        return 10
    if listed:
        return 30
    for other_position, other, other_heading, _ in candidates[max(0, index - 6):index + 7]:
        if (other_heading and other_position != position and abs(other_position - position) <= LIST_LINES
                and len(other) == len(parts) and other[:-1] == parts[:-1] and abs(other[-1] - parts[-1]) == 1):
            return 6
    return 10


def _title_key(text):
    return ' '.join(re.findall(r'[a-z0-9]+', str(text or '').lower()))


def _contents_titles(lines):
    """Titles a contents page lists ('3 PROVISION OF SERVICES ...... 3' -> 'provision of services')."""
    titles = set()
    for line in lines:
        if _LEADER_LINE.search(line):
            title = re.sub(r'^\s*' + SECTION_NUMBER.pattern + r'\s+', '', _LEADER_LINE.split(line)[0])
            if _title_key(title):
                titles.add(_title_key(title))
    return titles


def _chain(candidates):
    """(score, kept positions) of the best-scoring run that follows one numbering."""
    count = len(candidates)
    if not count:
        return 0, set()
    weights = [_weight(candidates, index) for index in range(count)]
    best, back = list(weights), [-1] * count
    for later in range(count):
        parts = candidates[later][1]
        for earlier in range(max(0, later - 400), later):
            score = best[earlier] + weights[later]
            # On a tie the nearer candidate wins: a heading sits just before its first clause.
            if score >= best[later] and back[later] != earlier and _follows(candidates[earlier][1], parts):
                best[later], back[later] = score, earlier
    end = max(range(count), key=lambda index: best[index])
    score, kept = best[end], set()
    while end >= 0:
        kept.add(candidates[end][0])
        end = back[end]
    return score, kept


_LIST_INTRO_END = re.compile(r'\b(?:following|below|as follows|include|includes|including|are)\b[^.]{0,40}:$', re.I)


def _units(lines):
    """Sentences and list items of a section body: [(text, page, kind)]."""
    units, buffer, page, kind = [], [], None, 'sentence'

    def flush():
        nonlocal buffer
        text = _text(' '.join(buffer))
        if text:
            if kind == 'item':
                units.append((text.rstrip(' ;,')[:MAX_UNIT], page, 'item'))
            else:
                units.extend((sentence[:MAX_UNIT], page, 'sentence') for sentence in _SENTENCE_END.split(text)
                             if sentence.strip())
        buffer = []

    for text, line_page in lines:
        clause = _CLAUSE_LEAD.match(text)
        if clause:
            # A numbered clause starts a new paragraph; its number is not part of the text.
            flush()
            kind, page = 'sentence', line_page
            text = text[clause.end():]
            if not text:
                continue
        if _BULLET.match(text) or _ITEM_CODE.match(text):
            flush()
            kind, page = 'item', line_page
            continue
        lead = _BULLET_LEAD.match(text) or _CODE_LEAD.match(text)
        if lead:
            flush()
            kind, page = 'item', line_page
            buffer.append(text[lead.end():])
            continue
        if not buffer:
            page = line_page
        buffer.append(text)
        # A finished sentence ends a list item: the text after it is the section's prose again.
        if kind == 'item' and re.search(r'[.;]$', text) and len(' '.join(buffer).split()) > 3:
            flush()
            kind = 'sentence'
        elif kind == 'sentence' and _LIST_INTRO_END.search(text):
            flush()   # '… the following packages:' opens a list; its first line is a unit of its own
    flush()
    return units[:MAX_UNITS]


def _topics(title):
    if EXCLUDED.search(title):
        return {'excluded'}
    return {key for key, pattern in TOPICS.items() if pattern.search(title)}


def discipline_of(text):
    """The engineering discipline a heading or deliverable names ('' when none)."""
    for name, pattern in DISCIPLINES:
        if pattern.search(text or ''):
            return name
    return ''


def _candidates(pages, starts, furniture):
    """Body lines [(text, page)] in reading order, numbered candidates {position: [number, title,
    lines used, parts, marked, listed]} (number None for a clause), and the line positions where
    scope ranges start, closed by the end position."""
    lines, candidates, segments, listed = [], {}, [], set()
    for page, raw in pages:
        if page in starts:
            segments.append(len(lines))
        kept = _strip(raw, furniture)
        if _contents_page(kept):
            listed |= _contents_titles(kept)
            continue
        for index, line in enumerate(kept):
            heading = _heading(kept, index)
            number, _, title = heading.partition(' ')
            parts = _parts(number) if heading else ()
            if (parts and len(parts) <= 4 and not _HEADING_VERB.search(title)
                    and title.strip() not in furniture and not _COUNTER.match(title.strip())):
                split = bool(SECTION_NUMBER.fullmatch(line))
                marked = line.split()[0].endswith(('.', ')'))
                candidates[len(lines)] = [number, title, 2 if split else 1, parts, marked, _title_key(title)]
            elif _clause(kept, index):
                # A numbered clause shows the numbering but is body text, not a section.
                candidates[len(lines)] = [None, None, 0, _parts(_clause(kept, index)), False, '']
            elif (line in furniture or _COUNTER.match(line)) and not SECTION_NUMBER.fullmatch(line):
                continue   # a page header or footer inside the page text
            lines.append((line, page))
    for candidate in candidates.values():
        candidate[5] = bool(candidate[5]) and candidate[5] in listed
    return lines, candidates, sorted(set(segments) | {0}) + [len(lines)]


def _document_outline(source_name, pages, starts):
    # Each scope range (often its own appendix) has its own page header.
    groups = []
    for page, lines in pages:
        if page in starts or not groups:
            groups.append([])
        groups[-1].append((page, lines))
    furniture = set().union(*(_furniture(group) for group in groups))
    lines, candidates, segments = _candidates(pages, starts, furniture)
    headings = set()
    for first, last in zip(segments, segments[1:]):
        # Each scope range follows its own numbering.
        headings |= _numbered([(position, candidates[position][3], candidates[position][4],
                                bool(candidates[position][0]), candidates[position][5])
                               for position in sorted(candidates) if first <= position < last])

    sections, current, body = [], None, []

    def close():
        if current is not None:
            current['units'] = [{'text': text, 'page': page, 'kind': kind} for text, page, kind in _units(body)]
            current['end_page'] = body[-1][1] if body else current['page']
            sections.append(current)

    boundaries = set(segments[1:-1])
    position = 0
    while position < len(lines):
        line, page = lines[position]
        if position in boundaries:
            close()
            current = None
        if position in headings and candidates[position][0]:
            number, title, used = candidates[position][:3]
            close()
            current = {'number': number, 'title': _text(title).rstrip(' :-–'), 'source_file': source_name,
                       'page': page, 'depth': number.count('.') + 1}
            body = []
            position += used
            if len(sections) >= MAX_SECTIONS:
                break
            continue
        if current is not None:
            body.append((line, page))
        position += 1
    close()
    return sections


def build_outline(summary):
    """The scope documents' sections in reading order:
    [{'number', 'title', 'depth', 'source_file', 'page', 'end_page', 'path', 'topics', 'units'}]."""
    analysis = (summary or {}).get('analysis') or {}
    documents = scope_pages(analysis)
    outline = []
    for read_source in (summary or {}).get('read_sources') or []:
        name = str(read_source.get('source_name') or read_source.get('source_path') or '')
        match = next((source for source in documents if _same_source(name, source)), None)
        if match is None:
            continue
        pages, starts = _pages(read_source, documents[match])
        if not pages:
            continue
        sections = _document_outline(name, pages, starts)
        stack = []
        for section in sections:
            while stack and stack[-1]['depth'] >= section['depth']:
                stack.pop()
            section['path'] = [entry['title'] for entry in stack] + [section['title']]
            section['topics'] = sorted(_topics(section['title']))
            section['parent_topics'] = sorted({topic for entry in stack for topic in _topics(entry['title'])})
            for entry in stack:
                entry['end_page'] = max(entry['end_page'], section['end_page'])
            stack.append(section)
        outline.extend(sections)
    return outline[:MAX_SECTIONS]


# --- readers: kick-off content from the outline ---------------------------------------------
# Each returns [(text, source file, page)] taken from the tender's own words. Nothing is made up:
# a reader with nothing to read returns [] and the agenda says the item was not found.

MAX_PACKAGES = 18
MAX_ACTIVITY_LINE = 110
_REFER = re.compile(r'^(?:refer|see|as per)\b', re.I)
# A sentence that states something (an equipment list ending in a full stop does not).
_STATES = re.compile(r'\b(?:is|are|was|were|will|shall|should|intends?|includes?|including|consists?|operates?|'
                     r'comprises?|presents?|requires?|has|have|aims?|stipulates?|provides?|covers?|conduct|perform|'
                     r'prepare|carry out|carried out)\b', re.I)
STATES = _STATES
_LIST_INTRO = re.compile(r'\b(?:below|following|as follows)\s*:', re.I)   # '… are listed below: A; B …'
_SELF_REFERENCE = re.compile(r'(?:this|the following) (?:section|chapter|clause)\b', re.I)
_AIM = re.compile(r'\b(?:intends?|intention|intent|aims?|objectives?|purpose|in order to|goals?)\b', re.I)
_FACILITY_WORDS = re.compile(r'\bfacilit|\bplants?\b|\bterminals?\b|\brefiner', re.I)
# 'Package-2A', 'PACKAGE A –', 'Part 1 (…)', 'Lot 3'; a letter code is a capital set apart ('Packages' is not 'S').
_PACKAGE = re.compile(r'^(?:work\s+)?(package|lot|part|scope\s+part)(?:\s*[-–]?\s*(\d{1,2}[A-Z]?(?:\.\d{1,2})?)'
                      r'|\s*[-–]\s*((?-i:[A-Z]))|\s+((?-i:[A-Z])))(?![\w.])(.*)$', re.I)


def _package(title):
    """(label, code, rest) of a package heading, or None."""
    match = _PACKAGE.match(title or '')
    if not match:
        return None
    return match[1], (match[2] or match[3] or match[4]).upper(), match[5]
_GENERIC = re.compile(r'^(?:general|scope(?: of work)?|detail(?:ed)? engineering|reference documents?(?: (?:&|and) '
                      r'drawings)?|documents? (?:&|and) drawings|minimum deliverables?(?: list)?|scope split.*|'
                      r'introduction|overview)$', re.I)
ROLE_WORDS = re.compile(r'personnel|staff|engineer|designer|draftsm|drafter|manpower|resources?|team|candidate|\bcvs?\b|'
                   r'experience|\byears\b|lead|manager|specialist|consultant|chairman|facilitator|scribe|auditor|'
                   r'inspector|supervisor|man-?hours', re.I)
_DURATION = re.compile(r'\b\d{1,3}\)?\s*(?:working\s+|calendar\s+)?(?:days?|weeks?|months?|years?)\b', re.I)
DURATION = _DURATION
_TIMING = re.compile(r'\b(?:duration|complet|schedule|milestone|within|mobili[sz])', re.I)
_STAGES = (
    ('model reviews', re.compile(r'\b(\d{2})\s*%\s*(?:3d\s+)?model review', re.I)),
    ('issue stages', re.compile(r'\b(IFR|IFA|IFC|AFC|IFD|IFP|IFH|IFI)\b(?=[\s,/)])')),
    ('workshops', re.compile(r'\b(HAZOP|HAZID|ENVID|OHID|LOPA|SIL (?:assessment|classification|verification|review)|'
                             r'constructability review|bow-?tie)\b', re.I)),
)
_ISSUE_CONTEXT = re.compile(r'\b(?:issued?|revisions?|rev\.?|approved for|for construction|for review|for approval)\b',
                            re.I)
_NOT_SOFTWARE_START = re.compile(r'(?:the|all|during|after|it|in|es contractor|consultant|contractor|software|'
                                 r'latest|any|each)\b', re.I)
_SOFTWARE_TAIL = re.compile(r'\s+(?:or equivalent|or higher|or later|version\b|must\b|shall\b|is required|to be used|'
                            r'for\b|as appropriate)', re.I)
_FORMATS = re.compile(r'^(?:pdf|dwg|dxf|tiff?|jpe?g|png|docx?|xlsx?|native(?: files)?|hard cop(?:y|ies))$', re.I)
# A sentence or a person, not a deliverable: 'X is defined in …', 'The relevant QAPCO engineer', '… where applicable. 2'
_NOT_DELIVERABLE = re.compile(r'\b(?:is|are|be|been|defined|provided|applicable|formats?|folder|access|contractor|'
                              r'supervisor|engineer|appendix|classification)\b|\.\s|\s\d{1,2}$|[-–:]$', re.I)
_UNUSED = re.compile(r'\b(?:is|are) not used\b', re.I)
_ATTACHMENT = re.compile(r'\b(?:attachments?|appendi(?:x|ces)|annex(?:es|ures?)?)[-\s]*[\w.]+(?:\s*(?:to|-|–)\s*\d+)?',
                         re.I)
# A deliverable names a document or a product of the work ('Monthly progress report', 'Isometrics'); a
# checklist step or a setting ('Guest Account is disabled', 'Asset Management') does not.
DOCUMENT_WORDS = re.compile(
    r'\b(?:drawings?|diagrams?|layouts?|isometrics?|p&ids?|pfds?|ufds?|slds?|models?|reports?|registers?|plans?|'
    r'lists?|schedules?|index(?:es)?|indices|transmittals?|files?|presentations?|procedures?|calculations?|'
    r'studies|study|datasheets?|data ?sheets?|specifications?|philosoph(?:y|ies)|dossiers?|mark-?ups?|minutes|'
    r'mom|histograms?|checklists?|matri(?:x|ces)|logs?|certificates?|manuals?|packages?|documents?|documentation|'
    r'deliverables?|bills? of materials?|mtos?|narratives?|memorand(?:um|a)|records?|assessments?|analys[ie]s|'
    r'surveys?|reviews?|workshops?|sketches|details|summar(?:y|ies)|estimates?|databases?|sheets?|copies|'
    r'pdfs?|cad|3d|2d)\b', re.I)
_SCOPE_TOPICS = {'introduction', 'objectives', 'scope', 'packages', 'approach', 'manpower'}
_DESIGN_WORK = {'detailed_design', 'feed', 'epc', 'study', 'drafting'}


def _readable(text, minimum=6):
    """A whole sentence of the tender: starts with a capital, ends with a full stop, mostly words."""
    words = text.split()
    if len(words) < minimum or not text[:1].isupper() or not text.rstrip().endswith('.'):
        return False
    if _LEADER_LINE.search(text) or _REFER.match(text) or _LIST_INTRO.search(text) or _SELF_REFERENCE.match(text):
        return False
    return sum(1 for word in words if re.search(r'[a-z]', word)) >= 0.6 * len(words)


def _cite(section, unit=None, text=''):
    return (_text(text or (unit or {}).get('text')), section['source_file'], (unit or section)['page'])


def _children(outline, index):
    section, result = outline[index], []
    for later in outline[index + 1:]:
        if later['depth'] <= section['depth'] or later['source_file'] != section['source_file']:
            break
        if later['depth'] == section['depth'] + 1:
            result.append(later)
    return result


def _subtree(outline, index):
    section, result = outline[index], [outline[index]]
    for later in outline[index + 1:]:
        if later['depth'] <= section['depth'] or later['source_file'] != section['source_file']:
            break
        result.append(later)
    return result


def _in_package(section):
    return any(_package(title) for title in section.get('path', [])[:-1])


def _sentences(section, limit, test=None, kinds=('sentence', 'item')):
    return [_cite(section, unit) for unit in section['units'] if unit['kind'] in kinds
            and _readable(unit['text']) and (test is None or test(unit['text']))][:limit]


def introduction(outline):
    """The opening sentences of the scope documents' introduction (else their scope) sections."""
    for topic in ('introduction', 'scope'):
        # A package's line from the package list belongs to the scope, not the introduction.
        found = [fact for section in outline if section['depth'] == 1 and topic in section['topics']
                 for fact in _sentences(section, 3, lambda text: bool(_STATES.search(text))
                                        and not _LISTED_PACKAGE.match(text), ('sentence',))]
        if found:
            return found[:4]
    return []


def objectives(outline):
    """Purpose / objective sections (their first sentence and the sentences that state an aim), then
    aim sentences of the opening sections."""
    found = []
    for section in outline:
        if (section['depth'] <= 2 and 'objectives' in section['topics'] and 'excluded' not in section['topics']
                and not _in_package(section)):
            sentences = _sentences(section, 6)
            found += sentences[:1] + [fact for fact in sentences[1:] if _AIM.search(fact[0])]
    found += [fact for section in outline if section['depth'] == 1 and {'introduction', 'scope'} & set(section['topics'])
              for fact in _sentences(section, 2, _AIM.search)]
    return found[:4]


def _facility_tops(outline):
    def top(section, topic):
        topics = set(section['topics'])
        return section['depth'] == 1 and topic in topics and not topics & {'excluded', 'approach', 'packages'}

    tops = [index for index, section in enumerate(outline) if top(section, 'background')]
    return tops or [index for index, section in enumerate(outline) if top(section, 'facilities')]


def background(outline):
    """Each existing-facility / background section: its overview sentence and what it describes."""
    found = []
    for index in _facility_tops(outline):
        section, subtree = outline[index], _subtree(outline, index)
        overview = next((fact for part in subtree for fact in _sentences(part, 1)), None)
        if overview:
            found.append(overview)
        titles = [child['title'] for child in _children(outline, index)]
        if titles:
            found.append(_cite(section, text=f"{section['title']}: " + '; '.join(titles)))
    return found


def _summary(section, items=4):
    """A section in one line: its first whole sentence (one that does not run into a list first),
    else its first list items."""
    sentences = [unit['text'] for unit in section['units'] if _readable(unit['text'])]
    sentence = next((text for text in sentences if ':' not in text), sentences[0] if sentences else '')
    if sentence:
        return sentence
    listed = [unit['text'].rstrip('.;: ') for unit in section['units'] if unit['kind'] == 'item'
              and 3 <= len(unit['text']) <= 160 and not _REFER.match(unit['text'])]
    return '; '.join(listed[:items])


def facilities(outline):
    """The facilities the tender describes: each facility sub-section in one line, else the listed
    facilities, else the opening sentences that name the client's facilities."""
    found = []
    for index in _facility_tops(outline):
        size = len(_subtree(outline, index))
        for position in range(index + 1, index + size):
            part = outline[position]
            if 'excluded' in part['topics'] or _children(outline, position):
                continue
            summary = _summary(part)
            if summary:
                found.append(_cite(part, text=f"{part['title']}: {_clip(summary, 240)}"))
        if size == 1:
            section = outline[index]
            found += [_cite(section, unit) for unit in section['units'] if unit['kind'] == 'item'
                      and len(unit['text'].split()) >= 2][:10]
    if not found:
        found = [fact for section in outline if section['depth'] == 1 and 'introduction' in section['topics']
                 for fact in _sentences(section, 2, _FACILITY_WORDS.search)]
    return found


_LISTED_PACKAGE = re.compile(r'^(?:standard\s+|typical\s+)?(package|lot)\s*[-–]?\s*(\d{1,2}[A-Z]?|(?-i:[A-Z]))'
                             r'(?![\w.])[\s:\-–]*(.+)$', re.I)
_ANY_PACKAGE = re.compile(r'\b(?:package|lot)\s*[-–]?\s*(\d{1,2}[A-Z]?(?:\.\d{1,2})?)(?![\w.])', re.I)
_OPEN_END = re.compile(r'(?:\bthe following|\bas follows|\bbelow|:)\s*$', re.I)


def _own_text(text, code):
    """A package's description cut where the next package's begins ('… wells Package-7: …')."""
    for match in _ANY_PACKAGE.finditer(text):
        other = match[1].upper()
        if match.start() > 0 and other != code and not other.startswith(code + '.'):
            text = text[:match.start()]
            break
    text = text.strip(' -–:;,')
    return '' if len(text.split()) < 2 or _OPEN_END.search(text) else text


def _listed_packages(outline):
    """{code: (label, text, section, unit)} of the packages the opening sections list."""
    listed = {}
    for top in outline:
        if top['depth'] != 1 or not {'introduction', 'scope', 'objectives'} & set(top['topics']):
            continue
        for unit in top['units']:
            match = _LISTED_PACKAGE.match(unit['text'])
            if match:
                code = match[2].upper()
                text = _own_text(match[3], code)
                if text and code not in listed:
                    listed[code] = (match[1].title(), text, top, unit)
    return listed


def _package_description(outline, code, rest, index, listed):
    rest = re.sub(r'^[\s:\-–(]+|[\s)]+$', '', rest)
    if rest and not _GENERIC.match(rest):
        detail = _summary(outline[index]) if len(rest.split()) <= 5 else ''
        return f'{rest} – {detail}' if detail else rest
    if code in listed:
        return listed[code][1]
    return next((_summary(child) for child in _children(outline, index) if _summary(child)),
                _summary(outline[index]))


def _package_order(fact_code):
    match = re.match(r'(\d+)([A-Z]?)', fact_code[0])
    return (0, int(match[1]), match[2]) if match else (1, 0, fact_code[0])


def packages(outline):
    """Work packages, scope parts or lots the tender defines: [(text, file, page)] in tender order,
    with the package's own description (its title, the introduction's package list or its first
    sentence) and its activity areas (sub-section titles)."""
    listed, found = _listed_packages(outline), []
    for index, section in enumerate(outline):
        package = _package(section['title'])
        if not package or _in_package(section) or 'excluded' in section['topics']:
            continue
        label, code, rest = package
        if any(code == known for known, _ in found):
            continue
        description = _clip(_package_description(outline, code, rest, index, listed), SENTENCE_ROOM)
        areas = [child['title'] for child in _children(outline, index)
                 if not _GENERIC.match(child['title']) and 'excluded' not in child['topics']]
        text = f'{label.strip().title()} {code}: {description}' if description else f'{label.strip().title()} {code}'
        if areas:
            text += ' (' + '; '.join(areas[:6]) + ')'
        found.append((code, _cite(section, text=text)))
    # Packages the opening sections list that have no section of their own ('Package 2' when 2A and
    # 2B have sections is not a separate package).
    for code, (label, text, top, unit) in listed.items():
        if not any(code == known or re.fullmatch(re.escape(code) + r'[A-Z]', known) for known, _ in found):
            found.append((code, _cite(top, unit, f'{label} {code}: {_clip(text, SENTENCE_ROOM)}')))
    if found and all(re.match(r'\d', code) for code, _ in found):
        found.sort(key=_package_order)
    # A package number the tender keeps free ('This Package number is not used') is no work package.
    return [fact for _, fact in found if not _UNUSED.search(fact[0])][:MAX_PACKAGES]


def _clip(text, limit):
    """The text within `limit`: ended at its last full sentence when that keeps most of it, else cut
    with '…' so the cut shows."""
    text = _text(text)
    if len(text) <= limit:
        return text
    end = text[:limit].rfind('. ')
    return text[:end + 1] if end > limit // 2 else text[:limit - 1].rstrip() + '…'


def approach(outline):
    """How the tender wants the work done: its execution, verification, review and quality sections
    (title and first sentence), without repeating each package's own copy."""
    found, seen = [], set()
    for index, section in enumerate(outline):
        topics = set(section['topics'])
        if (not topics & {'approach', 'review'} or topics & {'excluded', 'packages', 'software', 'manpower'}
                or _in_package(section)
                or _title_key(section['title']) in seen or _GENERIC.match(section['title'])):
            continue
        seen.add(_title_key(section['title']))
        summary = _summary(section, 3) or '; '.join(child['title'] for child in _children(outline, index)[:6])
        if summary:
            found.append(_cite(section, text=f"{section['title']}: {_clip(summary, SENTENCE_ROOM)}"))
    return found


def review_stages(outline):
    """Review and issue stages the tender names (model reviews, issue codes, safety workshops), each
    once, cited at its first mention."""
    found = []
    for label, pattern in _STAGES:
        names, first = [], None
        for section in outline:
            if 'excluded' in section['topics']:
                continue
            for unit in section['units']:
                if label == 'issue stages' and not _ISSUE_CONTEXT.search(unit['text']):
                    continue   # 'IFC' alone may be the International Finance Corporation
                for match in pattern.finditer(unit['text']):
                    name = f'{match[1]}%' if label == 'model reviews' else match[1]
                    if re.fullmatch(r'bow-?tie', name, re.I):
                        name = 'Bow-tie'
                    elif not name.isupper() and '%' not in name:
                        name = name.capitalize()
                    if name.casefold() not in (value.casefold() for value in names):
                        names.append(name)
                        first = first or (section, unit)
        if names and first:
            text = (f"{label.capitalize()} named in the tender: "
                    + (', '.join(names) + ' model reviews' if label == 'model reviews' else ', '.join(names[:10])))
            found.append(_cite(first[0], first[1], text))
    return found


def _software_item(text):
    text = _text(text).rstrip('. ')
    match = re.search(r'\(([^()]{2,40})\)$', text)
    if match and sum(char.isupper() for char in match[1]) >= 2:
        name, purpose = match[1], text[:match.start()].strip(' -–:,')
    else:
        cut = _SOFTWARE_TAIL.search(text)
        if not cut:
            return '', ''
        name = text[:cut.start()].strip(' -–:,')
        purpose_match = re.search(r'\bfor (?:the |all )?(.{3,70}?)(?:[.;]|$)', text[cut.start():], re.I)
        purpose = purpose_match[1] if purpose_match else ''
    if (not name or len(name.split()) > 6 or not any(char.isupper() for char in name) or re.search(r'\.\s', name)
            or _NOT_SOFTWARE_START.match(name) or _FORMATS.match(name)):
        return '', ''
    return name, _clip(purpose, 70)


def software(outline):
    """Software the tender names, grouped by the discipline label above it."""
    from .tailored_authoring import NOT_SOFTWARE

    groups, order = {}, []
    for section in outline:
        if 'software' not in section['topics']:
            continue
        group = ''
        for unit in section['units']:
            text = unit['text'].rstrip('.: ')
            label = any(pattern.match(text) for _, pattern in DISCIPLINES)
            if len(text.split()) <= 3 and (label or unit['text'].rstrip().endswith(':')):
                group = text
                continue
            if unit['kind'] != 'item':
                continue
            name, purpose = _software_item(unit['text'])
            if not name or name.casefold() in NOT_SOFTWARE:
                continue
            if group not in groups:
                groups[group] = (section, unit, [])
                order.append(group)
            entry = f'{name} ({purpose})' if purpose else name
            if not any(_title_key(known).startswith(_title_key(name)) for known in groups[group][2]):
                groups[group][2].append(entry)
    found = []
    for group in order:
        section, unit, names = groups[group]
        found.append(_cite(section, unit, _clip((f'{group} software: ' if group else 'Software: ') + '; '.join(names), 390)))
    return found


def schedule(outline):
    """Durations, completion periods and milestones the scope documents state."""
    def timed(text):
        return bool(_DURATION.search(text) or ('milestone' in text.lower() and re.search(r'\d', text)))

    found = [fact for section in outline if 'schedule' in section['topics'] and 'excluded' not in section['topics']
             for fact in _sentences(section, 3, timed)]
    for section in outline:
        topics = set(section['topics']) | set(section['parent_topics'])
        if 'excluded' in topics or 'schedule' in section['topics'] or not topics & _SCOPE_TOPICS:
            continue
        found += _sentences(section, 1, lambda text: bool(_DURATION.search(text) and _TIMING.search(text)))
    unique = {}
    for fact in found:
        unique.setdefault(_title_key(fact[0]), fact)
    return list(unique.values())[:5]


def manpower(outline):
    """Roles, experience and staffing the tender asks for."""
    found = []
    for section in outline:
        if 'manpower' not in section['topics'] or 'excluded' in section['topics']:
            continue
        for unit in section['units']:
            text = unit['text']
            # A line that only opens a list ('Key Personnel falling under Category-1 :') says nothing itself.
            if ROLE_WORDS.search(text) and len(text.split()) >= 4 and not _REFER.match(text) and (
                    unit['kind'] == 'item' or _readable(text)) and not text.rstrip().endswith(':'):
                found.append(_cite(section, unit))
    return found[:8]


def deliverable_notes(outline):
    """Where the tender lists its deliverables when it points to attachments ('Refer Attachment-1A …')."""
    found, seen = [], set()
    for section in outline:
        if 'deliverables' not in section['topics']:
            continue
        for unit in section['units']:
            text = unit['text']
            if _REFER.match(text) and 'deliverable' in text.lower():
                # Notes that point to the same attachments are one note, however each package words it.
                attachment = _ATTACHMENT.search(text)
                key = (_title_key(attachment[0]) if attachment
                       else _title_key(re.sub(r'package[-\s]*\w+', '', text, flags=re.I)))
                if key not in seen:
                    seen.add(key)
                    found.append(_cite(section, unit))
    return found[:4]


def deliverables(outline):
    """Deliverables the scope documents list: [{'title', 'discipline', 'package', 'source_file', 'page'}]."""
    rows, seen = [], set()
    for section in outline:
        if 'deliverable' not in section['title'].lower() or 'excluded' in section['topics']:
            continue
        for unit in section['units']:
            title = unit['text'].rstrip('.;: ')
            words = title.split()
            if (len(words) < 2 or len(words) > 14 or _REFER.match(title) or _HEADING_VERB.search(title)
                    or _NOT_DELIVERABLE.search(title) or not title[:1].isupper() or title.casefold() in seen
                    or not DOCUMENT_WORDS.search(title)):
                continue
            seen.add(title.casefold())
            rows.append({'title': title, 'package': section['title'],
                         'discipline': discipline_of(title) or discipline_of(' '.join(section['path'])),
                         'source_file': section['source_file'], 'page': unit['page']})
    return rows


def _activity_lines(titles, sentences):
    """Activity text for the register: sub-section titles grouped into short lines, else sentences."""
    lines, current = [], ''
    for title in titles:
        candidate = f'{current}; {title}' if current else title
        if current and len(candidate) > MAX_ACTIVITY_LINE:
            lines.append(current)
            current = title
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines or sentences


_WORK_VERBS = (r'carry out|perform|prepare|develop|update|verify|review|design|conduct|undertake|calculate|evaluate|'
               r'assess|check|issue|produce|model|simulate|size|specify|select|survey|collect|identify|analy[sz]e')
# An item that states work: '… shall carry out the hydraulic analysis', 'Update & verify all hydraulics'.
_ACTIVITY = re.compile(rf'\b(?:shall|will|must)\s+(?:also\s+)?(?:{_WORK_VERBS})\b|'
                       r'^(?:update|verify|verification|determination|evaluation|assessment|identification|'
                       r'preparation|review|design|development|check|calculation|analysis|sizing|selection)\b', re.I)
# The contractor as subject ('ES CONTRACTOR shall '), left out of an activity line.
_SUBJECT = re.compile(r'^(?:the\s+)?(?:[A-Z]{2,4}\s+)?(?:contractor|consultant|bidder|tenderer)(?:[\'’]s)?\s+'
                      r'(?:shall|will|must|is to)\s+(?:also\s+)?', re.I)


def _activity(text):
    text = re.split(r'(?<=[a-z)])\.\s+(?=[A-Z])', _text(text))[0]   # its first sentence
    text = _SUBJECT.sub('', text.rstrip('.;: '))
    return text[:1].upper() + text[1:]


def _row(outline, index, name):
    section, subtree = outline[index], _subtree(outline, index)
    titles = [child['title'] for child in _children(outline, index)
              if not _GENERIC.match(child['title']) and 'deliverables' not in child['topics']
              and 'excluded' not in child['topics']]
    # Without sub-sections, the section's own list items that state work (not its list of design
    # inputs), else its other items, else its first sentences.
    listed = [unit['text'] for part in subtree for unit in part['units']
              if unit['kind'] == 'item' and len(unit['text'].split()) >= 3 and not _REFER.match(unit['text'])
              and not _OPEN_END.search(unit['text'])]
    work, keys = [], set()
    for text in listed:
        if _ACTIVITY.search(text):
            activity = _activity(text)
            key = _title_key(activity)[:50]
            if key not in keys:
                keys.add(key)
                work.append(_clip(activity, SENTENCE_ROOM))
    sentences = (work[:3] or [_clip(text.rstrip('.;: '), SENTENCE_ROOM) for text in listed[:3]]
                 or [_clip(fact[0], SENTENCE_ROOM) for part in subtree for fact in _sentences(part, 2)][:2])
    lines = _activity_lines(titles, sentences)
    return {'name': name, 'requirements': sum(len(part['units']) for part in subtree), 'deliverables': 0,
            'activities': [{'text': line, 'source_file': section['source_file'], 'source_page': f"p. {section['page']}"}
                           for line in lines[:4]],
            'source': f"Tender scope §{section['number']} {section['title']}"[:200]}


# A drawing-type table by discipline ('Electrical drawings and documents Single Line Diagram …',
# 'Process P&ID'), the discipline's other document types on the rows below it.
_TABLE_LEAD = re.compile(r'^(?P<name>[A-Z][A-Za-z&/]*(?:\s+(?:System|Systems))?)(?:\s+|$)'
                         r'(?:(?i:(?:drawings?|documents?)(?:\s*(?:and|&)\s*(?:documents?|drawings?|building drawings))?)'
                         r'\s*)?(?P<rest>.*)$')
_TABLE_HEADER = re.compile(r'\b(?:discipline|drawing type|document type|document format)\b', re.I)
_TABLE_CELL = re.compile(r'\s*(?:\bN/?A\b|\bB/?W\b|\bColou?r\b|\bNo\.|(?<![\w/])\d[\d,.]*(?![\w/]))\s*', re.I)
MIN_TABLE_DISCIPLINES = 3


def _document_types(text):
    """The document types of a table row, without its quantity, size and colour cells."""
    return [part for part in (piece.strip(' ,;:-–') for piece in _TABLE_CELL.split(text))
            if len(part) >= 3 and re.search(r'[A-Za-z]{2}', part)]


def _drawing_rows(outline):
    """Register rows from a table of document types by discipline, when the tender has one."""
    rows, order = {}, []
    for section in outline:
        if 'excluded' in section['topics']:
            continue
        found, current = {}, None
        for unit in section['units']:
            text = _text(unit['text'])
            if unit['kind'] != 'item':
                current = None
                continue
            if _TABLE_HEADER.search(text):
                continue
            match = _TABLE_LEAD.match(text)
            name = discipline_of(match['name']) if match else ''
            # A new discipline's row, or the same discipline's next group ('Control System drawings and
            # documents …' under Instrumentation); 'Structural Layouts' is a document type of its row.
            if name and (name != current or match['rest'] != text[len(match['name']):].strip()):
                current, text = name, match['rest']
                found.setdefault(name, (section, unit, []))
            if current:
                kinds = found[current][2]
                kinds += [kind for kind in _document_types(text)
                          if _title_key(kind) not in {_title_key(known) for known in kinds}]
        if len(found) < MIN_TABLE_DISCIPLINES:
            continue   # a few lines that start with a discipline word are no table
        for name, (part, unit, kinds) in found.items():
            if name not in rows:
                rows[name] = (part, unit, [])
                order.append(name)
            known = {_title_key(kind) for kind in rows[name][2]}
            rows[name][2].extend(kind for kind in kinds if _title_key(kind) not in known)
    result = []
    for name in order:
        section, unit, kinds = rows[name]
        if not kinds:
            continue
        result.append({'name': name, 'requirements': len(kinds), 'deliverables': 0,
                       'activities': [{'text': line, 'source_file': section['source_file'],
                                       'source_page': f"p. {unit['page']}"}
                                      for line in _activity_lines([_clip(kind, 80) for kind in kinds], [])[:4]],
                       'source': f"Tender scope §{section['number']} {section['title']}"[:200]})
    return result if len(result) >= MIN_TABLE_DISCIPLINES else []


def discipline_rows(outline, work):
    """Register rows from the scope documents' own sections: engineering disciplines for design work,
    the tender's packages or study areas for other work. [] when the outline has neither."""
    if work and not work & _DESIGN_WORK:
        rows = []
        for index, section in enumerate(outline):
            package = _package(section['title'])
            if package and not _in_package(section) and 'excluded' not in section['topics']:
                label, code, rest = package
                rest = re.sub(r'^[\s:\-–(]+|[\s)]+$', '', rest)
                name = f"{label.strip().title()} {code}" + (f' – {rest}' if rest and not _GENERIC.match(rest) else '')
                rows.append(_row(outline, index, _clip(name, 80)))
        return rows
    rows, names = [], []
    for index, section in enumerate(outline):
        name = discipline_of(section['title'])
        if (not name or name in names or NOT_DISCIPLINE.search(section['title']) or 'excluded' in section['topics']
                or _in_package(section) or {'background', 'facilities'} & set(section['parent_topics'])
                or any(discipline_of(title) == name for title in section['path'][:-1])):
            continue
        names.append(name)
        rows.append(_row(outline, index, name))
    # Without discipline sections, a table of document types by discipline (drafting and as-built work).
    return rows if len(rows) >= 2 else _drawing_rows(outline)
