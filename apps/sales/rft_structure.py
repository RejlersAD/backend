"""Extract the governing technical bid structure and bind it to a proposal revision."""
from copy import deepcopy
from pathlib import PurePosixPath
import re

from rest_framework.exceptions import ValidationError

from proposal_engine.precedence import source_rank, sort_key

TITLE = re.compile(r'\btechnical\s+bid\s+structure\b', re.I)
HEADING = re.compile(r'^\s*(?:appendix\s*[-–:]?\s*[\w.]+\s*[-–:]?\s*)?technical\s+bid\s+structure\s*$', re.I | re.M)
APPENDIX = re.compile(r'\bappendix\s*[-–:]?\s*([\w.]+)\s+technical\s+bid\s+structure', re.I)
NUMBER = re.compile(r'\s*(?:section\s+)?(\d+(?:\.\d+)*)[.)]?\s*$', re.I)
ENTRY = re.compile(r'^\s*(?:section\s+)?(\d+(?:\.\d+)*)(?:[.)]\s+|\s*[:–-]\s+)(\S.*)$', re.I)
RFT_NAME = re.compile(r'\brequest\s+for\s+tender\b|\bRFT\b', re.I)
CONDITION = re.compile(r'\s*\(([^()]*(?:if applicable|included for|only if|required when)[^()]*)\)\s*$', re.I)
CHANGE = re.compile(r'\b(replac\w*|amend\w*|revis\w*|supersed\w*|delet\w*|add\w*)\b', re.I)
ENCLOSURE = re.compile(r'\b(?:attached\s+document\s+named|attachment\s+titled)\s+(.+?)\.?$', re.I)
MAX_SECTIONS = 80


class RFTStructureError(ValidationError):
    def __init__(self, message):
        self.message = message
        super().__init__({'rft_structure': message})


def _clean(value):
    return ' '.join(str(value or '').split())


def _path(source):
    return source.get('source_path') or source.get('source_name') or ''


def _text(source):
    return '\n'.join(chunk['text'] for chunk in source.get('chunks') or [])


def _row(number, title, instruction, source, location):
    title, instruction = _clean(title), _clean(instruction)
    conditional = CONDITION.search(title)
    applicability = conditional.group(1) if conditional else ''
    if not applicability and re.search(r'\bif applicable\b|^in case\b', instruction, re.I):
        applicability = instruction
    if not applicability and instruction.rstrip('.').casefold() in ('n/a', 'not applicable'):
        applicability = instruction
    return {
        'number': number,
        'title': title[:conditional.start()] if conditional else title,
        'source_title': title,
        'parent': number.rpartition('.')[0],
        'instructions': instruction,
        'applicability': applicability,
        'source_key': source['source_key'],
        'source': _path(source),
        'location': location,
    }


def _table_rows(table, source, location, previous=None):
    rows = list(previous or [])
    parent = rows[-1]['parent'] or rows[-1]['number'] if rows else ''
    for values in table:
        cells = [_clean(cell) for cell in values]
        if len(cells) < 2:
            continue
        match = NUMBER.fullmatch(cells[0])
        if match and cells[1]:
            number = match[1]
            rows.append(_row(number, cells[1], ' '.join(cells[2:]), source, location))
            parent = number
        elif parent and not cells[1]:
            child = ENTRY.match(' '.join(cells[2:]).strip())
            if child:
                if cells[0]:
                    parent_row = next(row for row in reversed(rows) if row['number'] == parent)
                    parent_row['instructions'] = _clean(f"{parent_row['instructions']} {cells[0]}")
                number = child[1] if '.' in child[1] else f'{parent}.{child[1]}'
                rows.append(_row(number, child[2], '', source, location))
    return rows


def _text_rows(source):
    """Read numbered outlines in a text document or a text-only numbered PDF."""
    started, rows = False, []
    for chunk in source.get('chunks') or []:
        for line in chunk['text'].splitlines():
            if HEADING.fullmatch(line):
                started = True
                continue
            if not started:
                continue
            if re.match(r'^\s*appendix\b', line, re.I):
                return rows
            match = ENTRY.match(line)
            if match:
                title, _, instructions = match[2].partition(' | ')
                rows.append(_row(match[1], title, instructions, source, chunk['location']))
            elif rows and line.strip() and re.match(r'^\s*(?:instruction|applicability)\s*:', line, re.I):
                last = rows[-1]
                instructions = ' '.join(filter(None, (last['instructions'], line.split(':', 1)[1])))
                rows[-1] = _row(last['number'], last['source_title'], instructions, source, last['location'])
    return rows


def _extract(source, read_pdf):
    import pymupdf

    data = read_pdf(source)
    if data is not None:
        try:
            with pymupdf.open(stream=data, filetype='pdf') as document:
                started, rows = False, []
                for index, page in enumerate(document, 1):
                    text = page.get_text()
                    if HEADING.search(text):
                        started = True
                    elif rows and re.search(r'(?m)^\s*APPENDIX\s+\d+', text, re.I):
                        break
                    if started:
                        for table in page.find_tables().tables:
                            rows = _table_rows(table.extract(), source, f'Page {index}', rows)
                if rows:
                    return rows
        except (RuntimeError, ValueError) as error:
            raise RFTStructureError(f'Could not read the governing structure in {_path(source)}.') from error
    return _text_rows(source)


def _validate(rows):
    if not 1 <= len(rows) <= MAX_SECTIONS:
        raise RFTStructureError('The technical bid structure is empty or exceeds 80 sections.')
    seen, active_path = set(), []
    for row in rows:
        number, parent = row['number'], row['parent']
        if (number in seen or (parent and parent not in active_path)
                or not row['title'] or len(row['title']) > 200 or len(number) > 24):
            raise RFTStructureError(f'Invalid, duplicate or out-of-order technical bid section {number}.')
        seen.add(number)
        depth = number.count('.')
        active_path[depth:] = [number]
    return rows


def _governing(sources, correction):
    candidates = [source for source in sources
                  if source_rank(_path(source))['tier'] < 3
                  and RFT_NAME.search(PurePosixPath(_path(source).replace('\\', '/')).name)]
    if correction:
        candidates = [source for source in candidates if source['source_key'] == correction['governing_source_key']]
    else:
        marked = [source for source in candidates if TITLE.search(_text(source))]
        candidates = marked or candidates
    unique = {}
    for source in candidates:
        identity = source.get('sha256') or _text(source)
        unique.setdefault(identity or source['source_key'], source)
    if len(unique) != 1:
        names = ', '.join(_path(source) for source in list(unique.values())[:4])
        raise RFTStructureError(
            f'Multiple selected governing RFT versions ({names}). Select one version.'
            if candidates else 'No selected governing RFT was identified. Select the Request for Tender document.')
    return next(iter(unique.values()))


def extract_structure(sources, read_pdf, *, correction=None, snapshot=''):
    governing = _governing(sources, correction)
    text = _text(governing)
    appendix = APPENDIX.search(text)
    appendix_number = appendix[1] if appendix else ''
    target = re.compile(rf'\bappendix\s*[-–:]?\s*{re.escape(appendix_number)}\b', re.I) if appendix else None
    amendments = []
    for source in sources:
        body = _text(source)
        rank = source_rank(_path(source), body)
        if rank['tier'] < 3:
            continue
        # A bulletin's mere mention of an appendix is not an instruction to change it.
        for chunk in source.get('chunks') or []:
            for match in (TITLE.finditer(chunk['text']) if not target else
                          re.finditer(f'{TITLE.pattern}|{target.pattern}', chunk['text'], re.I)):
                context = chunk['text'][max(0, match.start() - 200):match.end() + 160]
                if CHANGE.search(context):
                    amendments.append((sort_key(rank), source, rank['label'], bool(
                        re.search(r'\breplac\w*|supersed\w*|in lieu of|in its entirety', context, re.I))))
                    break
            else:
                continue
            break
    amendments.sort(key=lambda item: item[0])
    effective = governing
    if correction:
        by_key = {source['source_key']: source for source in sources}
        eligible = {governing['source_key'], *(item[1]['source_key'] for item in amendments)}
        rows = []
        for item in correction['sections']:
            source = by_key.get(item['source_key'])
            if (source is None or item['source_key'] not in eligible
                    or item['location'] not in {chunk['location'] for chunk in source['chunks']}):
                raise RFTStructureError('Every corrected section must cite a readable location in the selected RFT or amendment.')
            rows.append(_row(item['number'], item['title'], item['instructions'], source, item['location']))
        if amendments and amendments[0][1]['source_key'] not in {row['source_key'] for row in rows}:
            raise RFTStructureError('The correction must cite the highest-authority structure amendment.')
    else:
        if amendments:
            _, effective, authority, replacement = amendments[0]
            if not replacement or (len(amendments) > 1 and amendments[1][0] == amendments[0][0]):
                raise RFTStructureError(f'{authority} modifies the Technical Bid Structure. Confirm the amended rows in a reviewed correction.')
        rows = _extract(effective, read_pdf)
        if not rows:
            raise RFTStructureError(f'Technical Bid Structure could not be extracted from {_path(effective)}. '
                                    'Supply a reviewed correction citing the source.')
    rows = _validate(rows)
    for row in rows:
        enclosure = ENCLOSURE.search(row['title'])
        if enclosure:
            match = [source for source in sources if PurePosixPath(_path(source).replace('\\', '/')).stem.casefold()
                     == enclosure[1].casefold()]
            by_content = {source.get('sha256') or _text(source): source for source in match}
            if len(by_content) != 1:
                raise RFTStructureError(f"Section {row['number']} requires a single selected {enclosure[1]} attachment.")
            source = next(iter(by_content.values()))
            row['instruction_source'] = {'source_key': source['source_key'], 'source': _path(source),
                                         'location': source['chunks'][0]['location']}
    return {'outline': OUTLINE_REVISION, 'snapshot': snapshot, 'rft_source': governing['source_key'], 'appendix': appendix_number,
            'amendments': [{'source_key': source['source_key'], 'authority': authority}
                           for _, source, authority, _ in amendments], 'sections': rows}


def validate_correction(value, snapshot):
    """Validate the reviewer command before the job records it."""
    fields = {'snapshot', 'governing_source_key', 'reason', 'sections'}
    if (not isinstance(value, dict) or set(value) != fields or value['snapshot'] != snapshot
            or not isinstance(value['governing_source_key'], str)
            or not isinstance(value['reason'], str) or not 1 <= len(value['reason'].strip()) <= 500
            or not isinstance(value['sections'], list) or not 1 <= len(value['sections']) <= MAX_SECTIONS):
        raise RFTStructureError('Provide the current source snapshot, governing RFT key, reason and corrected sections.')
    sizes = {'number': 24, 'title': 200, 'instructions': 3000, 'source_key': 100, 'location': 120}
    for item in value['sections']:
        if (not isinstance(item, dict) or set(item) != set(sizes)
                or any(not isinstance(item[key], str) or '\x00' in item[key] or len(item[key]) > limit
                       for key, limit in sizes.items())
                or not re.fullmatch(r'\d+(?:\.\d+)*', item['number'])):
            raise RFTStructureError('Each correction row requires a number, exact title, instructions, source key and location.')
    return value


def correction_sources(sources):
    return [{'key': source['source_key'], 'name': source.get('source_name') or _path(source)}
            for source in sources if RFT_NAME.search(PurePosixPath(_path(source).replace('\\', '/')).name)
            or source_rank(_path(source))['tier'] >= 3]


# This maps subject matter to existing handlers. Titles, numbers and order come from the RFT.
HANDLERS = (
    ('qs', r'qualification|deviation'),
    ('compliance', r'compliance matrix'),
    ('experience', r'experience|references'),
    ('resources', r'organi[sz]ation|^resources'),
    ('personnel', r'key personnel|curriculum vitae|\bcvs?\b'),
    ('subcontractors', r'subcontract|specialist services'),
    ('schedule', r'project control|schedule|programme|milestones'),
    ('hse', r'\bhse\b|health.{0,24}safety'),
    ('quality', r'quality|value improvement'),
    ('execution', r'methodology|method statement|execution strategy|scope of services'),
)
HANDLER_PATTERNS = dict(HANDLERS)
# 2: named key personnel, and previous experience / proposed subcontractors kept under the methodology
# section when the RFT outline omits them. Stored outlines without it keep their original reading.
OUTLINE_REVISION = 2


def same_outline(first, second):
    """Equal RFT outlines, ignoring the drafting revision (a section rebuild adopts the current one)."""
    strip = lambda value: {k: v for k, v in (value or {}).items() if k != 'outline'}  # noqa: E731
    return strip(first) == strip(second)


def _bid_input(key, heading, purpose):
    """A part answered from bid-team inputs; drafts never invent names, firms or dates."""
    return {'key': key, 'heading': heading, 'keywords': heading.split(),
            'guidance': f'{purpose}. Never invent names, companies, qualifications or dates: write an '
                        '"[Insert ...]" field for every value the tender and approved company sources do not state.'}


def structure_config(base, structure):
    """Use the extracted outline as the assembly plan; retain company formatting and writers."""
    if structure is None:
        return base  # immutable versions generated before RFT-driven outlines
    cfg = deepcopy(base)
    bid_inputs = structure.get('outline', 1) >= 2
    handlers = {item['key']: item for item in cfg['sections']}
    sections = [handlers[key] for key in ('cover', 'letter', 'toc')]
    sections[1]['evidence'] = ['Historical technical submission letter (internal reference)']
    keys = {}
    parents = {row['parent'] for row in structure['sections']}
    for row in structure['sections']:
        role = next((key for key, pattern in HANDLERS if re.search(pattern, row['title'], re.I)), '')
        if row['number'] in parents:
            entry = {'kind': 'divider'}
            role = ''
        elif role == 'personnel' and bid_inputs:   # named nominees, not available disciplines (V23 review)
            entry = {'kind': 'authored', 'parts': [_bid_input('key_personnel', 'KEY PERSONNEL',
                     'List each nominee with role, name, qualifications, experience, location, availability '
                     'and CV reference')], 'evidence': ['Key personnel list', 'Key personnel CVs']}
        elif role == 'personnel':
            entry = {'kind': 'evidence', 'evidence': ['Key personnel list', 'Key personnel CVs']}
        elif role == 'quality':
            part = next(p for p in handlers['execution']['parts'] if p['key'] == 'quality')
            entry = {'kind': 'authored', 'parts': [deepcopy(part)], 'evidence': ['Applicable quality evidence']}
        elif role in handlers and handlers[role]['kind'] != 'not_applicable':
            entry = deepcopy(handlers[role])
        else:
            entry = {'kind': 'authored', 'parts': []}
        key = role if role and role not in keys.values() else 'rft-' + row['number'].replace('.', '-')
        if entry['kind'] == 'authored' and not entry.get('parts'):
            entry['parts'] = [{'key': key, 'heading': row['title'], 'keywords': row['title'].split(),
                               'guidance': 'Answer the applicable tender instructions using the cited tender sources.'}]
            if bid_inputs:
                # Answered from the RFT row itself: its applicability and basis, and Rejlers' position.
                entry['parts'][0]['rft_row'] = row
            cfg['deterministic']['clauses'][key] = re.escape(row['title'])
        if role == 'execution' and any(re.search(r'quality|value improvement', other['title'], re.I)
                                       for other in structure['sections']):
            entry['parts'] = [part for part in entry['parts'] if part['key'] != 'quality']
        if role == 'execution':
            entry['evidence'] = ['Relevant project references and proposed subcontractor evidence, where applicable']
            # Company sections the RFT outline does not name keep their content under its methodology
            # section instead of disappearing (V23 review; Q-101505 Rev 0 2.1 and 2.5).
            added = []
            if bid_inputs and not any(re.search(HANDLER_PATTERNS['experience'], other['title'], re.I) for other in structure['sections']):
                added.append(_bid_input('experience_reference', 'PREVIOUS EXPERIENCE',
                                        'Point to the enclosed experience list and reference list'))
            if bid_inputs and not any(re.search(HANDLER_PATTERNS['subcontractors'], other['title'], re.I) for other in structure['sections']):
                added.append(_bid_input('subcontractors', 'PROPOSED SUBCONTRACTORS',
                                        'State the proposed subcontractors or that none are proposed'))
            appendix = next((index for index, part in enumerate(entry['parts'])
                             if part['key'].startswith('appendix') or part['key'] == 'deliverables'), len(entry['parts']))
            entry['parts'][appendix:appendix] = added
        keys[row['number']] = key
        entry.update(key=key, number=row['number'], title=row['title'], parent=keys.get(row['parent']),
                     depth=row['number'].count('.') + 1, rft=row, evidence_role=role or key)
        sections.append(entry)
    cfg['sections'] = sections
    cfg['rft_driven'] = True
    cfg['governing_rft_source'] = structure.get('rft_source')
    return cfg
