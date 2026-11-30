"""Deliverables Register and unpriced Schedule of Fees in their original Word formats
(DEC-TP-001, Thomas specification gap 3).

Both documents are rebuilt inside the company template: the template's own package heading
paragraph and its header, group and item table rows are cloned, so styles, shading, borders,
automatic numbering and page layout are kept. Only cell text changes. Content comes from the
drafted, tender-cited deliverables of the technical proposal (Appendix II); nothing is added
that the draft does not contain. The Schedule of Fees never receives a figure: price cells take
the template's own placeholder ("Quoted"), and `validate_unpriced` rejects any amount.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

DELIVERABLE_HEADER = ('deliverable',)
PACKAGE_HEADING = re.compile(r'^\s*(?:SOW|SCOPE|PACKAGE)[\s\-]*\d+', re.I)
PRICE_HEADER = re.compile(r'\b(?:rate|rates|total|amount|price|prices|cost|fee|fees|usd|us\$|aed|value)\b|'
                          r'us\$|\$\s*/\s*h', re.I)
PLACEHOLDERS = {'', 'quoted', 'nil', 'included', 'incl.', 'n/a', 'na', '-', '–', '—', 'tbc', 'tba',
                'not applicable', 'not used', 'later', 'to be quoted', 'by bidder', 'lump sum', 'ls', 'lot',
                'usd', 'us$', 'aed', 'lump sum price'}
AMOUNT = re.compile(r'\d')
CURRENCY_AMOUNT = re.compile(r'(?:\b(?:USD|AED|EUR|GBP)|US\$|\$)\s*\d[\d,.\s]*|\d[\d,.]*\s*(?:USD|AED|EUR|GBP|US\$)\b',
                             re.I)
GROUP_KEY = re.compile(r'^\s*([A-Z])\s*[.)]?\s*$')


# --- drafted content -----------------------------------------------------------------------

def deliverable_packages(blocks, heading='APPENDIX II'):
    """Packages from the drafted Appendix II blocks.

    [{'title', 'rows': [{'kind': 'group'|'item', 'title', 'remarks', 'citations'}]}]
    A row whose Sr. No is a single letter ("A.") is a discipline group.
    """
    packages, inside, current = [], False, None
    for block in blocks or []:
        text = str(block.get('text') or '')
        # Drafted sections separate their parts with {'type': 'part', 'text': <part heading>}.
        if block.get('type') == 'part' or (block.get('type') == 'heading' and (block.get('level') or 1) <= 1):
            inside = text.upper().startswith(heading.upper())
            current = None
            continue
        if not inside:
            continue
        if block.get('type') == 'heading' and PACKAGE_HEADING.match(text):
            current = {'title': text.strip(), 'rows': []}
            packages.append(current)
            continue
        if block.get('type') != 'table' or current is None:
            continue
        columns = [str(column).casefold() for column in block.get('columns') or []]
        title_at = next((i for i, column in enumerate(columns) if 'deliverable' in column or 'title' in column), 1)
        remark_at = next((i for i, column in enumerate(columns) if 'remark' in column), None)
        for row in block.get('rows') or []:
            cells = [str(cell or '').strip() for cell in row]
            title = cells[title_at] if title_at < len(cells) else ''
            if not title:
                continue
            number = cells[0] if cells else ''
            current['rows'].append({
                'kind': 'group' if GROUP_KEY.match(number) else 'item', 'title': title,
                'remarks': cells[remark_at] if remark_at is not None and remark_at < len(cells) else '',
                'citations': list(block.get('citations') or []),
            })
    return [package for package in packages if package['rows']]


# --- Word table helpers --------------------------------------------------------------------

def _cells(tr):
    return tr.findall(qn('w:tc'))


def _text(element):
    return ''.join(node.text or '' for node in element.iter(qn('w:t'))).strip()


def _grid(tr):
    """[(grid start, tc)] using gridSpan, so merged cells map to their header columns."""
    out, position = [], 0
    for tc in _cells(tr):
        out.append((position, tc))
        span = tc.find(qn('w:tcPr') + '/' + qn('w:gridSpan'))
        position += int(span.get(qn('w:val'))) if span is not None else 1
    return out


def _set_cell(tc, value):
    """Replace a cell's text, keeping its first paragraph's properties and first run's format."""
    paragraphs = tc.findall(qn('w:p'))
    first = paragraphs[0]
    for extra in paragraphs[1:]:
        tc.remove(extra)
    runs = first.findall(qn('w:r'))
    template = runs[0] if runs else None
    for child in list(first):
        if child.tag != qn('w:pPr'):
            first.remove(child)
    if not value:
        return
    run = copy.deepcopy(template) if template is not None else first.makeelement(qn('w:r'), {})
    for child in list(run):
        if child.tag != qn('w:rPr'):
            run.remove(child)
    text = run.makeelement(qn('w:t'), {})
    text.text = value
    text.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
    run.append(text)
    first.append(run)


def _set_paragraph(paragraph, value):
    runs = paragraph.findall(qn('w:r'))
    texts = [node for run in runs for node in run.iter(qn('w:t'))]
    if not texts:
        return
    texts[0].text = value
    texts[0].set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
    for node in texts[1:]:
        node.text = ''


def _shaded_or_bold(tr):
    for tc in _cells(tr):
        shading = tc.find(qn('w:tcPr') + '/' + qn('w:shd'))
        if shading is not None and (shading.get(qn('w:fill')) or 'auto').lower() not in ('auto', 'ffffff'):
            return True
    title = _cells(tr)[1] if len(_cells(tr)) > 1 else None
    return bool(title is not None and title.find('.//' + qn('w:b')) is not None)


def _previous_paragraph(element):
    node = element.getprevious()
    while node is not None and node.tag == qn('w:p') and not _text(node):
        node = node.getprevious()
    return node if node is not None and node.tag == qn('w:p') else None


def _package_tables(document, header_words):
    """[(heading paragraph or None, table element)] whose header row names all header_words."""
    found = []
    for table in document.element.body.iter(qn('w:tbl')):
        rows = table.findall(qn('w:tr'))
        if not rows:
            continue
        header = ' '.join(_text(tc) for tc in _cells(rows[0])).casefold()
        if all(word in header for word in header_words):
            heading = _previous_paragraph(table)
            found.append((heading if heading is not None and PACKAGE_HEADING.match(_text(heading)) else None, table))
    return found


# --- Deliverables Register -----------------------------------------------------------------

def write_deliverables_register(source, target, packages):
    """Rewrite the package tables of the company Deliverables List with `packages`.

    Returns findings [(severity, code, message)]. The first package table of the template is
    the pattern for every package; the other package tables and their headings are replaced.
    """
    document = Document(str(source))
    tables = _package_tables(document, DELIVERABLE_HEADER)
    if not tables:
        return [('ERROR', 'REGISTER_FORMAT_UNKNOWN',
                 f'{Path(source).name}: no table with a "Deliverable" column was found; update it by hand')]
    heading, table = tables[0]
    rows = table.findall(qn('w:tr'))
    header = rows[0]
    group = next((row for row in rows[1:] if _shaded_or_bold(row)), None)
    item = next((row for row in rows[1:] if not _shaded_or_bold(row)), None)
    if item is None:
        return [('ERROR', 'REGISTER_FORMAT_UNKNOWN', f'{Path(source).name}: the deliverable row format was not found')]
    title_at = next((i for i, tc in enumerate(_cells(header)) if 'deliverable' in _text(tc).casefold()), 1)
    remark_at = next((i for i, tc in enumerate(_cells(header)) if 'remark' in _text(tc).casefold()), None)
    anchor = heading if heading is not None else table
    parent = anchor.getparent()
    position = parent.index(anchor)
    patterns = (copy.deepcopy(heading) if heading is not None else None, copy.deepcopy(table),
                copy.deepcopy(header), copy.deepcopy(group) if group is not None else None, copy.deepcopy(item))
    # Remove every old package (heading, table and the empty paragraphs between them).
    for old_heading, old_table in tables:
        for element in (old_heading, old_table):
            if element is not None and element.getparent() is not None:
                element.getparent().remove(element)
    heading_pattern, table_pattern, header_pattern, group_pattern, item_pattern = patterns
    inserted = 0
    for number, package in enumerate(packages, 1):
        if heading_pattern is not None:
            new_heading = copy.deepcopy(heading_pattern)
            _set_paragraph(new_heading, re.sub(r'^\s*SCOPE\b', 'SOW', package['title'], flags=re.I))
            parent.insert(position + inserted, new_heading)
            inserted += 1
        new_table = copy.deepcopy(table_pattern)
        for row in new_table.findall(qn('w:tr')):
            new_table.remove(row)
        new_table.append(copy.deepcopy(header_pattern))
        for entry in package['rows']:
            pattern = group_pattern if entry['kind'] == 'group' and group_pattern is not None else item_pattern
            row = copy.deepcopy(pattern)
            cells = _cells(row)
            for index, tc in enumerate(cells):
                if index == 0:
                    if tc.find('.//' + qn('w:numPr')) is None:   # numbered by the template list otherwise
                        _set_cell(tc, '')
                    continue
                if index == title_at:
                    _set_cell(tc, entry['title'])
                elif index == remark_at:
                    _set_cell(tc, entry.get('remarks') or '')
                else:
                    _set_cell(tc, '')
            new_table.append(row)
        parent.insert(position + inserted, new_table)
        inserted += 1
        if number < len(packages):
            spacer = parent.makeelement(qn('w:p'), {})
            parent.insert(position + inserted, spacer)
            inserted += 1
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    document.save(str(target))
    items = sum(1 for package in packages for row in package['rows'] if row['kind'] == 'item')
    findings = [('INFO', 'REGISTER_UPDATED', f'{Path(target).name}: {len(packages)} package(s), {items} deliverable(s) '
                                              f'from the tender-cited Appendix II draft')]
    if not packages:
        findings = [('ERROR', 'REGISTER_EMPTY', f'{Path(source).name}: the draft has no deliverables to list; '
                                                f'generate Appendix II first')]
    return findings


# --- Unpriced Schedule of Fees -------------------------------------------------------------

def write_fee_schedule(source, target, packages, placeholder='Quoted'):
    """Rewrite the lump-sum package tables of the unpriced Schedule of Fees.

    One table per scope package; one item row per discipline group of the package's
    deliverables (consistent with the Deliverables Register). Price, quantity and unit cells
    receive the template placeholder. Phase rows (a single merged cell) and the total row of
    the template are kept. Returns findings.
    """
    document = Document(str(source))
    tables = [(heading, table) for heading, table in _package_tables(document, ('description',))
              if any(PRICE_HEADER.search(_text(tc)) for tc in _cells(table.findall(qn('w:tr'))[0]))]
    priced_headings = [(heading, table) for heading, table in tables if heading is not None]
    if not priced_headings:
        return [('WARN', 'SOF_FORMAT_UNKNOWN', f'{Path(source).name}: no package price table ("PACKAGE-n" heading '
                                               f'and a priced table) was found; the schedule was only checked')]
    heading, table = priced_headings[0]
    rows = table.findall(qn('w:tr'))
    header = rows[0]
    columns = [_text(tc).casefold() for tc in _cells(header)]
    description_at = next(i for i, column in enumerate(columns) if 'description' in column)
    body = rows[1:]
    phase = [row for row in body if len(_cells(row)) == 1]
    total = [row for row in body if 'total' in _text(row).casefold() and len(_cells(row)) < len(columns)]
    item = next((row for row in body if len(_cells(row)) == len(columns)), None)
    if item is None:
        return [('WARN', 'SOF_FORMAT_UNKNOWN', f'{Path(source).name}: the item row format was not found')]
    parent = heading.getparent()
    position = parent.index(heading)
    patterns = [copy.deepcopy(element) for element in (heading, table, header, item)]
    phase_patterns = [copy.deepcopy(row) for row in phase[:1]]
    total_patterns = [copy.deepcopy(row) for row in total[-1:]]
    for old_heading, old_table in priced_headings:
        for element in (old_heading, old_table):
            if element.getparent() is not None:
                element.getparent().remove(element)
    heading_pattern, table_pattern, header_pattern, item_pattern = patterns
    inserted = 0
    findings = []
    for number, package in enumerate(packages, 1):
        title = re.sub(r'^\s*(?:SCOPE|SOW)\s*\d+\s*[:\-]\s*', '', package['title'], flags=re.I).strip()
        new_heading = copy.deepcopy(heading_pattern)
        _set_paragraph(new_heading, f'PACKAGE-{number} ({title.upper()})')
        parent.insert(position + inserted, new_heading)
        inserted += 1
        new_table = copy.deepcopy(table_pattern)
        for row in new_table.findall(qn('w:tr')):
            new_table.remove(row)
        new_table.append(copy.deepcopy(header_pattern))
        for row in phase_patterns:
            new_table.append(copy.deepcopy(row))
        groups = [row['title'] for row in package['rows'] if row['kind'] == 'group'] or ['Engineering services']
        for index, group in enumerate(groups, 1):
            row = copy.deepcopy(item_pattern)
            for column, tc in enumerate(_cells(row)):
                if column == 0:
                    if tc.find('.//' + qn('w:numPr')) is None:
                        _set_cell(tc, str(index))
                elif column == description_at:
                    _set_cell(tc, group)
                else:
                    _set_cell(tc, placeholder)
            new_table.append(row)
        for row in total_patterns:
            new_table.append(copy.deepcopy(row))
        parent.insert(position + inserted, new_table)
        inserted += 1
        if number < len(packages):
            parent.insert(position + inserted, parent.makeelement(qn('w:p'), {}))
            inserted += 1
    if phase_patterns:
        findings.append(('WARN', 'SOF_PHASE_ROW_CHECK',
                         f'{Path(target).name}: the phase row "{_text(phase_patterns[0])}" was kept from the template; '
                         f'confirm it matches this tender'))
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    document.save(str(target))
    findings.append(('INFO', 'SOF_UPDATED', f'{Path(target).name}: {len(packages)} package table(s), unpriced'))
    return findings


def validate_unpriced(path):
    """Findings for any price in an unpriced Schedule of Fees (DOCX or XLSX).

    ERROR SOF_CONTAINS_PRICING: a figure in a price, rate, amount or cost column.
    WARN SOF_AMOUNT_IN_TEXT: a currency amount in the text (e.g. a tender cap) to review.
    """
    path = Path(path)
    if path.suffix.casefold() == '.xlsx':
        return _validate_xlsx(path)
    document = Document(str(path))
    findings = []
    for number, table in enumerate(document.element.body.iter(qn('w:tbl')), 1):
        rows = table.findall(qn('w:tr'))
        if not rows:
            continue
        header = _grid(rows[0])
        price_columns = {start for start, tc in header if PRICE_HEADER.search(_text(tc))
                         and 'description' not in _text(tc).casefold()}
        if not price_columns:
            continue
        for index, row in enumerate(rows[1:], 2):
            for start, tc in _grid(row):
                value = _text(tc)
                if start in price_columns and value.casefold() not in PLACEHOLDERS and AMOUNT.search(value):
                    findings.append(('ERROR', 'SOF_CONTAINS_PRICING',
                                     f'{path.name}: table {number} row {index} has "{value}" in a price column; an '
                                     f'unpriced schedule must show only "Quoted" or "NIL"'))
    for paragraph in document.element.body.iter(qn('w:p')):
        if next(paragraph.iterancestors(qn('w:tbl')), None) is not None:
            continue
        text = _text(paragraph)
        for match in CURRENCY_AMOUNT.finditer(text):
            findings.append(('WARN', 'SOF_AMOUNT_IN_TEXT',
                             f'{path.name}: "{match.group(0).strip()}" appears in the text ("{text[:80]}"); confirm it '
                             f'is stated by the tender and not a Rejlers price'))
    return findings


def _validate_xlsx(path):
    from openpyxl import load_workbook

    findings = []
    book = load_workbook(str(path), data_only=False)
    for sheet in book.worksheets:
        price_columns, header_row = set(), None
        for row in sheet.iter_rows():
            labels = [str(cell.value or '') for cell in row]
            if header_row is None and any(PRICE_HEADER.search(label) for label in labels) and \
                    any('description' in label.casefold() or 'item' in label.casefold() for label in labels):
                header_row = row[0].row
                price_columns = {cell.column for cell, label in zip(row, labels) if PRICE_HEADER.search(label)
                                 and 'description' not in label.casefold()}
                continue
            if header_row is None:
                continue
            for cell in row:
                if cell.column not in price_columns or cell.value in (None, ''):
                    continue
                value = str(cell.value).strip()
                if isinstance(cell.value, (int, float)) or (value.casefold() not in PLACEHOLDERS and
                                                             (AMOUNT.search(value) or value.startswith('='))):
                    findings.append(('ERROR', 'SOF_CONTAINS_PRICING',
                                     f'{path.name}: {sheet.title}!{cell.coordinate} has "{value}" in a price column'))
    return findings
