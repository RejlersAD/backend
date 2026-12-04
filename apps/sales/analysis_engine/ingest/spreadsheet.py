"""Spreadsheet reader (.xlsx via openpyxl, .xls via xlrd) for tender forms and registers.

Both formats are read into one neutral model, then rendered as labelled table rows:
"Item 2 · Reference: SOW 1.4 · Requirement: ...", never as raw cell dumps. Helper sheets
(hidden sheets, and lists that only feed a data-validation drop-down) are skipped.
No formulas, macros, links or embedded code are evaluated.
"""
from dataclasses import dataclass, field
from datetime import date, datetime
import re

MAX_ROWS = 20_000
MAX_COLUMNS = 128
MAX_CELL = 4_000
MAX_CHARS = 2_000_000  # same as the document text limit: later rows would be cut anyway
_XLSX_STRUCTURE_BYTES = 64 * 1024 * 1024  # sheet XML scanned for drop-down validations
_NUMBER_HEADER = re.compile(
    r'^(?:s\.?\s*/?\s*no\.?|s\s*/\s*n|sr\.?\s*no\.?|no\.?|#|number|item(?:\s+no\.?)?|ref\.?\s*no\.?|'
    r'serial(?:\s+no\.?)?|line)$', re.I)
_ITEM_NUMBER = re.compile(r'^(?:[A-Z]{0,2}\d{1,3}(?:\.\d{1,3}){0,5}[a-z]?|[ivxlc]{1,5}|[a-z])\.?$', re.I)
# Columns a bidder fills in: an empty cell there is shown, so the question stays visible.
_ANSWER_HEADER = re.compile(r'\b(?:answer|response|reply|confirm\w*|complian\w*|bidder\s+comments?)\b', re.I)
_SHEET_REF = re.compile(r"^=?\s*(?:'((?:[^']|'')+)'|([^!'\s]+))!", re.I)


@dataclass
class Sheet:
    name: str
    rows: list = field(default_factory=list)
    hidden: bool = False
    validation_source: bool = False


@dataclass
class Workbook:
    sheets: list = field(default_factory=list)
    diagnostic: str = ''


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.date().isoformat() if (value.hour, value.minute, value.second) == (0, 0, 0) else value.isoformat(' ', 'minutes')
    if isinstance(value, date):
        return value.isoformat()
    return ' '.join(str(value).split())[:MAX_CELL]


_MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
_RELATION = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
# Both validation kinds: <formula1>Lists!$A:$A</formula1> and <x14:formula1><xm:f>Lists!$A:$A</xm:f>.
_FORMULA1 = re.compile(rb'<(?:\w+:)?formula1>\s*(?:<(?:\w+:)?f>)?([^<]{1,500})')


def _sheet_of(reference):
    match = _SHEET_REF.match(reference or '')
    return (match.group(1) or match.group(2)).replace("''", "'").casefold() if match else ''


def _workbook_structure(stream):
    """({sheet name: hidden}, {drop-down source sheet names}) read from the workbook XML.

    openpyxl drops validation extensions and needs a slow full load for sheet states; the XML
    holds both and is read without evaluating anything.
    """
    from html import unescape
    from xml.etree import ElementTree
    import zipfile

    stream.seek(0)
    archive = zipfile.ZipFile(stream)
    workbook = ElementTree.fromstring(archive.read('xl/workbook.xml'))
    relations = ElementTree.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
    targets_by_id = {item.get('Id'): item.get('Target', '') for item in relations}
    names = {item.get('name', '').casefold(): item.text or '' for item in workbook.iter(f'{_MAIN}definedName')}
    hidden, sources = {}, set()
    for sheet in workbook.iter(f'{_MAIN}sheet'):
        name = sheet.get('name', '')
        hidden[name] = sheet.get('state', 'visible') != 'visible'
        target = targets_by_id.get(sheet.get(_RELATION), '')
        path = target.lstrip('/') if target.startswith('/') else f'xl/{target}'
        try:
            info = archive.getinfo(path)
        except KeyError:
            continue
        if info.file_size > _XLSX_STRUCTURE_BYTES:
            continue
        for match in _FORMULA1.finditer(archive.read(info)):
            formula = unescape(match.group(1).decode('utf-8', 'replace')).strip().lstrip('=').strip()
            source = _sheet_of(formula) or _sheet_of(names.get(formula.casefold(), ''))
            if source:
                sources.add(source)
    return hidden, sources


def read_xlsx(stream, size):
    from openpyxl import load_workbook

    result = Workbook()
    try:
        hidden, sources = _workbook_structure(stream)
    except Exception:  # unusual packaging: values are still read, helper sheets judged by shape
        hidden, sources = {}, set()
        result.diagnostic = 'spreadsheet_structure_not_checked'
    stream.seek(0)
    book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
    chars = 0
    try:
        for sheet in book.worksheets:
            rows = []
            if chars > MAX_CHARS:
                break
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= MAX_ROWS:
                    result.diagnostic = 'spreadsheet_structure_budget'
                    break
                if chars > MAX_CHARS:  # the document text limit is reached: stop reading
                    result.diagnostic = 'text_limit'
                    break
                if len(row) > MAX_COLUMNS:
                    result.diagnostic = 'spreadsheet_structure_budget'
                values = [_cell(value) for value in row[:MAX_COLUMNS]]
                chars += sum(len(value) for value in values)
                rows.append(values)
            result.sheets.append(Sheet(name=sheet.title, rows=rows, hidden=hidden.get(sheet.title, False),
                                       validation_source=sheet.title.casefold() in sources))
    finally:
        book.close()
    return result


def read_xls(data):
    import xlrd

    book = xlrd.open_workbook(file_contents=data, on_demand=True, formatting_info=False)
    result = Workbook()
    chars = 0
    try:
        for index in range(book.nsheets):
            sheet = book.sheet_by_index(index)
            rows = []
            for number in range(min(sheet.nrows, MAX_ROWS)):
                if chars > MAX_CHARS:
                    result.diagnostic = 'text_limit'
                    break
                values = []
                for column in range(min(sheet.ncols, MAX_COLUMNS)):
                    cell = sheet.cell(number, column)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            values.append(_cell(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode)))
                            continue
                        except (ValueError, OverflowError):
                            pass
                    values.append('' if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR)
                                  else _cell(cell.value))
                chars += sum(len(value) for value in values)
                rows.append(values)
            if sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLUMNS:
                result.diagnostic = 'spreadsheet_structure_budget'
            # .xls validation records are not exposed by xlrd: helper lists are recognised by shape.
            result.sheets.append(Sheet(name=sheet.name, rows=rows, hidden=sheet.visibility != 0,
                                       validation_source=False))
            book.unload_sheet(index)
    finally:
        book.release_resources()
    return result


def looks_like_list_sheet(sheet, position):
    """A short single-column list of short values (a drop-down source), never the first sheet."""
    cells = [(r, c, value) for r, row in enumerate(sheet.rows) for c, value in enumerate(row) if value]
    if position == 0 or not cells:
        return False  # the first sheet is content; an empty sheet renders nothing anyway
    columns = {c for _, c, _ in cells}
    values = [value for _, _, value in cells]
    return (len(columns) <= 2 and len(values) <= 60 and all(len(value) <= 40 for value in values)
            and len(set(value.casefold() for value in values)) == len(values))


def skipped_reason(sheet, position):
    if sheet.hidden:
        return 'hidden'
    if sheet.validation_source or looks_like_list_sheet(sheet, position):
        return 'validation_list'
    return ''


def _trim(row):
    values = list(row)
    while values and not values[-1]:
        values.pop()
    return values


def _is_header(row, following):
    filled = [value for value in row if value]
    next_filled = [value for value in following if value] if following is not None else []
    return (len(filled) >= 2 and all(not re.fullmatch(r'[\d.,\s%-]+', value) for value in filled)
            and all(len(value) <= 120 for value in filled) and len(next_filled) >= 2)


def render_sheet(sheet):
    """Readable lines: titles as text, table rows labelled by their column header."""
    rows = [_trim(row) for row in sheet.rows]
    lines, header, numbered, seen_item = [], None, False, False
    for index, row in enumerate(rows):
        filled = [value for value in row if value]
        if not filled:
            continue
        if header is None:
            following = next((rows[i] for i in range(index + 1, min(index + 6, len(rows)))
                              if sum(1 for value in rows[i] if value) >= 2), None)
            if _is_header(row, following):
                header = [value.strip().rstrip(':').strip() for value in row]
                # "Item" or "No." heads a number column only when the rows below start with numbers.
                numbered = bool(header and _NUMBER_HEADER.match(header[0])) and any(
                    later and later[0] and _ITEM_NUMBER.match(later[0]) for later in rows[index + 1:])
                continue
            lines.append(' '.join(filled))  # title or note above the table
            continue
        first = row[0] if row else ''
        if numbered and not seen_item and not _ITEM_NUMBER.match(first or ''):
            continue  # help, description or example rows between a numbered header and its first item
        if len(filled) == 1 and not (numbered and _ITEM_NUMBER.match(first or '')):
            lines.append(filled[0])  # section heading inside the table
            continue
        parts, item = [], ''
        for column in range(max(len(row), len(header))):
            value = row[column] if column < len(row) else ''
            label = header[column] if column < len(header) else ''
            if column == 0 and numbered and value and _ITEM_NUMBER.match(value):
                item, seen_item = value, True
                continue
            if not value:
                if label and _ANSWER_HEADER.search(label) and any(row[1:]):
                    parts.append(f'{label}: [blank]')
                continue
            parts.append(f'{label}: {value}' if label else value)
        if parts:
            lines.append((f'Item {item} · ' if item else '') + ' · '.join(parts))
    return '\n'.join(lines)


def workbook_text(book):
    """[(location, text)] for the content sheets, and the names of skipped helper sheets."""
    pieces, skipped = [], []
    for position, sheet in enumerate(book.sheets):
        reason = skipped_reason(sheet, position)
        if reason:
            skipped.append({'sheet': sheet.name[:100], 'reason': reason})
            continue
        text = render_sheet(sheet)
        if text.strip():
            pieces.append((f'Sheet {sheet.name.strip()}'[:90], text))
    return pieces, skipped
