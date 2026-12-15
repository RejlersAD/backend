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
# A tender that orders its technical submission in a numbered "Notes to Tenderer – Tenderer Data
# Requirement" table (QAPCO RFQ P05-01-216) instead of an ADNOC "Technical Bid Structure".
SUBMISSION_ORDER = re.compile(r'\btenderer\s+data\s+requirements?\b|'
                              r'\bset\s+the\s+technical\s+submission\s+in\s+the\s+(?:below|following)\s+order\b', re.I)
SUBMISSION_FORM = 'submission_order'
# A governing tender document found by its folder ("02_RFT/…") or its own content when no file
# name says RFT; "_" is a word character, so \bRFT\b alone misses "02_RFT".
RFT_PATH = re.compile(r'(?:^|[/\\\s_\-])(?:RFT|RFQ|request\s+for\s+(?:tender|quotation))(?=$|[/\\\s_\-.])', re.I)
INVITATION = re.compile(r'\binvitation\s+to\s+tender\b|\binstructions\s+to\s+tenderers?\b', re.I)
# Instructions-to-Tenderer clauses ("IT.12") that require documents outside the submission table.
INSTRUCTION_CLAUSE = re.compile(r'\bIT\.\s?\d+\b')
FRONT_DOCUMENTS = (
    ('nda', 'Signed Non-Disclosure Agreement (NDA)', r'\bsigned\s+copy\s+of\s+NDA\b|\bsigned\s+NDA\b', 'tender_forms'),
    ('dpa', 'Signed Data Processing Appendix (DPA)', r'\bNDA\s+and\s+DPA\b|\bsigned\s+DPA\b', 'tender_forms'),
    ('authority', 'Delegation letter / Power of Attorney for the authorised signatory',
     r'\bdelegation\s+letter\b', 'company_documents'),
    ('hse_acknowledgement', 'Signed acknowledgement of awareness of the HSE procedures',
     r'\backnowledgement\s+of\s+awareness\b', 'tender_forms'),
)
# Subject matter of a submission-order row or sub-part -> handler, checked before HANDLERS.
# `confirmation` is a compliance statement only (QAPCO items 8, 15, 22, 23), never a quality or
# visit item; titles, numbers and order still come from the tender.
SUBMISSION_HANDLERS = (
    ('confirmation', r'^(?:to\s+)?confirm\b|\bconfirmation\s+letter\b|\bwritten\s+confirmation\b'),
    ('office_visit', r'\bwill\s+visit\b|\bvisit\s+the\s+bidder'),
    ('tender_forms', r'secrecy\s+declaration|form\s+of\s+acknowledg|\bNDA\b|\bDPA\b|non-disclosure|'
                     r'acknowledgement\s+of\s+awareness|un-?priced\s+commercial'),
    ('company_documents', r'commercial\s+registration|computer\s+card|tax\s+card|owner\s+details|bank\s+details|'
                          r'power\s+of\s+attorney|delegation\s+letter|financial\s+statement|audited'),
    ('drawing_samples', r'samples\s+of\s+(?:different\s+)?drawings|qualified\s+samples'),
    ('personnel', r'\bresumes?\b|curriculum\s+vitae|\bcvs?\b|key\s+personnel'),
)
# Distinct submissions named inside one row ("…execution plan, master schedule, assumption list…"):
# a row naming two or more becomes sub-parts, each with its own handler, in the tender's order.
SUB_PARTS = (
    ('hse', 'HSE questionnaire', r'\bHSE\s+Questionnaires?\b'),
    ('hse', 'Company HSE plan and procedures', r'\bcompany\s+HSE\s+plan\b'),
    ('hse', 'Project-specific HSE plan', r'\bproject\s+specific\s+HSE\s+plan\b'),
    ('execution', 'Project execution plan', r'\bproject\s+execution\s+plan\b'),
    ('schedule', 'Master schedule', r'\bmaster\s+schedule\b'),
    ('bid_input', 'Assumption list', r'\bassumptions?\s+list\b'),
    ('deliverables', 'Project deliverables', r'\bproject\s+deliverables\b'),
    ('tender_forms', 'ICS security checklist', r'\bICS\s+security\s+check\s*list\b'),
)
LETTERED = re.compile(r'(?:^|\s)([a-h])\)\s+')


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


def _short_title(text, limit=150):
    """A section title from a long submission-table description: its first clause without
    parenthetical notes ("Copy of Bank details …, signed and stamped by the bank officials
    (beneficiary …) - Mandatory requirement." -> "Copy of Bank details …, signed and stamped by the
    bank officials"). The full description stays in the row's instructions."""
    text = _clean(text)
    head = re.split(r'\.\s|:\s|\s[-–]\s|\s//\s', text, maxsplit=1)[0]
    head = _clean(re.sub(r'\s*[(\[][^()\[\]]*[)\]]', '', head)).rstrip(' .,;:')
    if len(head) > limit:
        head = head[:limit].rsplit(' ', 1)[0].rstrip(' .,;:') + '…'
    return head or text[:limit]


def _submission_row(number, description, source, location):
    row = _row(number, _short_title(description), description, source, location)
    row['source_title'] = _clean(description)
    return row


def _table_rows(table, source, location, previous=None, submission=False):
    rows = list(previous or [])
    parent = rows[-1]['parent'] or rows[-1]['number'] if rows else ''
    for values in table:
        cells = [_clean(cell) for cell in values]
        if len(cells) < 2:
            continue
        match = NUMBER.fullmatch(cells[0])
        if match and cells[1] and submission:
            # "S.N | Description | Submitted Yes | No | Remarks": the description is the requirement.
            rows.append(_submission_row(match[1], cells[1], source, location))
        elif submission:
            continue
        elif match and cells[1]:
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


def _list_format(paragraph, numbering):
    """Word's automatic list format of a top-level list paragraph ('decimal', 'bullet', …), else None.

    Word keeps list numbers out of the paragraph text, so "2.1 Previous Experience" reads as
    "Previous Experience"; the list definition says whether the paragraph is numbered.
    """
    def num_pr(element):
        ppr = element.pPr if element is not None else None
        return ppr.numPr if ppr is not None else None

    numbered = num_pr(paragraph._p)
    if numbered is None and paragraph.style is not None:
        numbered = num_pr(paragraph.style.element)
    if numbered is None or numbered.numId is None or not numbered.numId.val:
        return None
    level = numbered.ilvl.val if numbered.ilvl is not None else 0
    if level or numbering is None:
        return None if level else 'decimal'
    abstract = numbering.xpath(f'./w:num[@w:numId="{numbered.numId.val}"]/w:abstractNumId/@w:val')
    formats = numbering.xpath(f'./w:abstractNum[@w:abstractNumId="{abstract[0]}"]/w:lvl[@w:ilvl="0"]/w:numFmt/@w:val'
                              ) if abstract else []
    return formats[0] if formats else 'decimal'


def _docx_table_rows(table, numbering, source, location):
    """The structure table of a Word RFT: "Section N | Title | Instructions" rows, with the
    sub-sections of a section as numbered list paragraphs in the instructions column
    (the layout the PDF reader sees as "2.1 …" rows)."""
    rows, parent, counters = [], '', {}
    for table_row in table.rows:
        cells = list(table_row.cells)
        texts = [_clean(cell.text) for cell in cells]
        if len(cells) < 2:
            continue
        match = NUMBER.fullmatch(texts[0])
        if match and texts[1]:
            parent = match[1]
            rows.append(_row(parent, texts[1], '', source, location))
            target = rows[-1]
        elif parent and not texts[0] and not texts[1]:
            target = next(row for row in reversed(rows) if row['number'] == parent or row['parent'] == parent)
        else:
            continue
        seen = set()
        for cell in cells[2:]:
            if id(cell._tc) in seen:   # a merged cell repeats across the columns it spans
                continue
            seen.add(id(cell._tc))
            for paragraph in cell.paragraphs:
                text = _clean(paragraph.text)
                if not text:
                    continue
                typed = ENTRY.match(text)
                if typed or _list_format(paragraph, numbering) not in (None, 'bullet', 'none'):
                    if typed:
                        number = typed[1] if '.' in typed[1] else f'{parent}.{typed[1]}'
                        text = typed[2]
                        counters[parent] = int(number.rsplit('.', 1)[1])
                    else:
                        counters[parent] = counters.get(parent, 0) + 1
                        number = f'{parent}.{counters[parent]}'
                    rows.append(_row(number, text, '', source, location))
                    target = rows[-1]
                else:
                    index = rows.index(target)
                    rows[index] = target = _row(target['number'], target['source_title'],
                                                f"{target['instructions']} {text}", source, location)
    return rows


def _docx_rows(data, source):
    """Read the Technical Bid Structure table from a Word RFT: the first table after the heading."""
    import io
    import zipfile

    from docx import Document
    from docx.opc.exceptions import PackageNotFoundError
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from lxml.etree import XMLSyntaxError

    location = next((chunk['location'] for chunk in source.get('chunks') or [] if HEADING.search(chunk['text'])),
                    'document')
    try:
        document = Document(io.BytesIO(data))
        try:
            numbering = document.part.numbering_part.element
        except (KeyError, NotImplementedError):
            numbering = None
        started = False
        for element in document.element.body.iterchildren():
            if element.tag == qn('w:p'):
                text = _clean(Paragraph(element, document._body).text)
                if HEADING.fullmatch(text):
                    started = True
                elif started and re.match(r'^appendix\b', text, re.I):
                    return []
            elif started and element.tag == qn('w:tbl'):
                rows = _docx_table_rows(Table(element, document._body), numbering, source, location)
                if rows:
                    return rows
    except (PackageNotFoundError, zipfile.BadZipFile, KeyError, ValueError, XMLSyntaxError) as error:
        raise RFTStructureError(f'Could not read the governing structure in {_path(source)}.') from error
    return []


def _submission_rows(document, source):
    """The numbered submission table: it starts on the page carrying the form heading and ends at the
    first later page without it, so the HSE questionnaire's own numbered rows that follow, and the
    "Important Notes and conditions" printed outside the table, are never read as sections."""
    rows = []
    for index, page in enumerate(document, 1):
        marked = SUBMISSION_ORDER.search(page.get_text())
        if rows and not marked:
            break
        if marked:
            for table in page.find_tables().tables:
                rows = _table_rows(table.extract(), source, f'Page {index}', rows, submission=True)
    return rows


def _extract(source, read_pdf, read_docx=None, form=''):
    import pymupdf

    data = read_pdf(source)
    if data is not None and form == SUBMISSION_FORM:
        try:
            with pymupdf.open(stream=data, filetype='pdf') as document:
                return _submission_rows(document, source)
        except (RuntimeError, ValueError) as error:
            raise RFTStructureError(f'Could not read the governing structure in {_path(source)}.') from error
    if form == SUBMISSION_FORM:
        return []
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
    data = read_docx(source) if read_docx is not None else None
    if data is not None:
        rows = _docx_rows(data, source)
        if rows:
            return rows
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


def _tender_document(source):
    """A governing-tender candidate without "RFT" in its file name: in an RFT folder or itself an
    invitation / instructions to tenderer (QAPCO's binder is "02_RFT/TD Drawings.pdf")."""
    return (source_rank(_path(source))['tier'] < 3
            and bool(RFT_PATH.search(_path(source).replace('\\', '/')) or INVITATION.search(_text(source)[:20000])))


def _governing(sources, correction):
    candidates = [source for source in sources
                  if source_rank(_path(source))['tier'] < 3
                  and RFT_NAME.search(PurePosixPath(_path(source).replace('\\', '/')).name)]
    named = bool(candidates)
    if not named:
        candidates = [source for source in sources if _tender_document(source)]
    if correction:
        candidates = [source for source in candidates if source['source_key'] == correction['governing_source_key']]
    elif named:
        marked = [source for source in candidates if TITLE.search(_text(source))]
        candidates = marked or candidates
    else:
        # Found by folder or content only: it must itself carry a recognised structure.
        candidates = [source for source in candidates
                      if TITLE.search(_text(source)) or SUBMISSION_ORDER.search(_text(source))]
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


def _validate_order(rows):
    """A submission table is numbered 1..N without gaps or duplicates; anything else (a row lost
    across a page break, a note read as a row) needs a reviewed correction."""
    numbers = [row['number'] for row in rows]
    expected = [str(value) for value in range(1, len(rows) + 1)]
    if numbers != expected:
        missing = sorted(set(expected) - set(numbers), key=int)
        duplicates = sorted({number for number in numbers if numbers.count(number) > 1})
        detail = '; '.join(filter(None, (f"missing {', '.join(missing)}" if missing else '',
                                         f"repeated {', '.join(duplicates)}" if duplicates else '',
                                         'out of order' if not missing and not duplicates else '')))
        raise RFTStructureError(f'The submission order table is not numbered 1 to {len(rows)} ({detail}). '
                                'Supply a reviewed correction citing the source.')
    return rows


def _classify(text, part=False):
    """Handler for a submission row or sub-part; 'bid_input' when no handler covers it."""
    if part:
        found = [(match.start(), handler) for handler, _, pattern in SUB_PARTS
                 for match in [re.search(pattern, text, re.I)] if match]
        if found:
            return min(found)[1]
    for handler, pattern in (*SUBMISSION_HANDLERS, *HANDLERS):
        if re.search(pattern, text, re.I):
            return handler
    return 'bid_input'


def _sub_parts(row):
    """The separate submissions one row asks for: its lettered list ("a) … b) …"), otherwise two or
    more distinct named submissions ("project execution plan, master schedule, …")."""
    text = row['source_title']
    marks = list(LETTERED.finditer(text))
    if len(marks) >= 2 and [mark[1] for mark in marks] == list('abcdefgh'[:len(marks)]):
        parts = []
        for index, mark in enumerate(marks):
            end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
            body = _clean(text[mark.end():end])
            parts.append({'label': mark[1], 'title': _short_title(body), 'instructions': body,
                          'handler': _classify(body, part=True)})
        return parts
    found = sorted((match.start(), handler, title) for handler, title, pattern in SUB_PARTS
                   for match in [re.search(pattern, text, re.I)] if match)
    if len(found) < 2:
        return []
    return [{'label': 'abcdefgh'[index], 'title': title, 'instructions': '', 'handler': handler}
            for index, (_, handler, title) in enumerate(found)]


def _front_documents(source):
    """Signed documents the Instructions to Tenderer require outside the submission table (NDA,
    DPA, signatory authority, HSE acknowledgement), cited where the instruction requires them."""
    front = []
    for key, title, pattern, handler in FRONT_DOCUMENTS:
        for chunk in source.get('chunks') or []:
            match = re.search(pattern, chunk['text'], re.I)
            if match and INSTRUCTION_CLAUSE.search(chunk['text']):
                location = chunk['location'].split(',')[0]
                front.append({'number': f'F{len(front) + 1}', 'key': key, 'title': title,
                              'instructions': _clean(chunk['text'][max(0, match.start() - 160):match.end() + 200]),
                              'source_key': source['source_key'], 'source': _path(source),
                              'location': location, 'handler': handler})
                break
    return front


def extract_structure(sources, read_pdf, *, correction=None, snapshot='', read_docx=None):
    governing = _governing(sources, correction)
    text = _text(governing)
    form = SUBMISSION_FORM if not TITLE.search(text) and SUBMISSION_ORDER.search(text) else ''
    heading = SUBMISSION_ORDER if form else TITLE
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
            for match in (heading.finditer(chunk['text']) if not target else
                          re.finditer(f'{heading.pattern}|{target.pattern}', chunk['text'], re.I)):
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
        rows = _extract(effective, read_pdf, read_docx, form if effective is governing else '')
        if not rows:
            raise RFTStructureError(f'Technical Bid Structure could not be extracted from {_path(effective)}. '
                                    'Supply a reviewed correction citing the source.')
        if form and effective is governing:
            rows = _validate_order(rows)
    rows = _validate(rows)
    if form:
        for row in rows:
            row['sub_parts'] = _sub_parts(row)
            row['handler'] = 'parts' if row['sub_parts'] else _classify(row['title'])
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
    structure = {'outline': OUTLINE_REVISION, 'snapshot': snapshot, 'rft_source': governing['source_key'],
                 'appendix': appendix_number,
                 'amendments': [{'source_key': source['source_key'], 'authority': authority}
                                for _, source, authority, _ in amendments], 'sections': rows}
    if form:
        # Only submission-order outlines carry these keys: stored ADNOC outlines compare unchanged.
        structure.update(form=form, front=_front_documents(governing))
    return structure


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
            or source_rank(_path(source))['tier'] >= 3 or _tender_document(source)]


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
