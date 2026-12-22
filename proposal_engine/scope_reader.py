"""Read one package's own scope document (RADAI_PROPOSAL_RULES §3, §5).

Framework-independent. Input: the document's pages as (page number, text). Output: what the
document says about the package, each item with its page, under six subjects:

    background, objectives, work, interfaces, deliverables, duration

Headings are found by their form (numbered, or short lines in capitals or title case) and sorted
into the subjects by generic words; no client, tender or document numbers are known here. Where a
document has no heading for a subject, obligation sentences fill the work and deliverables, and
stated periods fill the duration. Nothing is invented: a subject the document does not cover stays
empty and the writer leaves a field for it.
"""
from __future__ import annotations

import re
from collections import Counter

SUBJECTS = ('background', 'objectives', 'work', 'interfaces', 'deliverables', 'duration')
# Commercial headings ("Schedule of Rates", "Payment Schedule", "BOQ") are not the package scope.
COMMERCIAL = re.compile(r'\b(?:schedule\s+of\s+(?:rates|prices|pricing)|pricing|payment|price|BOQ|bill\s+of\s+quantit\w*|'
                        r'commercial|invoic\w*|bid\s+submission|submission\s+of\s+(?:the\s+)?(?:bid|tender|offer)|'
                        r'attachments?|annex\w*|appendi\w*|abbreviations?|definitions?|references?|'
                        # A list of the client's manuals, practices or codes to follow is a reference list, not work.
                        r'manuals?|corporate\s+practices|codes\s+(?:and|&)\s+standards|guidelines|'
                        # What the bid itself must contain is not the work's scope or deliverables.
                        r'(?:technical|commercial)\s+(?:proposal|offer|bid)|proposal\s+(?:requirements?|contents?))\b', re.I)
SUBJECT_WORDS = (
    ('deliverables', r'deliverables?|documents?\s+to\s+be\s+(?:submitted|provided)|outputs?|reports?\s+(?:to\s+be\s+)?submitted|'
                     r'submittals?|documentation\s+requirements?'),
    ('duration', r'duration|schedule|time\s*(?:frame|line|schedule)|completion(?:\s+(?:period|time|date))?|programme|'
                 r'period\s+of\s+(?:performance|execution)|key\s+dates|milestones?'),
    ('interfaces', r'interfaces?|coordination|battery\s+limits?|tie[- ]?ins?|(?:company|client|owner)\W?s?\s+'
                   r'(?:scope|responsibilit\w*|obligations?|supply|input)|by\s+others|exclusions?|exceptions?|'
                   r'information\s+(?:to\s+be\s+)?(?:provided|supplied)|\w+\s+responsibilities'),
    ('objectives', r'objectives?|purpose|aims?|goals?|intent|expected\s+outcomes?'),
    ('work', r'scope\s+of\s+(?:work|services|supply)|scope\s+requirements?|work\s+scope|services\s+(?:required|to\s+be\s+provided)|'
             r'(?:contractor|consultant|bidder|vendor|service\s+provider)\W?s?\s+(?:scope|responsibilit\w*|obligations?|duties)|'
             r'description\s+of\s+(?:the\s+)?(?:work|services)|tasks?|activities|requirements?|engineering\s+services|'
             r'technical\s+requirements|methodology|work\s+description|mobili[sz]ation'),
    ('background', r'background|introduction|overview|project\s+(?:description|information|details)|'
                   r'existing\s+(?:facilit\w*|system|situation|conditions?)|description\s+of\s+(?:the\s+)?(?:facilit\w*|plant|project)'),
)
# A heading this general keeps the subject it stands in ("3 SCOPE OF SERVICES / 3.1 General").
WEAK_HEADING = re.compile(r'^\s*(?:general(?:\s+requirements?)?|notes?|other\s+requirements?)\s*$', re.I)
HEADING_NUMBER = re.compile(r'^\s*((?:\d{1,2}(?:\.\d{1,2}){0,3})\.?|[A-Z]\.|[IVX]{1,4}\.)\s+(?=\S)')
BULLET = re.compile(r'^\s*(?:[•▪●◦○■□►➢✓\-–*-]|\(?[a-z]\)|\(?[ivx]{1,4}\)|\d{1,2}\))\s*')
NUMBER_WORDS = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9,
                'ten': 10, 'eleven': 11, 'twelve': 12, 'eighteen': 18, 'twenty': 20, 'twenty-four': 24, 'thirty': 30,
                'thirty-six': 36}
TABLE_HEADER = re.compile(r'^(?:s\.?\s*no\.?|sr\.?\s*no\.?|no\.?|item|deliverables?|content|description|timing|remarks?|'
                          r'frequency|format|due|when)$', re.I)
OBLIGATION = re.compile(r'\b(?:shall|must|is\s+required\s+to|are\s+required\s+to|will\s+be\s+required\s+to|is\s+to|are\s+to)\b', re.I)
PARTY = r'(?:the\s+)?(?:contractor|consultant|bidder|tenderer|vendor|service\s+provider|engineer|supplier)'
WORK_VERB = re.compile(r'\b(?:carry\s+out|perform|prepare|develop|provide|conduct|review|update|design|assess|evaluate|'
                       r'verify|survey|model|simulate|calculate|check|produce|deliver|undertake|execute|identify|'
                       r'inspect|audit|analy[sz]e|study|investigate|establish|define|attend|support|convert|'
                       r'digiti[sz]e|issue|submit|participate|coordinate|recommend|estimate|collect|gather|propose|'
                       r'advise|incorporate|mitigate|validate|confirm|walk|record|classify|test|witness|train|'
                       r'mobili[sz]e|manage|monitor|maintain|install|implement|optimi[sz]e|size|select|specify|'
                       r'carryout|draft|redraw|scan|compile|attend|organi[sz]e|obtain|ensure)\b', re.I)
NOT_ACTION = re.compile(r'^(?:the|this|these|those|a|an|all|each|any|such|it|they|there|in|for|if|where|when|as|no)\b', re.I)
DELIVERABLE_NOUN = re.compile(r'\b(?:reports?|drawings?|studies|study|calculations?|data\s*sheets?|specifications?|'
                              r'registers?|lists?|models?|diagrams?|P&IDs?|PFDs?|layouts?|plans?|procedures?|'
                              r'memorand(?:um|a)|philosoph(?:y|ies)|schedules?|estimates?|requisitions?|minutes|'
                              r'packages?|isometrics?|manuals?|files?)\b', re.I)
PERIOD = re.compile(r'\b(\d{1,3}(?:\.\d)?|' + '|'.join(sorted(NUMBER_WORDS, key=len, reverse=True)) +
                    r')\s*(?:\([\w\s-]{1,20}\)\s*)?(?:calendar\s+|working\s+)?(days?|weeks?|months?|years?)\b', re.I)
FURNITURE = re.compile(r'^\s*(?:page\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*(?:of|/)\s*\d+|rev(?:ision)?\.?\s*[\w.]{1,4}|'
                       r'(?:document|doc)\.?\s*(?:no|number)\.?\s*[:.]?.*|date\s*[:.].*|classification\s*:.*|'
                       r'(?:confidential|restricted|internal|public)|printed\s+copies.*|uncontrolled.*)\s*$', re.I)
# A contents-list entry ("FIELD DESCRIPTION ........ 6"): neither a heading nor content.
CONTENTS_ENTRY = re.compile(r'(?:\.{4,}|(?:\.\s){4,}|…{2,}|_{5,})\s*\d{0,3}\s*$')
# A section number printed on a line of its own, its title on the next ("1.2" / "DOCUMENT OBJECTIVE").
SECTION_NUMBER_LINE = re.compile(r'^\s*\d{1,2}(?:\.\d{1,2}){1,3}\.?\s*$')
# Document front matter is not the package scope.
FRONT_MATTER = re.compile(r'^(?:table\s+of\s+contents|contents|index|revision\s+(?:history|record|summary|status|log)|'
                          r'record\s+of\s+(?:revisions?|amendments?)|amendment\s+record|document\s+control|'
                          r'distribution(?:\s+list)?|holds?(?:\s+list)?)$', re.I)
# A list introduced as the people who review, sign or approve ("signed as As-Built by the following:"),
# or as the file formats of the deliverables ("in the following preferred formats:"): not deliverables.
SIGNATORY_LEAD = re.compile(r'(?:\bby(?:\s+the\s+following)?(?:\s+(?:parties|persons|people|personnel))?'
                            r'|\bformats?)\s*:\s*$', re.I)
REFERENCE_PHRASE = re.compile(r'\b(?:in\s+accordance\s+with|as\s+per|according\s+to|subject\s+to|in\s+line\s+with|'
                              r'to\s+ensure|so\s+that|in\s+order\s+to)\b[^,.;]*', re.I)   # a rule or a purpose
# A list introduced as the inputs of the work, not the work itself.
INPUT_LEAD = re.compile(r'\b(?:starting\s+point|basis\s+(?:of|for)\s+(?:the\s+)?(?:work|design|engineering|services)|'
                        r'inputs?\s+(?:documents?|data|information)|(?:following|these)\s+inputs|'
                        r'(?:provided|supplied|furnished)\s+by\s+(?:the\s+)?(?:company|client|owner|employer))\b[^.]*:$', re.I)
MAX_ITEM_CHARS = 420


def _clean(text):
    return ' '.join(str(text or '').split())


def fit(text, limit):
    """A statement no longer than `limit` that never ends inside a word or a sentence: a longer one
    is kept whole up to twice the limit, else cut at its last clause break (";" or ",") and closed."""
    text = _clean(text)
    if len(text) <= 2 * limit:
        return text
    head = text[:limit]
    cut = max(head.rfind('; '), head.rfind(', '))
    head = head[:cut] if cut > limit // 2 else head.rsplit(' ', 1)[0]
    return head.rstrip(' ,;:') + '.'


def _subject(heading):
    words = heading.casefold()
    if COMMERCIAL.search(words) or FRONT_MATTER.match(words.strip()):
        return 'other'
    for subject, pattern in SUBJECT_WORDS:
        if re.search(rf'\b(?:{pattern})\b', words, re.I):
            return subject
    return None


def _is_heading(line, numbered):
    text = HEADING_NUMBER.sub('', line).strip().rstrip(':')
    if not 3 <= len(text) <= 90 or text.endswith(('.', ',', ';')) and not numbered:
        return None
    words = re.findall(r'[A-Za-z][A-Za-z&/\'-]*', text)
    if not words or len(words) > 12:
        return None
    capitals = sum(word[0].isupper() for word in words) / len(words)
    upper = text.upper() == text and any(ch.isalpha() for ch in text)
    if numbered and (upper or capitals >= 0.5) and not OBLIGATION.search(text):
        return text
    if upper and len(words) >= 1 and not OBLIGATION.search(text):
        return text
    return None


EDGE_LINES = 4   # the lines at the top and the bottom of a page where headers and footers sit


def _furniture(pages):
    """(lines repeated on most pages, lines repeated at the top or bottom of three or more pages in
    a row): headers and footers, not content. The second set covers a part of a longer file with
    its own header ("Appendix-A / Scope of Work" on its pages only)."""
    if len(pages) < 3:
        return set(), set()
    counts = Counter()
    edges = {}
    for position, (_, text) in enumerate(pages):
        keys = [_furniture_key(line) for line in str(text or '').splitlines() if _clean(line)]
        counts.update(set(keys))
        for key in set(keys[:EDGE_LINES] + keys[-EDGE_LINES:]):
            if re.search(r'[a-z]{3}', key):
                edges.setdefault(key, []).append(position)
    repeated = {line for line, count in counts.items() if count >= max(3, len(pages) * 0.5)}
    edge = set()
    for key, positions in edges.items():
        run = 1
        for before, after in zip(positions, positions[1:]):
            run = run + 1 if after == before + 1 else 1
            if run >= 3:
                edge.add(key)
                break
    return repeated, edge - repeated


def _furniture_key(line):
    """Header and footer lines differ only in their page numbers ("Page: 7 of 21")."""
    return re.sub(r'\d+', '#', _clean(line).casefold())


def _lines(pages):
    repeated, edge = _furniture(pages)
    chapter = 0   # the last top-level section number seen
    seen, numbers = 0, {}   # lines read; where each number printed on a line of its own was last seen
    for page, text in pages:
        lines = [(raw.rstrip(), _clean(raw)) for raw in str(text or '').splitlines() if _clean(raw)]
        index = 0
        header = set()   # page-edge lines already left out on this page: a second one is content
        while index < len(lines):
            raw, line = lines[index]
            index += 1
            seen += 1
            key = _furniture_key(line)
            if key in edge and key not in header and (index <= EDGE_LINES or index > len(lines) - EDGE_LINES):
                header.add(key)
                continue
            # "6" a few lines after row "5": a numbered table's row, not chapter 6 (after chapter "1
            # Introduction", a short one, "2" is the next chapter).
            row, value = False, None
            if re.fullmatch(r'\d{1,2}\.?', line):
                value = int(line.rstrip('.'))
                before = numbers.get(value - 1)
                row = bool(before) and seen - before[0] <= 6 and not before[1]
            title = _section_title(line, lines[index][1] if index < len(lines) else '', chapter, row)
            if value is not None:
                numbers[value] = (seen, bool(title))
            if title:   # "4.1" / "SCOPE OF SERVICES" printed on two lines: one numbered heading
                chapter = _next_chapter(line, chapter)
                index += 1
                yield page, f'{line} {title}', f'{line} {title}'
                continue
            if _furniture_key(line) in repeated or FURNITURE.match(line) or CONTENTS_ENTRY.search(line):
                continue
            number = HEADING_NUMBER.match(raw)
            if number and number.group(1)[:1].isdigit() and _is_heading(line, True):
                chapter = _next_chapter(number.group(1), chapter)
            yield page, raw, line


def _next_chapter(number, chapter):
    """The chapter a heading number moves to: only a step of one or two ahead, so a table value
    ("48 V / 100 A") or a list number ("1. Physical works") does not reset the count."""
    top = int(number.rstrip('.').split('.')[0])
    return top if chapter < top <= chapter + 2 else chapter


def _section_title(line, following, chapter, row=False):
    """The title a section number printed on its own line stands for, or ''. A dotted number ("1.2",
    "4.0") takes any heading after it; a whole number ("2", "2.") only the next chapter's title, in
    capitals or title case and without digits, so a table's row numbers ("2." / "RDS-2") are not
    read as chapters. A table row (`row`: the number before it was printed a few lines up) takes
    a title in capitals only."""
    if not following or CONTENTS_ENTRY.search(following) or SECTION_NUMBER_LINE.match(following) \
            or re.fullmatch(r'\d{1,2}\.?', following):
        return ''
    heading = _is_heading(following, True)
    if not heading:
        return ''
    if SECTION_NUMBER_LINE.match(line):
        return following
    if re.fullmatch(r'\d{1,2}\.?', line) and int(line.rstrip('.')) == chapter + 1 \
            and (heading.upper() == heading if row else _title_words(heading)) and not re.search(r'\d', heading):
        return following
    return ''


def _title_words(heading):
    """A chapter title: in capitals ("SCOPE OF WORK") or in title case ("Provision of Services")."""
    words = re.findall(r"[A-Za-z][A-Za-z'’&/-]*", heading)
    significant = [word for word in words if len(word) > 3]   # "All" in a revision table is no title
    if heading.upper() == heading:
        return True
    return (len(words) <= 8 and bool(significant) and all(word[0].isupper() for word in significant)
            and not REVISION_STATUS.match(heading))


# A revision table's status cell ("1" / "Issued for Tender"), not a chapter title.
REVISION_STATUS = re.compile(r'^(?:issued|re-?issued|revised|approved|superseded|cancelled|for\s+(?:review|approval|'
                             r'construction|tender|information|comments?))\b', re.I)


def _level(number):
    """Depth of a heading number: "4" and "4.0" → 0; "4.", "4.1" → 1; "4.1.2" → 2. Letters and roman numerals → 0."""
    if not number[:1].isdigit():
        return 0
    return re.sub(r'(?:\.0)+\.?$', '', number).count('.')


def _items(entries):
    """Body lines under one heading → list items: a bullet or a number starts an item; other lines
    join the item before them until a sentence ends."""
    items = []
    marker = False   # a bullet printed on a line of its own marks the next line as a list entry
    clause = False   # a clause number printed on a line of its own ("3.1"): its text starts an item
    for page, raw, line in entries:
        if SECTION_NUMBER_LINE.match(line) or re.fullmatch(r'\d{1,2}\.?', line):
            clause = True
            continue
        starts = bool(BULLET.match(raw) or HEADING_NUMBER.match(raw)) or clause
        clause = False
        text = BULLET.sub('', HEADING_NUMBER.sub('', line)).strip()
        if not text:
            marker = marker or bool(BULLET.match(raw))
            continue
        listed, marker = starts or marker, False
        if items and not starts and not items[-1]['text'].endswith(('.', ':', ';')):
            items[-1]['text'] = f"{items[-1]['text']} {text}"
            continue
        items.append({'text': text, 'page': page, 'listed': listed})
    # A list introduced as the work's inputs ("The starting point for the work is:") is what the
    # client provides, not work: its items are kept apart, and the lead-in is not an item.
    inputs = False
    for item in items:
        if item['text'].endswith(':'):
            inputs = bool(INPUT_LEAD.search(item['text']))
            item['input'] = 'lead' if inputs else False
        else:
            inputs = inputs and item['listed']
            item['input'] = inputs
    out = []
    for item in items:
        # A long paragraph is split into its sentences: each is one statement of the document.
        parts = re.split(r'(?<=[.;])\s+(?=[A-Z(])', item['text']) if len(item['text']) > MAX_ITEM_CHARS else [item['text']]
        for part in parts:
            part = part.strip(' ;')
            if len(part) >= 12 and re.search(r'[a-z]{3,}', part):
                out.append({'text': fit(part, MAX_ITEM_CHARS), 'page': item['page'], 'input': item['input']})
    return out


def _work_items(entries):
    """(work items, input items) of a work section."""
    items = _items(entries)
    plain = [{'text': item['text'], 'page': item['page']} for item in items if not item['input']]
    inputs = [{'text': item['text'], 'page': item['page']} for item in items if item['input'] is True]
    return plain, inputs


def _deliverable_lines(entries):
    """A deliverables section is often a table: each short line naming a document is one item;
    sentences are read as items too. Column headings, numbers and timings are not deliverables.
    A table with numbered rows ("1 / Inspection and Test Plan / As described in … / 7 days before …")
    gives only its name cell: the line after the row number and its wrapped lines."""
    numbers = [line for _, _, line in entries if re.fullmatch(r'\d{1,2}\.?', line)]
    numbered = len(numbers) >= 2 and numbers[0].rstrip('.') == '1' and numbers[1].rstrip('.') == '2'
    out, cell = [], None   # cell: in a numbered table, None before the first row, True in a name cell
    # A list after "signed … by:" names who signs, and one after "… formats:" the file formats: not
    # deliverables. The list is its entries of one kind (numbered, bulleted, or short plain lines);
    # another kind of line ends it.
    parties = marker = False
    kind = None
    last = ''   # the line before, as printed
    for page, raw, line in entries:
        if parties:
            this = 'number' if HEADING_NUMBER.match(raw) else 'bullet' if BULLET.match(raw) else 'plain'
            if marker:   # the entry after a bullet printed on a line of its own
                marker = False
                continue
            if kind in (None, this) and (this != 'plain' or len(line.split()) <= 12 and ':' not in line):
                kind = this
                marker = this == 'bullet' and not BULLET.sub('', raw).strip()
                continue
        parties, marker, kind = bool(SIGNATORY_LEAD.search(line)), False, None
        before, last = last, line
        if numbered and re.fullmatch(r'\d{1,2}\.?', line):
            cell = 'start'
            continue
        if numbered and cell is not None:
            text = line.strip(' .;:')
            if cell == 'start' and text and not TABLE_HEADER.match(text):
                out.append({'text': text, 'page': page})
                cell = True
            elif cell is True and text[:1].islower() and out:
                out[-1]['text'] = f"{out[-1]['text']} {text}"[:300]
            elif text:
                cell = False   # the row's other cells: content, timing
            continue
        text = BULLET.sub('', HEADING_NUMBER.sub('', line)).strip(' .;:')
        if not text or TABLE_HEADER.match(text) or re.fullmatch(r'[\d.\s]+', text):
            continue
        # a sentence's last word or two wrapped onto a line of their own ("… SharePoint / One" / "Drive")
        tail = (len(text.split()) == 1 and not (BULLET.match(raw) or HEADING_NUMBER.match(raw)) and out
                and len(out[-1]['text'].split()) >= 8 and BULLET.sub('', before).strip()   # not after a bullet
                and re.search(r'\b(?:shall|will|must|should)\b', out[-1]['text'], re.I)   # a sentence, not a list
                and not re.search(r'[.:;]\s*$', before))
        if out and (tail or text[:1].islower() or re.search(r'(?:\b(?:and|or|of|the|with|for|to|in)|[,/&(-])$', out[-1]['text'])):
            out[-1]['text'] = f"{out[-1]['text']} {text}"[:300]   # a table cell wrapped onto the next line
            continue
        if line.rstrip().endswith(':') and not DELIVERABLE_NOUN.search(text):
            continue   # a list's lead-in ("The Contractor shall provide:"), not a deliverable
        if re.match(r'^(?:daily|weekly|monthly|immediately|with\s+(?:the\s+)?final|before|after|within|live|'
                    r'as\s+(?:described|required|needed)|on\s+completion|per\s+)\b', text, re.I):
            continue
        if len(text) <= 140 and (DELIVERABLE_NOUN.search(text) or text[:1].isupper() and len(text.split()) <= 10):
            out.append({'text': text, 'page': page})
        elif len(text) > 140:
            out += [{'text': sentence.strip(), 'page': page} for sentence in re.split(r'(?<=[.;])\s+', text)
                    if DELIVERABLE_NOUN.search(sentence) and 8 <= len(sentence) <= 300]
    # A description column ("Description, evidence, risk and recommended action") is not a deliverable.
    return [item for item in out if DELIVERABLE_NOUN.search(item['text']) or len(item['text'].split()) <= 6
            and not re.search(r',', item['text'])]


def _dedupe(items):
    seen, out = set(), []
    for item in items:
        key = ' '.join(item['text'].casefold().split()).rstrip(' .;:')
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


BREAK = '␞'   # a sentence boundary the text itself does not print


def _sentences(pages):
    by_page = {}
    for page, raw, line in _lines(pages):   # page furniture (headers, footers) left out
        if SECTION_NUMBER_LINE.match(line) or re.fullmatch(r'\d{1,2}\.?', line) or (
                HEADING_NUMBER.match(raw) and _is_heading(line, True)):
            line = BREAK   # a heading ("3 Provision of Services") or a clause number ends the sentence before it
        by_page.setdefault(page, []).append(line)
    for page, lines in by_page.items():
        text = '\n'.join(lines)
        for sentence in re.split(rf'(?<=[.;])\s+|\n\s*(?=[•▪●◦\-–*]|\(?[a-z]\)\s)|\s*{BREAK}\s*', _clean_keep_lines(text)):
            sentence = _clean(BULLET.sub('', sentence))
            if 20 <= len(sentence) <= 600:
                yield page, sentence


def _clean_keep_lines(text):
    return '\n'.join(_clean(line) for line in str(text or '').splitlines())


def read_scope(pages):
    """{subject: [{'text', 'page'}]} plus 'headings' (what was found) for one scope document."""
    pages = [(page, text) for page, text in pages if str(text or '').strip()]
    found = {subject: [] for subject in SUBJECTS}
    headings = []
    current, depth, buffer = None, 0, []
    outer = None   # level of the scope section the current numbered sub-sections belong to

    def flush():
        if current not in SUBJECTS or not buffer:
            return
        if current == 'deliverables':
            found[current].extend(_deliverable_lines(buffer))
        elif current == 'work':
            work, inputs = _work_items(buffer)
            found['work'].extend(work)
            found['interfaces'].extend(inputs)
        else:
            found[current].extend({'text': item['text'], 'page': item['page']} for item in _items(buffer))

    entries = list(_lines(pages))
    # A document that numbers its headings: an unnumbered line outside a scope subject is a cover
    # title, a revision-table cell or a definitions entry ("AIMS"), not a heading.
    numbered_document = sum(1 for _, raw, line in entries if HEADING_NUMBER.match(raw) and _is_heading(line, True)) >= 3
    for page, raw, line in entries:
        number = HEADING_NUMBER.match(raw)
        heading = _is_heading(line, bool(number))
        if heading and numbered_document and not number and current not in SUBJECTS:
            heading = None
        if heading:
            subject = _subject(heading)
            level = _level(number.group(1)) if number else 0
            if WEAK_HEADING.match(heading):
                if current:
                    continue   # "General" under a subject stays in that subject
                subject = 'background'
            # A sub-heading inside a subject is one of its items: deeper than the scope section it sits
            # in ("10.3 CIVIL" under "10.0 DETAILED SCOPE OF SERVICES", also after "10.1 SCOPE OF SERVICES").
            if subject is None and current and (not number or level > (outer if outer is not None else depth)):
                buffer.append((page, raw, line))
                continue
            flush()
            buffer = []
            if outer is None or level <= outer:
                outer = level if subject in SUBJECTS else None
            current, depth = subject, level
            if subject in SUBJECTS:
                headings.append({'heading': heading, 'subject': subject, 'page': page})
            continue
        if current:
            buffer.append((page, raw, line))
    flush()
    found['duration'] = [item for item in found['duration'] if PERIOD.search(item['text'])
                         or re.search(r'\b(?:duration|complet\w*|within|start|award|milestone)\b', item['text'], re.I)]

    # Subjects the document has no heading for: obligation sentences and stated periods.
    if not found['work'] or not found['deliverables'] or not found['duration']:
        for page, sentence in _sentences(pages):
            if not OBLIGATION.search(sentence):
                if not found['duration'] and PERIOD.search(sentence) and re.search(
                        r'\b(?:duration|complet\w*|within|period|schedule)\b', sentence, re.I):
                    found['duration'].append({'text': sentence, 'page': page})
                continue
            if re.search(rf'\b{PARTY}\b', sentence, re.I) and WORK_VERB.search(sentence):
                found['work'].append({'text': sentence, 'page': page})
            # A document named only as the rule the work follows ("services … in accordance with the
            # schedule agreed") is not a deliverable of the sentence.
            delivered = REFERENCE_PHRASE.sub('', sentence)
            if re.search(r'\b(?:submit|deliver|issue|provide|prepare)\b', delivered, re.I) and DELIVERABLE_NOUN.search(delivered):
                found['deliverables'].append({'text': sentence, 'page': page})
    found['deliverables'] = [item for item in found['deliverables'] if not re.search(
        r'\b(?:submit\s+(?:a\s+)?request\s+(?:to|for)|(?:read|write|user|system)\s+access\s+(?:to|for)|'
        r'medical\s+examinations?|submit\s+(?:the\s+)?(?:prices?|rates?))\b', item['text'], re.I)]
    for page, sentence in _sentences(pages):
        if not OBLIGATION.search(sentence) or re.search(r'\b(?:not required|shall not|optional)\b', sentence, re.I):
            continue
        for terms, name in _OUTPUTS:
            if all(re.search(term, sentence, re.I) for term in terms):
                found['deliverables'].append({'page': page, 'text': name, 'excerpt': sentence})
    for subject in SUBJECTS:
        found[subject] = _dedupe(found[subject])
    periods = []
    for item in found['duration']:
        if not re.search(r'\b(?:duration|complet\w*|contract\s+period|period\s+of|within|from\s+the\s+date)\b', item['text'], re.I):
            continue
        for match in PERIOD.finditer(item['text']):
            amount = match.group(1).casefold()
            amount = str(NUMBER_WORDS.get(amount, amount))
            unit = match.group(2).lower()
            unit = unit if unit.endswith('s') or amount != '1' else unit
            periods.append({'value': f"{amount} {unit if amount == '1' or unit.endswith('s') else unit + 's'}",
                            'page': item['page'], 'text': item['text'][:240]})
    found['periods'] = periods[:5]
    found['headings'] = headings
    return found


# --- packages (lots) defined inside one scope document --------------------------------------------

# "6.1 PACKAGE A – QRA AND RELATED STUDIES", "LOT 2: OFFSHORE FACILITIES", "Package 3 - Pipelines"
LOT_HEADING = re.compile(r'^\s*(?:\d{1,2}(?:\.\d{1,2}){0,3}\.?\s+)?(?P<kind>package|lot|work\s+package)\s+'
                         r'(?P<code>[A-Z]|\d{1,2})\s*(?:[-–—:.]\s*|\s+(?=[A-Z(]))(?P<title>\S.{2,110}?)\s*$', re.I)
LOT_ITEM = re.compile(r'^\s*(?P<code>[A-Z]{1,2}\d{1,3})(?:[.)]\s*|\s+|$)(?P<text>.*)$')
CONTINUES = re.compile(r'(?:\b(?:and|or|of|the|with|for|to|in|on|by|including|such\s+as|as)|[,/&(\-–])$', re.I)


def _lot_heading(raw, line):
    match = LOT_HEADING.match(line)
    if not match or not _is_heading(line, bool(HEADING_NUMBER.match(raw))):
        return None
    number = HEADING_NUMBER.match(raw)
    return {'kind': ' '.join(match['kind'].split()).title(), 'code': match['code'].upper(),
            'title': _clean(match['title']).strip(' .:'), 'level': _level(number.group(1)) if number else None}


def read_lots(pages):
    """([{'kind', 'code', 'title', 'items': [{'code', 'text', 'group', 'page'}]}], rest): the packages a
    scope document defines under its own headings ("PACKAGE A – …" to "PACKAGE E – …"), each with its
    listed services, and the document's other pages for read_scope. Fewer than two packages: ([], pages).

    A package runs to the next package heading; the last one to the next heading at its level or above,
    or (when its services are coded "A1", "A2" …) to the first paragraph that is not one of them."""
    entries = list(_lines([(page, text) for page, text in pages if str(text or '').strip()]))
    heads = [(index, found) for index, (_, raw, line) in enumerate(entries) if (found := _lot_heading(raw, line))]
    by_kind = {}
    for index, found in heads:
        by_kind.setdefault(found['kind'], []).append((index, found))
    heads = max(by_kind.values(), key=len, default=[])
    unique, codes = [], set()
    for index, found in heads:        # the first heading of each code (a later table title repeats it)
        if found['code'] not in codes:
            codes.add(found['code'])
            unique.append((index, found))
    if len(unique) < 2:
        return [], pages
    used, lots = set(), []
    for position, (start, found) in enumerate(unique):
        stop = unique[position + 1][0] if position + 1 < len(unique) else len(entries)
        lot = {'kind': found['kind'], 'code': found['code'], 'title': found['title'], 'items': [],
               'page': entries[start][0]}
        group, item, last = '', None, position + 1 == len(unique)
        used.add(start)
        for index in range(start + 1, stop):
            page, raw, line = entries[index]
            number = HEADING_NUMBER.match(raw)
            heading = _is_heading(line, bool(number))
            level = _level(number.group(1)) if number else None
            if last and heading and number and found['level'] is not None and level <= found['level']:
                break       # the next section of the document
            coded = LOT_ITEM.match(line)
            if item is not None and item['text'] and (line[:1].islower() or CONTINUES.search(item['text'])):
                item['text'] = f"{item['text']} {line}"        # "… Performance Standards PS1–" / "PS8 and …"
            elif coded and not number:
                item = {'code': coded['code'], 'text': coded['text'].strip(), 'group': group, 'page': page}
                lot['items'].append(item)
            elif item is not None and (not item['text'] or len(entries[index - 1][2]) >= 70) and not (heading and number):
                item['text'] = f"{item['text']} {line}".strip()   # the text of a code printed alone, or a wrapped line
            elif heading and number:
                group, item = HEADING_NUMBER.sub('', line).strip(), None
            elif last and lot['items']:
                break       # a paragraph after the last package's coded services
            elif not lot['items']:
                lot['items'].append(item := {'code': '', 'text': line, 'group': group, 'page': page})
            else:
                item = {'code': '', 'text': line, 'group': group, 'page': page}
                lot['items'].append(item)
            used.add(index)
        lot['items'] = [entry for entry in lot['items'] if len(entry['text']) >= 4]
        lots.append(lot)
    rest = {}
    for index, (page, raw, _) in enumerate(entries):
        if index not in used:
            rest.setdefault(page, []).append(raw)
    return lots, [(page, '\n'.join(lines)) for page, lines in rest.items()]


# --- rewriting a scope item as Rejlers' own statement (no AI) ----------------------------------

_QUALIFIER = r'(?:(?:successful|selected|specialized|specialised|engineering|main)\s+)?'
_LEAD = re.compile(rf'^\s*(?:the\s+)?{_QUALIFIER}(?:contractor|consultant|bidder|tenderer|vendor|service\s+provider|'
                   r'engineer|supplier)s?\s+(?:shall|must|will|is\s+(?:required|expected)\s+to|are\s+(?:required|expected)\s+to)'
                   r'\s+(?:also\s+)?', re.I)
# What the bid must contain or how bidders may bid is an instruction for the proposal, not work.
BID_INSTRUCTION = re.compile(
    r'\bas\s+part\s+of\s+(?:the\s+|its\s+|their\s+)?(?:technical|commercial)\s+(?:proposal|offer|bid)\b|'
    r'^(?:the\s+)?(?:bidders?|tenderers?)\s+(?:may|can|are\s+(?:invited|advised|encouraged|allowed))\b|'
    r'\bman[- ]?hours?\s*(?:/\s*daily\s+)?(?:rates?|accordingly)\b|\b(?:daily|hourly)\s+rates?\b|'
    r'(?:the\s+following|as\s+follows|below\s+format)\s*:?\s*$', re.I)
# A sentence's opening connective ("However, …", "In addition, also …") is not part of the action.
CONNECTIVE = re.compile(r'^(?:however|accordingly|in\s+general|in\s+addition|additionally|furthermore|moreover|'
                        r'therefore|hence)\s*,\s*(?:also\s+)?', re.I)
_OBLIGED = re.compile(rf'\b(?:the\s+)?{_QUALIFIER}(?:contractor|consultant|bidder|tenderer|vendor|service\s+provider)\s+'
                      r'(?:shall|must|will|is\s+required\s+to)\s+', re.I)
_PARTY_TERM = re.compile(r'\b(?:[Tt]he\s+)?(?:(?:SUCCESSFUL|SELECTED|SPECIALI[SZ]ED|ENGINEERING|MAIN)\s+)?'
                         r'(?:CONTRACTOR|CONSULTANT|BIDDER|TENDERER|SERVICE\s+PROVIDER)\b')   # "The CONTRACTOR" → "Rejlers"


ROLE_WORDS = {'senior', 'principal', 'lead', 'junior', 'chief', 'assistant', 'specialist', 'sub', 'subcontract',
              'independent', 'environmental', 'hse', 'safety', 'cfd', 'external', 'other', 'each', 'any', 'approved'}


def _party(match):
    """The defined party ("The CONSULTANT") as the company, but not a role or a kind of firm named with the
    same word ("Senior Consultant", "CFD consultant / subcontractor", "any CONSULTANT")."""
    before = re.search(r'([A-Za-z-]+)\s*$', match.string[:match.start()])
    kept = match.group(0)
    role = kept[:1] + kept[1:].lower() if kept.isupper() else kept     # "Senior CONSULTANT" → "Senior Consultant"
    if not re.match(r'[Tt]he\s', kept) and before and before.group(1).casefold().strip('-') in ROLE_WORDS:
        return role
    if re.match(r'\s*(?:/|,\s*(?:senior|principal|lead|junior|chief)\b|team|teams|lead|leads|engineer|positions?|rates?)\b',
                match.string[match.end():], re.I):
        return role
    return '\0'


def _proposal_terms(value, company):
    value = _PARTY_TERM.sub(_party, value).replace('\0', company)
    # Other firms named with the defined word in capitals ("sub-CONTRACTORS", "CONSULTANTS") read normally.
    value = re.sub(r'\b(?:SUB-?)?(?:CONTRACTORS|CONSULTANTS|SUBCONTRACTORS?)\b|\bsub-CONTRACTORS?\b',
                   lambda m: m.group(0).lower(), value)
    # The tender's "his"/"her" for the party: the proposal does not give the company a gender.
    value = re.sub(rf'(\b{re.escape(company)}\b[^.;]{{0,160}}?)\b(?:his|her)\b', r'\1their', value)
    value = re.sub(rf'(\b{re.escape(company)}\b[^.;]{{0,160}}?)\b(?:him|himself|herself)\b',
                   lambda m: m[1] + ('them' if m[0].endswith(('him', 'her')) else 'themselves'), value)
    if company.lower().endswith('s'):
        value = re.sub(rf'\b{re.escape(company)}([’\'])s\b', lambda m: company + m[1], value)
    value = re.sub(r'\blist of personals? (?:that|who) requires? (?=read and write access\b)',
                   'list of personnel who require ', value, flags=re.I)
    value = re.sub(r'\b(?:the )?ability to leverage group-wide synergies\b',
                   'group-wide standardization and coordination', value, flags=re.I)
    value = re.sub(r'\bby leveraging\b', 'using', value, flags=re.I)
    value = re.sub(r'\bleveraging\b', 'using', value, flags=re.I)
    return re.sub(r'\bshall\b', 'will', value)


def as_commitment(text, client, company='Rejlers'):
    """A work item restated as what Rejlers does: "The CONTRACTOR shall carry out X" → "Carry out X".
    Defined terms are written out (COMPANY → the client's name); returns '' for a sentence that is
    not an action (a definition, a heading)."""
    value = _clean(BULLET.sub('', HEADING_NUMBER.sub('', str(text or ''))))
    if BID_INSTRUCTION.search(value):
        return ''
    value = CONNECTIVE.sub('', value)
    if re.match(r'^the\s+scope\s+of\s+(?:work|services)\b[^,.]{0,40}\bshall\s+include\b', value, re.I):
        value = re.sub(r'^.*?\bshall\s+include\s+', '', value, count=1, flags=re.I)
    lead = _LEAD.match(value)
    if lead:
        value = CONNECTIVE.sub('', value[lead.end():])
        # The party is now the implied subject: its "his"/"her" is the company's ("their"), "he"/"him" the company.
        value = re.sub(r'\b(?:his|her)\b(?=\s+\w)', 'their', value)
        value = re.sub(r'\b(?:He|She)\b(?=\s+(?:will|shall|is|must)\b)|(?<=\bto )(?:him|her)\b', company, value)
    value = re.sub(r'^(?:shall|will)\s+include\s+(?:but\s+not\s+(?:necessarily\s+)?(?:be\s+)?limited\s+to\s+)?(?:the\s+following\s*:?\s*)?'
                   r'(?:to\s+)?', '', value, flags=re.I)
    value = re.sub(r'^to\s+(?=\w)', '', value)
    if re.match(r'(?:also\s+)?(?:note|be\s+aware|acknowledge|understand)\b', value, re.I):
        return ''   # "The CONSULTANT shall note that …" is a notice, not work
    if not lead and not WORK_VERB.match(value):
        inner = _OBLIGED.search(value)
        prefix = value[:inner.start()].rstrip(' ,') if inner else ''
        if inner and re.search(r'\b(?:' + '|'.join(ROLE_WORDS) + r')$', prefix, re.I):
            # "The Principal CONSULTANT shall act as …" is about a role: "The Principal Consultant will act as …"
            party = re.sub(r'^(?:the\s+)?|\s+(?:shall|must|will|is\s+required\s+to)\s+$', '', inner.group(0), flags=re.I)
            value = f'{prefix} {party.strip().capitalize()} will {value[inner.end():]}'
        elif inner and re.fullmatch(r'(?:accordingly|however|therefore|hence|thereafter|then|also|further)', prefix, re.I):
            value = value[inner.end():]      # "Accordingly selected CONSULTANT shall develop X" → "Develop X"
        elif inner and inner.start() < 160:
            # "Based on the data provided by COMPANY, the CONTRACTOR shall carry out X" keeps its condition.
            value = value[:inner.start()].rstrip(' ,') + (', ' if inner.start() else '') + value[inner.end():]
        elif NOT_ACTION.match(value) or not WORK_VERB.search(value[:40]):
            return ''
    value = re.sub(r'\b(?:COMPANY|OWNER|EMPLOYER|CLIENT|PURCHASER)\b', client, value)
    value = _proposal_terms(value, company)
    value = value.strip(' .;:')
    if re.match(rf'(?:the\s+)?(?:{re.escape(company)}\s+(?:is|are|will|shall)\s+not|{re.escape(client)}\s+(?:will|shall|may)\s)\b',
                value, re.I):
        return ''   # what Rejlers is not expected to do, or what the client does, is not a Rejlers commitment
    return (value[:1].upper() + value[1:]) if len(value) >= 8 else ''


def as_statement(text, client, company='Rejlers'):
    """A background or objective sentence in the proposal's terms (defined terms written out,
    "shall" as "will"); the document's facts stay as the document gives them."""
    value = _clean(BULLET.sub('', str(text or '')))
    value = re.sub(r'\b(?:COMPANY|OWNER|EMPLOYER|PURCHASER)\b', client, value)
    value = _proposal_terms(value, company)
    value = re.sub(rf'^(?:the\s+)?{re.escape(company)}\s+should\b', 'The tender recommends that ' + company,
                   value, flags=re.I)
    value = value.strip(' ;')
    if value and value[-1] not in '.!?:':
        value += '.'
    return value[:1].upper() + value[1:] if value else ''


_OUTPUTS = (
    ((r'\b(?:maintain|update|issue)\b', r'drawing (?:indexes|indices)', r'\bdisciplines?\b'), 'Drawing indexes by discipline'),
    ((r'\btransmittals?\b', r'\b(?:per|each|by) discipline\b', r'\b(?:separate|prepare|issue)\b'), 'Discipline-specific transmittals'),
    ((r'\bhard[- ]cop', r'native files', r'\bPDF', r'\b(?:include|issue|provide)\b'), 'Hard copies, native files and PDFs'),
    ((r'\b(?:include|submit|provide)\b', r'editable native files'), 'Editable native files'),
    ((r'revision history', r'verification reports', r'\b(?:maintain|submit|provide)'), 'Revision history and verification reports'),
    ((r'\bif\b', r'schedule (?:slippage|delay)', r'weekly reports?', r'\bsubmit'), 'Weekly recovery reports during schedule slippage'),
    ((r'\bsubmit\b', r'\b(?:list|register) of completed work\b'), 'Completed work register'),
    ((r'\bisometrics?\b', r'\b3D models?\b', r'\b2D\b', r'updated (?:BOM|bill of materials?)\b'),
     'New isometrics: 3D model, 2D drawing and updated bill of materials'),
    ((r'\b(?:list|register)\b', r'\bTIFF\b', r'\bPDF\b', r'\bfor approval\b'), 'TIFF/PDF conversion register for approval'),
    ((r'\bpresentation\b', r'\bfindings\b', r'\brecommendations\b'), 'Presentation of findings and recommendations'),
    ((r'\bclose[- ]*out\b', r'\bpresentation\b'), 'Closeout presentation'),
)


def deliverable_name(text):
    """A deliverables-list line as a deliverable name: the request verb and the party removed."""
    value = _clean(BULLET.sub('', str(text or '')))
    value = re.sub(r'^\d{1,2}(?:\.\d{1,2}){0,3}\.?\s+', '', value)   # its clause number ("3.10 The CONTRACTOR …")
    value = re.sub(rf'^(?:the\s+)?{_QUALIFIER}(?:contractor|consultant|bidder|tenderer|vendor|service\s+provider)?\s*'
                   r'(?:shall|must|will|to)?\s*(?:also\s+)?(?:prepare\s+and\s+)?(?:submit|deliver|provide|issue|prepare)\s+'
                   r'(?:the\s+following\s*:?\s*)?(?:the\s+|an?\s+|all\s+)?', '', value, flags=re.I)
    # "… to COMPANY" / "… to QAPCO, organized by …": the recipient is not part of the name ("to API 610" is)
    value = re.sub(r',?\s+to\s+(?:the\s+)?(?:(?:COMPANY|OWNER|CLIENT|EMPLOYER)\b|[A-Z]{3,}(?=\s*(?:,|$|\s+for\b))).*$',
                   '', value)
    # A timing or a cross-reference after the name is not part of it.
    value = re.sub(r'\s+(?:\d+\s+)?(?:calendar|working)\s+days?\b.*$|\s+(?:as\s+)?(?:required|described|defined)\s+'
                   r'(?:by|in)\s+(?:section|clause|item)\b.*$', '', value, flags=re.I)
    value = value.strip(' .;:')
    value = re.split(r'\s+and\s+(?:organi[sz]e|attend|conduct|arrange)\s+', value, maxsplit=1, flags=re.I)[0]
    # A requirement sentence names its deliverable before "shall" ("Monthly reports shall include …",
    # "All project drawings shall be updated … by the following:"); a pointer ("See Section 11",
    # "At close-out") names none.
    obligation = OBLIGATION.search(value)
    if obligation:
        value = re.sub(r'^(?:the|all|each|every)\s+', '', value[:obligation.start()].strip(' ,'), flags=re.I)
        if len(value.split()) < 2 or len(value.split()) > 8 or not DELIVERABLE_NOUN.search(value):
            return ''
    if re.search(r'\b(?:following|as\s+below|listed\s+below)\b', value, re.I) or len(value) < 4:
        return ''
    if re.match(r'(?:see|refer|at|with|within|after|before)\b', value, re.I):
        return ''
    # A long line keeps its name: up to a trailing clause (", together with …", ", organized by …"),
    # never inside a list of names, never inside a word.
    clause = re.search(r',\s+(?:including(?!\s+but\s+not)|together\s+with|using|organi[sz]ed|specifying|covering|which|where|'
                       r'based\s+on|in\s+accordance)\b', value)
    if len(value) > 90 and clause and DELIVERABLE_NOUN.search(value[:clause.start()]):
        value = value[:clause.start()]
    if len(value) > 200:
        value = value[:200].rsplit(' ', 1)[0].rstrip(' ,;')
    return value[:1].upper() + value[1:]
