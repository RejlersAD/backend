"""Extract the governing technical bid structure and bind it to a proposal revision."""
from copy import deepcopy
from pathlib import PurePosixPath
import re

from rest_framework.exceptions import ValidationError

from proposal_engine.precedence import source_rank, sort_key
from proposal_engine.tender_analysis import is_tender_source, page_of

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
# Requirement" table instead of an ADNOC "Technical Bid Structure".
SUBMISSION_ORDER = re.compile(r'\btenderer\s+data\s+requirements?\b|'
                              r'\bset\s+the\s+technical\s+submission\s+in\s+the\s+(?:below|following)\s+order\b', re.I)
SUBMISSION_FORM = 'submission_order'
# A governing tender document found by its folder ("02_RFT/…") or its own content when no file
# name says RFT; "_" is a word character, so \bRFT\b alone misses "02_RFT".
RFT_PATH = re.compile(r'(?:^|[/\\\s_\-])(?:RFT|RFQ|request\s+for\s+(?:tender|quotation))(?=$|[/\\\s_\-.])', re.I)
INVITATION = re.compile(r'\binvitation\s+to\s+tender\b|\binstructions\s+to\s+tenderers?\b', re.I)
# Numbered instruction clauses ("IT.12", "ITT 14.2", "Clause 7") that require documents outside the
# submission table, in whatever numbering the tender uses.
INSTRUCTION_CLAUSE = re.compile(r'\b(?:IT|ITT|ITB|ITQ|IFT)\s?\.?\s?\d+(?:\.\d+)*\b|\b(?:clause|article)\s+\d+(?:\.\d+)*\b',
                                re.I)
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


EMAIL_FILE = re.compile(r'\.(?:msg|eml)$', re.I)


def _governing(sources, correction):
    # An email (even one named "RFT") is read for requirements, dates and changes, never for the
    # section order: only a tender document can govern the submission structure (DEC-TP-004).
    sources = [source for source in sources if not EMAIL_FILE.search(_path(source))]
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
    more distinct named submissions ("project execution plan, master schedule, …"). Read from the
    tender text, which a reviewed correction keeps as the instructions under its own title."""
    text = row.get('instructions') or row['source_title']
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


DERIVED_TENDER = 'tender_instructions'   # the order the tender's own submission instructions list
DERIVED_STANDARD = 'company_standard'    # no order in the tender: the company standard order
DERIVED_REVIEWED = 'reviewed'            # a derived order the user adjusted
ORDER_LEAD = re.compile(
    r'\btechnical\s+(?:proposal|submission|offer|bid|envelope)\b[^.]{0,100}?\b'
    r'(?:following|below|required|mandatory|specified)\s+(?:order|sequence)\b|'
    r'\b(?:mandatory|required)\s+(?:order|sequence)\s+(?:of|for)\s+(?:the\s+)?technical\s+'
    r'(?:proposal|submission|offer|bid|envelope)\b', re.I)
ORDER_ITEM = re.compile(r'^(?:section\s+)?(\d+(?:\.\d+)*|[a-z](?=[.):]))(?:[.):]|\s+[-–])?\s+(.+)$', re.I)


def instruction_order(sources):
    """Only an explicit technical sequence can govern. Never concatenate independent checklists."""
    candidates = []
    for source in sources:
        path = _path(source)
        if source.get('folder') and not is_tender_source(source):
            continue
        if EMAIL_FILE.search(path) or not (RFT_NAME.search(path) or INVITATION.search(path) or _tender_document(source)
                                           or source_rank(path)['tier'] >= 3):
            continue
        text = _text(source)
        if HEADING.search(text) or re.search(r'\btenderer\s+data\s+requirements?\b', text, re.I):
            raise RFTStructureError('Resolve the governing bid structure before using a separate instruction list.')
        rank = source_rank(path, text[:12000])
        rows = None
        for chunk in source.get('chunks') or []:
            for raw in chunk['text'].splitlines():
                line = _clean(raw)
                if not line:
                    continue
                if ORDER_LEAD.search(line):
                    if re.search(r'\b(?:optional|example|illustrative|may|not|suggested|recommended)\b', line, re.I):
                        rows = None
                        continue
                    rows = []
                    candidates.append((sort_key(rank), line, source, chunk['location'], rows))
                    continue
                if rows is None:
                    continue
                if rows and re.match(r'^(?:instruction|applicability)\s*:', line, re.I):
                    last = rows[-1]
                    instructions = _clean(last['instructions'] + ' ' + line.split(':', 1)[1])
                    last.update(_row(last['number'], last['source_title'], instructions, source, last['location']))
                    continue
                match = ORDER_ITEM.fullmatch(line)
                if not match:
                    if rows and re.match(r'^[(\d•▪-]', line):
                        raise RFTStructureError(f'Unclear submission numbering in {path}, {chunk["location"]}.')
                    rows = None
                    continue
                title, _, instruction = match[2].partition(' | ')
                number = match[1] if not match[1].isalpha() else str(len(rows) + 1)
                if match[1].isalpha() and match[1].lower() != chr(ord('a') + len(rows)):
                    raise RFTStructureError(f'Incomplete submission lettering in {path}, {chunk["location"]}.')
                row = _row(number, title, instruction, source, chunk['location'])
                row['source_number'] = match[1]
                row['page'] = page_of(chunk['location'])
                rows.append(row)
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    priority, lead, source, location, rows = candidates[0]
    for other, _, other_source, other_location, items in candidates[1:]:
        if other != priority and priority[0] <= -3:
            continue
        if [(r['number'], r['source_title'], r['instructions']) for r in rows] != [
                (r['number'], r['source_title'], r['instructions']) for r in items]:
            raise RFTStructureError(f'Conflicting technical submission orders in {_path(source)}, {location} '
                                    f'and {_path(other_source)}, {other_location}. Confirm the governing list.')
    if len(rows) < 2:
        raise RFTStructureError(f'Incomplete technical submission order in {_path(source)}, {location}.')
    return {'sections': _validate(rows), 'rft_source': source['source_key'],
            'order_instruction': {'text': lead, 'source': _path(source), 'source_key': source['source_key'],
                                  'location': location, 'page': page_of(location)}}


def derived_structure(sources, analysis, snapshot, reason, standard_order):
    """The order when no known bid structure is found (never a stop, RADAI_PROPOSAL_RULES §4): the
    items the tender's submission instructions list, in their order; with none, the company standard
    order. Marked `derived` so the user sees it and can adjust it."""
    manifest = (analysis or {}).get('submission_manifest') or {}
    base = {'outline': OUTLINE_REVISION, 'snapshot': snapshot, 'appendix': '', 'amendments': []}
    if manifest.get('basis') == DERIVED_TENDER and manifest.get('rft_source') in {
            source['source_key'] for source in sources}:
        order = {key: manifest[key] for key in ('sections', 'rft_source', 'order_instruction')}
    else:
        try:
            order = instruction_order(sources)
        except RFTStructureError as error:
            reason, order = f'{reason} {error.message}', None
    if order:
        return {**base, **order, 'derived': DERIVED_TENDER, 'derived_reason': reason}
    empty = {'source_key': '', 'source_path': ''}
    rows = [_row(str(number), title, '', empty, '') for number, title in enumerate(standard_order or [], 1)]
    return {**base, 'rft_source': '', 'sections': _validate(rows), 'derived': DERIVED_STANDARD,
            'derived_reason': reason}


def _reviewed_derived(sources, correction, snapshot):
    """A derived order as the user adjusted it: rows citing a selected document must cite a readable
    location in it; rows of the company standard order cite nothing."""
    by_key = {source['source_key']: source for source in sources}
    rows = []
    for item in correction['sections']:
        source = by_key.get(item['source_key']) if item['source_key'] else None
        if item['source_key'] and (source is None or item['location'] not in
                                   {chunk['location'] for chunk in source.get('chunks') or []}):
            raise RFTStructureError('Every adjusted item that cites the tender must cite a readable location '
                                    'in a selected document.')
        rows.append(_row(item['number'], item['title'], item['instructions'],
                         source or {'source_key': '', 'source_path': ''}, item['location'] if source else ''))
    return {'outline': OUTLINE_REVISION, 'snapshot': snapshot, 'rft_source': correction.get('governing_source_key') or '',
            'appendix': '', 'amendments': [], 'sections': _validate(rows), 'derived': DERIVED_REVIEWED,
            'derived_reason': correction['reason']}


def extract_structure(sources, read_pdf, *, correction=None, snapshot='', read_docx=None):
    if correction and correction.get('derived'):
        return _reviewed_derived(sources, correction, snapshot)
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
    if form and (correction or effective is governing):
        rows = _validate_order(rows)   # the reviewed correction keeps the table's 1..N numbering too
    rows = _validate(rows)
    if form:
        for row in rows:
            row['sub_parts'] = _sub_parts(row)
            # Classified from the tender's own wording, never from a reviewer's title.
            row['handler'] = 'parts' if row['sub_parts'] else _classify(_short_title(row['instructions'] or row['title']))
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
        if (correction or {}).get('printed_titles'):
            # The bid team's short printed titles (contents, dividers, headings), by item number.
            structure['printed_titles'] = dict(correction['printed_titles'])
        for key in ('outline_name', 'hse_folders'):   # tender data recorded with the reviewed outline
            if (correction or {}).get(key):
                structure[key] = deepcopy(correction[key])
    return structure


DISPLAY_REFERENCE = re.compile(r'Q-\d{5,7}')
TENDER_FORM_NUMBER = re.compile(r'(?:F\d{1,2}|\d{1,3})(?:\.[a-z0-9]{1,3}){0,2}')
TENDER_FORM_PAGES = re.compile(r'\d{1,4}(?:-\d{1,4})?(?:,\d{1,4}(?:-\d{1,4})?){0,9}')


def form_pages(pages):
    """'14-15,13' -> [14, 15, 13] (1-based tender pages, in the order given)."""
    result = []
    for part in pages.split(','):
        start, _, end = part.partition('-')
        result.extend(range(int(start), int(end or start) + 1))
    return result


def validate_correction(value, snapshot):
    """Validate the reviewer command before the job records it."""
    fields = {'snapshot', 'governing_source_key', 'reason', 'sections'}
    # Optional: the bid number the bid team prints (bid folder number) when it differs from the
    # RADAI opportunity code; the RADAI code stays the internal identifier.
    if isinstance(value, dict) and 'display_reference' in value and not (
            isinstance(value['display_reference'], str) and DISPLAY_REFERENCE.fullmatch(value['display_reference'])):
        raise RFTStructureError('The printed bid reference must look like Q-123456.')
    # Optional: the client's own blank forms in the governing tender file (section number -> pages),
    # printed until the completed form is uploaded. Tender data, recorded with the reviewed outline.
    forms = value.get('tender_forms') if isinstance(value, dict) else None
    if forms is not None and (not isinstance(forms, list) or len(forms) > 40 or any(
            not isinstance(item, dict) or set(item) != {'number', 'pages'}
            or not isinstance(item['number'], str) or not TENDER_FORM_NUMBER.fullmatch(item['number'])
            or not isinstance(item['pages'], str) or not TENDER_FORM_PAGES.fullmatch(item['pages'])
            for item in forms)):
        raise RFTStructureError('Each tender form needs a section number and tender page ranges (e.g. "14-15,13").')
    # Optional: the full tender title as the tender states it (cover, letter subject).
    if isinstance(value, dict) and 'tender_title' in value and not (
            isinstance(value['tender_title'], str) and 1 <= len(value['tender_title'].strip()) <= 300):
        raise RFTStructureError('The tender title must be 1 to 300 characters.')
    # Optional: the tender reference as printed on the cover (e.g. the client's "RFQ <number>").
    if isinstance(value, dict) and 'tender_reference' in value and not (
            isinstance(value['tender_reference'], str) and 1 <= len(value['tender_reference'].strip()) <= 80):
        raise RFTStructureError('The printed tender reference must be 1 to 80 characters.')
    # Optional: the printed (short) title of an item, front document or sub-item, by its number
    # ("F1", "4", "17.a"). Order, numbers and requirements still come from the tender.
    titles = value.get('printed_titles') if isinstance(value, dict) else None
    if titles is not None and (not isinstance(titles, dict) or len(titles) > 120 or any(
            not isinstance(number, str) or not TENDER_FORM_NUMBER.fullmatch(number)
            or not isinstance(title, str) or not 1 <= len(title.strip()) <= 200 or '\x00' in title
            for number, title in titles.items())):
        raise RFTStructureError('Each printed title needs an item number (e.g. "F1", "17.a") and 1 to 200 characters.')
    # Optional tender data: the submission table's own name, and the evidence folders the tender's
    # HSE questionnaire asks for ([{name, items}], in its order).
    if isinstance(value, dict) and 'outline_name' in value and not (
            isinstance(value['outline_name'], str) and 1 <= len(value['outline_name'].strip()) <= 200):
        raise RFTStructureError('The submission table name must be 1 to 200 characters.')
    folders = value.get('hse_folders') if isinstance(value, dict) else None
    if folders is not None and (not isinstance(folders, list) or len(folders) > 30 or any(
            not isinstance(folder, dict) or set(folder) != {'name', 'items'}
            or not isinstance(folder['name'], str) or not 1 <= len(folder['name'].strip()) <= 120
            or not isinstance(folder['items'], list) or not 1 <= len(folder['items']) <= 12
            or any(not isinstance(item, str) or not 1 <= len(item.strip()) <= 400 for item in folder['items'])
            for folder in folders)):
        raise RFTStructureError('Each HSE questionnaire folder needs a name and 1 to 12 listed items.')
    # Optional: the correction adjusts a derived order (no known bid structure in the tender).
    if isinstance(value, dict) and 'derived' in value and not isinstance(value['derived'], bool):
        raise RFTStructureError('derived must be true or false.')
    if (not isinstance(value, dict) or set(value) - {'display_reference', 'tender_forms', 'tender_title',
                                                     'tender_reference', 'printed_titles', 'outline_name',
                                                     'hse_folders', 'derived'} != fields
            or value['snapshot'] != snapshot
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


def same_outline(first, second, ignore_sources=False):
    """Equal RFT outlines, ignoring the drafting revision (a section rebuild adopts the current one).
    `ignore_sources`: also ignore the source-selection snapshot, which changes whenever a document
    is uploaded to the bid (the approved text belongs to the outline, not to the file selection)."""
    skip = {'outline', 'snapshot'} if ignore_sources else {'outline'}
    strip = lambda value: {k: v for k, v in (value or {}).items() if k not in skip}  # noqa: E731
    return strip(first) == strip(second)


def _bid_input(key, heading, purpose):
    """A part answered from bid-team inputs; drafts never invent names, firms or dates."""
    return {'key': key, 'heading': heading, 'keywords': heading.split(),
            'guidance': f'{purpose}. Never invent names, companies, qualifications or dates: write an '
                        '"[Insert ...]" field for every value the tender and approved company sources do not state.'}


# What a submission row asks to be enclosed, read from the tender's own wording (QAPCO items 11, 20).
RESOURCE_ITEMS = (('Company profile', r'\bcompany\s+profile\b'),
                  ('Organization chart', r'\borgani[sz]ation\s+chart\b'))
QUALITY_ITEMS = (
    ('ISO 9001:2015 certificate', r'\bISO\s*9001'),
    ('Quality plan', r'\bquality\s+plan\b'),
    ('Quality assurance procedure', r'\bA/Procedure\b|\bquality\s+(?:assurance\s+)?procedure\b'),
    ('Document register', r'\bdocument\s+register\b'),
    ('Quality checklists', r'\bquality\s+check\s*lists?\b'),
    ('Drawing review checklists', r'\bdrawing\s+review\s+check\s*lists?\b'),
    ('Other quality accreditation certificates (if available)', r'\bother\s+quality\s+accreditation\b'),
)
# The evidence folders a tender's HSE questionnaire asks for are tender data: the reviewed
# correction lists them (`hse_folders`: [{name, items}]) in the questionnaire's order. A tender
# without them encloses the completed questionnaire as one document. The project-specific
# (preliminary) HSE plan is the folder after the last listed one.
HSE_PLAN_NAME = 'Preliminary HSE Plan'
# The tender's own name for its submission table (correction `outline_name`), else this.
SUBMISSION_OUTLINE_NAME = 'technical submission table'
INTERVIEW = re.compile(r'\binterviews?\b', re.I)
MANDATORY = re.compile(r'\bmandatory\b', re.I)


def _signature(text):
    """What a submission asks for, to find the same submission asked twice (QAPCO 17c/28, 17d/27,
    17e/19, 17f/18): the set of named submissions, else the normalised requirement."""
    named = frozenset(title for _, title, pattern in SUB_PARTS if re.search(pattern, text, re.I))
    if len(named) >= 2:
        return named
    head = re.sub(r'^submission\s+of\s+', '', _short_title(text).casefold())
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', head).split())


def _submission_unit(handler, key, title, text, row, base, present, hse_folders=()):
    """The section for one submission row or sub-part: enclosed documents (`evidence`) and/or
    drafted parts. Interview results, resumes and histograms are bid-team inputs, never drafted;
    compliance statements are left unsigned. `base`: the company sections by key."""
    rft = {**row, 'title': title, 'instructions': text,
           'outline_name': row.get('outline_name') or SUBMISSION_OUTLINE_NAME}
    evidence, parts, flags = [], [], {}

    def drafted(purpose, **extra):
        part = _bid_input(f'{key}-text', title.upper(), purpose)
        part['rft_row'] = {**rft, **extra}
        return part

    if handler in ('tender_forms', 'company_documents', 'drawing_samples', 'experience'):
        evidence = [title]
    elif handler == 'resources':
        evidence = [label for label, pattern in RESOURCE_ITEMS if re.search(pattern, text, re.I)] or [title]
    elif handler == 'personnel' or INTERVIEW.search(text):
        evidence = [title, *(['Interview results'] if INTERVIEW.search(text) else [])]
        flags['interview'] = bool(INTERVIEW.search(text))
    elif handler == 'confirmation':
        part = drafted('State that Rejlers confirms full compliance with the requirement in the tender text. '
                       'A statement only: it is left unsigned, with no signature, stamp or signatory block')
        parts, flags['unsigned'] = [part], True
        # Drafted unsigned; publication waits for the signed copy, which replaces the draft.
        evidence, flags['evidence_mode'] = [f'Signed copy: {title}'], 'replace'
        if re.search(r'\bcontract\s+terms\b|\bterms\s+and\s+conditions\b', text, re.I):
            flags['approval'] = 'management'
    elif handler == 'quality':
        parts = [deepcopy(next(p for p in base['execution']['parts'] if p['key'] == 'quality'))]
        evidence = [label for label, pattern in QUALITY_ITEMS if re.search(pattern, text, re.I)]
        # One enclosed document never completes the item: each listed document is confirmed.
        flags['checklist'] = [label for label in evidence if 'if available' not in label]
    elif handler == 'hse' and re.search(r'questionnaire', title, re.I):
        evidence = ['HSE questionnaire (completed and signed)']
    elif handler == 'hse' and re.search(r'\bcompany\b', title, re.I):
        evidence = [title]
    elif handler == 'hse':
        part = deepcopy(next(p for p in base['execution']['parts'] if p['key'] == 'hse_plan'))
        part.update(key=f'{key}-hse-plan', heading=title.upper())
        parts, flags['blocking'] = [part], 'A missing project-specific (preliminary) HSE plan blocks publication.'
        if hse_folders:
            flags['hse_folder'] = [len(hse_folders) + 1, HSE_PLAN_NAME]
    elif handler == 'execution':
        # Written new for this tender's scope and work type, like every other drafted item.
        parts = [drafted('Write the project execution plan for the scope and work type this tender describes')]
    elif handler == 'deliverables':
        parts = [deepcopy(next(p for p in base['execution']['parts'] if p['key'] == 'deliverables'))]
    elif handler == 'schedule':
        parts, evidence = deepcopy(base['schedule']['parts']), list(base['schedule'].get('evidence') or [])
    elif handler == 'office_visit':
        parts = [drafted("Confirm that Rejlers' offices and facilities are available for the verification visit "
                         'described in the tender text, and give the office address')]
    else:   # bid_input
        parts = [drafted(f'Answer every point of this tender requirement as asked (a Yes/No question is '
                         f'answered Yes or No): "{text}"')]
        if MANDATORY.search(text):
            evidence = [f'Evidence: {title}']
            flags['blocking'] = f'Mandatory requirement: missing evidence for "{title}" blocks publication.'
    section = {'kind': 'authored' if parts else 'evidence', 'evidence': evidence, 'handler': handler, **flags}
    if parts:
        section['parts'] = parts
        if evidence:
            section.setdefault('evidence_mode', 'append')
    return section


def with_upload_pages(cfg, content):
    """A submission-order section whose stored (approved) text prints "Upload the …" pages takes
    those documents as uploads, so each page can be replaced; its text stays (append)."""
    if not cfg.get('submission_form') or not content:
        return cfg
    from proposal_engine.rich_blocks import upload_titles

    stored = {s['key']: upload_titles(s.get('blocks') or []) for s in content.get('sections') or []
              if s.get('approved_text') or (content.get('build_meta') or {}).get('tailored')}
    for section in cfg['sections']:
        titles = stored.get(section['key'])
        if titles and section.get('kind') == 'authored' and not section.get('evidence'):
            section['evidence'] = list(dict.fromkeys(titles))
            section['evidence_mode'] = 'append'
    return cfg


def _submission_config(cfg, structure, base):
    """The assembly plan of a submission-order tender: the front documents the Instructions to
    Tenderer require, then every table row in the tender's order with its own sub-parts. A
    submission asked twice is drafted or enclosed once and printed in full in both places."""
    handlers = {item['key']: item for item in base['sections']}
    sections = [deepcopy(handlers[key]) for key in ('cover', 'letter', 'toc')]
    sections[1]['evidence'] = ['Historical technical submission letter (internal reference)']
    hse_folders = [(folder['name'], list(folder['items'])) for folder in structure.get('hse_folders') or []]
    outline_name = structure.get('outline_name') or SUBMISSION_OUTLINE_NAME
    rows = [{**row, 'outline_name': outline_name} for row in structure['sections']]
    present = {row['handler'] for row in rows} | {part['handler'] for row in rows for part in row['sub_parts']}
    row_key = {row['number']: 'rft-' + row['number'] for row in rows}
    owners = {}
    for row in rows:
        signature = (frozenset(part['title'] for part in row['sub_parts']) if row['sub_parts']
                     else _signature(row['instructions'] or row['title']))
        owners.setdefault(signature, [f"{row_key[row['number']]}-{part['label']}" for part in row['sub_parts']]
                          or [row_key[row['number']]])
    for item in structure.get('front') or []:
        unit = _submission_unit(item['handler'], f"rft-front-{item['key']}", item['title'], item['instructions'],
                                item, handlers, present)
        sections.append({**unit, 'key': f"rft-front-{item['key']}", 'number': item['number'], 'title': item['title'],
                         'parent': None, 'depth': 1, 'rft': item})
    for row in rows:
        key = row_key[row['number']]
        if row['sub_parts']:
            sections.append({'kind': 'divider', 'key': key, 'number': row['number'], 'title': row['title'],
                             'parent': None, 'depth': 1, 'rft': row, 'handler': 'parts'})
            for part in row['sub_parts']:
                child_key = f"{key}-{part['label']}"
                text = part['instructions'] or part['title']
                entry = {**_submission_unit(part['handler'], child_key, part['title'], text, row, handlers, present,
                                            hse_folders),
                         'key': child_key, 'number': f"{row['number']}.{part['label']}", 'title': part['title'],
                         'parent': key, 'depth': 2, 'rft': {**row, 'title': part['title'], 'instructions': text}}
                shared = owners.get(_signature(text))
                if shared and not shared[0].startswith(key + '-') and shared[0] != key:
                    # Drafted or enclosed once, at the owning item; printed in full here as well.
                    entry['shared_from'] = shared
                    if entry.get('parts'):
                        entry['parts'] = []
                sections.append(entry)
                if part['handler'] == 'hse' and re.search(r'questionnaire', part['title'], re.I):
                    # The questionnaire's evidence folders, each enclosed and checked on its own.
                    for index, (name, requirements) in enumerate(hse_folders, 1):
                        sections.append({
                            'kind': 'evidence', 'key': f'{child_key}-folder-{index:02d}',
                            'number': f"{row['number']}.{part['label']}.{index}",
                            'title': f'HSE Folder {index:02d} - {name}', 'evidence': list(requirements),
                            'checklist': list(requirements),
                            'handler': 'hse', 'hse_folder': [index, name], 'parent': key, 'depth': 2,
                            'rft': {**row, 'title': f'HSE Folder {index:02d} - {name}',
                                    'instructions': f'HSE questionnaire evidence folder {index}: {name}'}})
        else:
            unit = _submission_unit(row['handler'], key, row['title'], row['instructions'] or row['title'],
                                    row, handlers, present, hse_folders)
            sections.append({**unit, 'key': key, 'number': row['number'], 'title': row['title'],
                             'parent': None, 'depth': 1, 'rft': row})
    for section in sections:
        section.setdefault('evidence_role', section['key'])
        for part in section.get('parts') or []:
            if part.get('rft_row'):
                cfg['deterministic']['clauses'][part['key']] = re.escape(section['title'])
    printed = structure.get('printed_titles') or {}
    for section in sections:   # printed titles only; clauses above keep matching the tender's wording
        if printed.get(str(section.get('number') or '')):
            section['title'] = printed[str(section['number'])].strip()
    cfg['sections'] = sections
    cfg['rft_driven'] = True
    cfg['submission_form'] = True
    cfg['governing_rft_source'] = structure.get('rft_source')
    return cfg


def structure_config(base, structure):
    """Use the extracted outline as the assembly plan; retain company formatting and writers."""
    if structure is None:
        return base  # immutable versions generated before RFT-driven outlines
    if structure.get('form') == SUBMISSION_FORM:
        return _submission_config(deepcopy(base), structure, base)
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
            # section instead of disappearing.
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
