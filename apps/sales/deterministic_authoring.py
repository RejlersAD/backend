"""Technical proposal drafting without AI (DEC-TP-001, "deterministic" author mode).

Every block is either approved Rejlers wording (standard_content.json), the tender's own words
quoted with their citation, or a marked placeholder for the proposal engineer. Nothing is
paraphrased, summarised or invented, so the result is traceable but reads as "company standard
plus tender extracts": each drafted part is flagged EDITORIAL_REVIEW_REQUIRED.
"""
from __future__ import annotations

import re

from .technical_proposal_authoring import finding, package_register, _register_title

MAX_CLAUSE_CHARS = 2200
MAX_QUOTED_REQUIREMENTS = 10
MAX_DELIVERABLES = 80
NUMBERED_HEADING = re.compile(r'^\s*(?:\d{1,2}(?:\.\d{1,2}){0,3}\.?|[A-H]\.)\s+[A-Z][^\n]{2,90}$')
LIST_MARK = re.compile(r'^\s*(?:[•\-–o▪●■]|\(?[a-z]\)|\(?[ivx]{1,4}\)|\d{1,3}[.)])\s+')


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


# --- parts ------------------------------------------------------------------------------------

def _standard_part(part, standard, pool, det):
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
    requirements = [item for item in pool if item.get('requirement') and item.get('primary')
                    and categories & set(item.get('categories') or [])][:MAX_QUOTED_REQUIREMENTS]
    if requirements:
        blocks.append({'type': 'heading', 'level': 2, 'text': 'Tender requirements for this part'})
        blocks.append({'type': 'bullets', 'text': 'Rejlers will comply with the following tender requirements (quoted):',
                       'items': [item['text'] for item in requirements], 'citations': [item['id'] for item in requirements]})
    return blocks, {item['id'] for item in items} | {item['id'] for item in requirements}


def _package_parts(part, pool, det, label):
    """Scope or deliverables per tender package, quoted from each package's own documents."""
    findings, blocks, cited = [], [], set()
    register = package_register(pool)
    if not register:
        return [placeholder('the scope packages; no SOW/TOR folder structure was found in the tender')], set(), [
            finding('WARN', 'TENDER_CLAUSE_NOT_FOUND', f'{label}: the tender has no scope package folders')], []
    clauses = det['package_clauses'] if part['key'] != 'deliverables' else {'Deliverables': det['clauses']['deliverables']}
    for number, entry in enumerate(register, 1):
        title = _register_title(entry)
        blocks.append({'type': 'heading', 'level': 2, 'text': f'SCOPE {number}: {title.upper()}'})
        documents = {}
        for item in entry['items']:
            if not item.get('requirement'):
                documents.setdefault(item.get('source_path') or item.get('source') or '', []).append(item)
        for heading, pattern in clauses.items():
            clause, source = None, ''
            for source, items in documents.items():
                clause = find_clause(items, pattern)
                if clause:
                    break
            if part['key'] == 'deliverables':
                if clause:
                    rows = deliverable_rows(clause[1], det['disciplines'])
                    if rows:
                        blocks.append({'type': 'table', 'text': '', 'columns': ['Sr. No', 'Deliverable Title', 'Remarks'],
                                       'rows': rows, 'citations': clause[2]})
                        cited |= set(clause[2])
                        continue
                blocks.append(placeholder(f'the deliverables of scope {number}; no deliverables clause was found'))
                findings.append(finding('WARN', 'TENDER_CLAUSE_NOT_FOUND',
                                        f'{label} – scope {number}: no deliverables clause in the package documents'))
                continue
            blocks.append({'type': 'heading', 'level': 3, 'text': heading})
            if clause:
                blocks += quote_clause(clause, source)
                cited |= set(clause[2])
            else:
                blocks.append(placeholder(f'{heading.lower()} of scope {number}; the tender has no such clause'))
                findings.append(finding('WARN', 'TENDER_CLAUSE_NOT_FOUND',
                                        f'{label} – scope {number}: no "{heading}" clause in the package documents'))
    packages = [{'title': _register_title(entry), 'key': entry['key'],
                 'citations': [i['id'] for i in entry['items'][:2]], 'items': entry['items']} for entry in register]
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
    groups = {}
    for item in items[:MAX_DELIVERABLES]:
        name = next((discipline for discipline, pattern in disciplines.items() if re.search(pattern, item, re.I)),
                    'General')
        groups.setdefault(name, []).append(item)
    order = list(disciplines) + ['General']
    rows = []
    for letter, name in zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', [n for n in order if n in groups]):
        rows.append([f'{letter}.', name, ''])
        rows += [[str(index), item, ''] for index, item in enumerate(groups[name], 1)]
    return rows


def _clause_part(part, pool, det, label):
    pattern = (det.get('clauses') or {}).get(part['key'])
    if pattern:
        for source, items in _primary_documents(pool):
            clause = find_clause(items, pattern)
            if clause:
                return quote_clause(clause, source), set(clause[2]), []
    planning = [item for item in pool if item.get('kind') == 'planning']
    if part['key'] == 'schedule' and planning:
        return ([{'type': 'paragraph', 'text': planning[0]['text'], 'citations': [planning[0]['id']]}],
                {planning[0]['id']}, [])
    return [placeholder(f'the {label.lower()} part; the tender has no matching clause')], set(), [
        finding('WARN', 'TENDER_CLAUSE_NOT_FOUND', f'{label}: no matching tender clause was found')]


def draft_part_deterministic(part, pool, standard, facts, config):
    """Draft one part without AI. Returns {'blocks', 'cited', 'findings'} like draft_part."""
    det = config.get('deterministic') or {}
    label = part['heading']
    findings = [finding('INFO', 'DRAFTED_WITHOUT_AI', f'{label}: assembled from approved company text and quoted '
                                                      f'tender clauses (no AI)')]
    if part.get('mode') == 'packages':
        blocks, cited, extra, packages = _package_parts(part, pool, det, label)
        facts.setdefault('_scope_packages', ({'status': 'completed', 'register': True}, packages))
    elif part.get('standard'):
        blocks, cited = _standard_part(part, standard, pool, det)
        extra = [] if blocks else [finding('WARN', 'TENDER_CLAUSE_NOT_FOUND', f'{label}: no approved standard text')]
        if not blocks:
            blocks = [placeholder(label.lower())]
    else:
        blocks, cited, extra = _clause_part(part, pool, det, label)
    findings += extra
    findings.append(finding('WARN', 'EDITORIAL_REVIEW_REQUIRED',
                            f'{label}: written without AI from company standard text and quoted tender clauses; '
                            f'edit it into the proposal\'s own words before submission'))
    return {'blocks': blocks, 'cited': cited, 'findings': findings}
