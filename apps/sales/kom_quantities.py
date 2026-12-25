"""Package quantities of the tender for the kick-off meeting (no AI).

Some tenders attach one quantity sheet per work package: rows of items (well types, manifolds,
facilities) with counts by scope (demolition, construction) and location, a column-total row, a
stated total and numbered notes. The tender text RADAI stores keeps one table cell per line, so the
columns are lost there; the sheets are read from the stored tender PDF with the table reader the RFT
structure already uses (PyMuPDF find_tables), on the pages whose stored text looks like such a sheet.

Rules:
- Every quantity keeps its row label, scope column, location columns, notes and file/page.
- Quantities of different scopes (demolition, construction) or kinds (designs, wells, flowlines,
  infrastructure) are never added together.
- A stated total that disagrees with its rows becomes a clarification question; nothing is corrected.
- A table that looks like a quantity sheet but cannot be mapped column by column is reported as
  unsupported, never guessed. A file that cannot be opened is reported, never skipped silently.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

MAX_FILES = 8              # tender PDFs read for quantity sheets
MAX_PAGES = 80             # candidate pages read across those files
_SCOPE = re.compile(r'\bscope\b', re.I)
_PACKAGE = re.compile(r'\bpackage[\s\-–]*(\d+[a-z]?(?:\.\d+)*[a-z]?)\b', re.I)
_TOTAL = re.compile(r'^total\b', re.I)
_TOTAL_COLUMN = re.compile(r'^(?:row\s+)?total$', re.I)
_DESIGN = re.compile(r'\b(standard|typical)\b', re.I)
_DEMOLITION = re.compile(r'demoli|dismantl|remov|decommission', re.I)
_CONSTRUCTION = re.compile(r'construct|install|erect|\bnew\b', re.I)
_WELL = re.compile(r'\bwells?\b', re.I)
_NOT_WELL = re.compile(r'\bwell\s*head\b|\bwellbay\b', re.I)
_CLUSTER = re.compile(r'^\s*clusters?\b', re.I)
_EMPTY = {'', '-', '–', '—', 'nil', 'n/a'}
_NOTE_SPLIT = re.compile(r'(?:^|(?<=[\s/.]))(\d{1,2})\s*\)\s*')
_NOTE_LEAD = re.compile(r'^\s*notes?\s*:?\s*', re.I)
# "Total number wells - 40 nos.", "Total number of Flowlines - 10 nos.", "total number 90 wells shall …"
_NOTE_QUANTITY = re.compile(r'\btotal\s+(?:number\s+)?(?:of\s+)?(?:(\d+)\s+)?(wel(?:ls?|sl)|flow\s*lines?)\b'
                            r'(?!\s*/)(?:\s*[-–:]\s*(\d+))?', re.I)
_DESIGN_BASIS = re.compile(r'\bconsider(?:ed)?\s+for\b', re.I)
# Stored-text test for a candidate page: two or more short scope-column headings and a total.
_SHORT_SCOPE_LINE = re.compile(r'(?m)^\s*(?:\S+\s+){0,3}scope\s*$', re.I)
_TOTAL_WORD = re.compile(r'\btotal\b', re.I)


def _clean(value):
    return ' '.join(str(value or '').split())


def _value(cell):
    """None (empty), a number, or the text when the cell holds something else."""
    text = _clean(cell).replace(',', '')
    if text.casefold() in _EMPTY:
        return None
    if re.fullmatch(r'\d+(?:\.\d+)?', text):
        number = float(text)
        return int(number) if number.is_integer() else number
    return text


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def row_kind(label):
    """'well', 'cluster' or 'infrastructure' from the row's own label."""
    if _WELL.search(_NOT_WELL.sub('', label)):   # "Well Head Control Panel" is equipment, not a well
        return 'well'
    if _CLUSTER.search(label):
        return 'cluster'
    return 'infrastructure'


def scope_kind(label):
    if _DEMOLITION.search(label):
        return 'demolition'
    if _CONSTRUCTION.search(label):
        return 'construction'
    return 'other'


NOUNS = {'well': ('well', 'wells'), 'cluster': ('cluster', 'clusters'),
         'infrastructure': ('infrastructure item', 'infrastructure items')}


def _count(number, kind):
    singular, plural = NOUNS[kind]
    return f'{_fmt(number)} {singular if number == 1 else plural}'


def _fmt(number):
    return f'{number:,}' if isinstance(number, int) else f'{number:,.2f}'.rstrip('0').rstrip('.')


def parse_notes(texts):
    """Numbered notes in the tender's order: [{'number', 'text'}]. Blocks read out of order are sorted by
    their own numbers; a block holding several numbered notes is split; repeats are dropped."""
    notes, seen = [], set()
    for order, block in enumerate(texts or []):
        block = _NOTE_LEAD.sub('', _clean(str(block).replace('\n', ' / ')))
        parts = _NOTE_SPLIT.split(block)
        lead = parts[0].strip(' /')
        if lead:
            notes.append((99, order, 0, None, lead))
        for index in range(1, len(parts) - 1, 2):
            text = parts[index + 1].strip(' /')
            if text:
                notes.append((int(parts[index]), order, index, parts[index], text))
    result = []
    for _, _, _, number, text in sorted(notes, key=lambda note: note[:3]):
        key = (number, text.casefold())
        if key in seen:
            continue
        seen.add(key)
        result.append({'number': number, 'text': text})
    return result


def note_quantities(notes):
    """Quantities the notes state: [{'kind': 'wells'|'flowlines', 'quantity', 'basis', 'note'}].
    'basis' is 'design basis' when the note says the number is to be considered for the design."""
    result = []
    for note in notes:
        for match in _NOTE_QUANTITY.finditer(note['text']):
            number = match.group(1) or match.group(3)
            if not number:
                continue
            kind = 'flowlines' if match.group(2).lower().startswith('flow') else 'wells'
            basis = 'design basis' if _DESIGN_BASIS.search(note['text'][match.start():]) else 'stated'
            result.append({'kind': kind, 'quantity': int(number), 'basis': basis, 'note': note['number'] or ''})
    return result


class Unsupported(ValueError):
    """A quantity sheet whose columns cannot be mapped without guessing."""


def read_sheet(rows, notes=(), source_file='', source_page=''):
    """One quantity sheet from a table's rows (lists of cell texts), or None when the table is not a
    quantity sheet. Raises Unsupported when it is one but cannot be mapped reliably."""
    cells = [[_clean(cell) for cell in row] for row in rows or []]
    width = max((len(row) for row in cells), default=0)
    cells = [row + [''] * (width - len(row)) for row in cells]
    group_at = next((index for index, row in enumerate(cells)
                     if any(row[1:]) and all(_SCOPE.search(cell) for cell in row[1:] if cell)
                     and not _number(_value(row[0]))), None)
    if group_at is None or width < 3:
        return None
    if group_at + 1 >= len(cells):
        raise Unsupported('the scope headings have no column labels under them')
    package = next((match.group(1) for row in cells[:group_at] for cell in row[1:]
                    for match in [_PACKAGE.search(cell)] if match), None)
    title = next((cell for row in cells[:group_at] for cell in row if cell), '')
    if package is None:
        match = _PACKAGE.search(title)
        package = match.group(1) if match else None
    if package is None:
        raise Unsupported('no package identifier above the scope headings')
    starts = [(col, cells[group_at][col]) for col in range(1, width) if cells[group_at][col]]
    groups = []
    for index, (start, label) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else width
        groups.append({'label': label, 'kind': scope_kind(label), 'columns': list(range(start, end))})
    labels = cells[group_at + 1]
    total_columns = {col for col in range(1, width) if _TOTAL_COLUMN.match(labels[col])}
    for group in groups:
        group['locations'] = [col for col in group['columns'] if col not in total_columns]

    data, column_totals, stated = [], None, {}
    for row in cells[group_at + 2:]:
        values = {col: _value(row[col]) for col in range(1, width)}
        texts = [value for value in values.values() if value is not None and not _number(value)]
        filled = {col: value for col, value in values.items() if _number(value)}
        if texts:
            raise Unsupported(f'text "{texts[0][:40]}" in a quantity column of row "{row[0][:40]}"')
        if not row[0] and not filled:
            continue
        unmapped = [col for col in filled if not any(col in group['columns'] for group in groups)]
        if unmapped:
            raise Unsupported(f'a quantity outside the scope columns in row "{row[0][:40] or "(no label)"}"')
        unlabelled = [col for col in filled if not labels[col] and filled[col]]
        if unlabelled and row[0] and not _TOTAL.match(row[0]):
            raise Unsupported(f'a quantity in a column without a label in row "{row[0][:40]}"')
        if not row[0]:
            if column_totals is not None:
                raise Unsupported('two unlabelled total rows')
            column_totals = filled
        elif _TOTAL.match(row[0]):
            for group in groups:
                inside = [filled[col] for col in group['columns'] if col in filled]
                if len(inside) > 1:
                    raise Unsupported(f'more than one stated total under "{group["label"]}"')
                if inside:
                    stated[group['label']] = (inside[0], row[0])
        else:
            data.append((row[0], filled))

    sheet_groups, issues = [], []
    for group in groups:
        items, calculated = [], 0
        for label, filled in data:
            locations = {labels[col]: filled[col] for col in group['locations'] if filled.get(col)}
            if not locations:
                continue
            quantity = sum(locations.values())
            row_total = next((filled[col] for col in group['columns'] if col in total_columns and col in filled), None)
            if row_total is not None and row_total != quantity:
                issues.append(f'"{label}" ({group["label"]}): the row total is {_fmt(row_total)} but its location '
                              f'columns add to {_fmt(quantity)}')
            items.append({'label': label, 'kind': row_kind(label), 'quantity': quantity, 'locations': locations})
            calculated += quantity
        stated_value, stated_label = stated.get(group['label'], (None, ''))
        listed = (sum(column_totals.get(col, 0) for col in group['locations'])
                  if column_totals is not None else None)
        # One question per disagreeing scope column, naming every total that disagrees.
        parts = []
        if stated_value is not None and stated_value != calculated:
            parts.append(f'the sheet states {_fmt(stated_value)} ("{stated_label}")')
        if listed is not None and listed != calculated and listed != stated_value:
            parts.append(f'its column totals add to {_fmt(listed)}')
        if parts:
            # Where the rows and the column totals part, so the team knows which column to check.
            columns = [f'{labels[col]}: rows {_fmt(sum(filled.get(col, 0) for _, filled in data))}, '
                       f'column total {_fmt(column_totals.get(col, 0))}'
                       for col in group['locations']
                       if column_totals is not None and sum(filled.get(col, 0) for _, filled in data)
                       != column_totals.get(col, 0)]
            issues.append(f'{group["label"]}: the listed rows add to {_fmt(calculated)} but ' + ' and '.join(parts)
                          + (f' ({"; ".join(columns)})' if columns else ''))
        if not items and not stated_value:
            sheet_groups.append({'label': group['label'], 'kind': group['kind'], 'calculated': 0, 'items': [],
                                 'stated': stated_value, 'stated_label': stated_label, 'summary': ''})
            continue
        sheet_groups.append({'label': group['label'], 'kind': group['kind'], 'calculated': calculated,
                             'items': items, 'stated': stated_value, 'stated_label': stated_label,
                             'summary': _summary(items, calculated, stated_label)})
    if not any(group['items'] for group in sheet_groups) and not data:
        raise Unsupported('no quantity rows under the scope headings')
    parsed = parse_notes(notes)
    return {'package': package, 'title': title, 'source_file': source_file, 'source_page': source_page,
            'groups': sheet_groups, 'notes': parsed, 'note_quantities': note_quantities(parsed),
            'issues': issues}


def _summary(items, calculated, stated_label):
    """What a scope column counts, in the sheet's own terms: designs when the sheet's total says the rows
    are standard or typical packages, else by the kind of its rows (never added across kinds)."""
    design = _DESIGN.search(stated_label or '')
    if design:
        noun = 'design' if calculated == 1 else 'designs'
        return f'{_fmt(calculated)} {design.group(1).lower()} {noun}'
    kinds = {}
    for item in items:
        kinds[item['kind']] = kinds.get(item['kind'], 0) + item['quantity']
    if len(kinds) == 1:
        return _count(calculated, next(iter(kinds)))
    noun = _TOTAL.sub('', stated_label or '').strip(' :-').lower()
    if noun:   # the sheet's own name for a mixed list ("facilities + wells")
        return f'{_fmt(calculated)} {noun}'
    return ', '.join(_count(kinds[kind], kind) for kind in NOUNS if kind in kinds)


def sheet_line(sheet, separator='; '):
    """(package, quantities by scope, note quantities) texts of one sheet for the presentation; the scope
    columns and the note quantities are joined with `separator`."""
    name = sheet['title']
    match = _PACKAGE.search(name)
    if match:
        name = name[match.end():].strip(' -–:')
    # The document's own name printed under the title ("… requirements. WELL LIST") is a running header.
    tail = re.search(r'[.)\s]((?:[A-Z][A-Z&/-]+\s*){1,4})$', name)
    if tail and _clean(tail.group(1)).casefold() in re.sub(r'[_\-]+', ' ', sheet.get('source_file') or '').casefold():
        name = name[:tail.start(1)].strip(' -–:')
    package = f"{sheet['package']}: {name}" if name else sheet['package']
    scopes = separator.join(f"{group['label']}: {group['summary']}" for group in sheet['groups'] if group['summary'])
    notes = separator.join(
        (f"Design basis: {_fmt(row['quantity'])} {row['kind']}" if row['basis'] == 'design basis'
         else f"{row['kind'].capitalize()}: {_fmt(row['quantity'])}") + (f" (note {row['note']})" if row['note'] else '')
        for row in sheet['note_quantities'])
    return package, scopes, notes


def questions(quantities):
    """Clarification questions from totals that disagree: [{'question', 'source_file', 'source_page'}]."""
    rows = []
    for sheet in (quantities or {}).get('sheets') or []:
        for issue in sheet.get('issues') or []:
            rows.append({'question': f"Package {sheet['package']} quantities: {issue}. Which quantity governs?",
                         'source_file': sheet.get('source_file') or '', 'source_page': sheet.get('source_page') or ''})
    return rows


def candidate_pages(source):
    """Page numbers of a stored source whose text looks like a quantity sheet."""
    pages = []
    for chunk in source.get('chunks') or []:
        if not isinstance(chunk, dict):
            continue
        text = str(chunk.get('text') or '')
        match = re.search(r'(\d+)', str(chunk.get('location') or ''))
        if match and len(_SHORT_SCOPE_LINE.findall(text)) >= 2 and _TOTAL_WORD.search(text):
            pages.append(int(match.group(1)))
    return sorted(set(pages))


def read_pdf_sheets(data, pages, source_file):
    """(sheets, unsupported) from the given pages of one PDF."""
    import pymupdf

    sheets, unsupported = [], []
    with pymupdf.open(stream=data, filetype='pdf') as document:
        for number in pages:
            if not 1 <= number <= document.page_count:
                continue
            page = document[number - 1]
            tables = page.find_tables().tables
            boxes = [pymupdf.Rect(table.bbox) for table in tables]
            # The sheet's notes: text blocks outside its tables.
            outside = [block[4] for block in page.get_text('blocks')
                       if block[4].strip() and not any(pymupdf.Rect(block[:4]).intersects(box) for box in boxes)
                       and re.search(r'\d\s*\)', block[4])]
            found = False
            for table in tables:
                try:
                    sheet = read_sheet(table.extract(), outside, source_file, f'p. {number}')
                except Unsupported as error:
                    unsupported.append({'source_file': source_file, 'source_page': f'p. {number}',
                                        'reason': str(error)})
                    found = True
                    continue
                if sheet:
                    sheets.append(sheet)
                    found = True
            if not found:
                unsupported.append({'source_file': source_file, 'source_page': f'p. {number}',
                                    'reason': 'the page text lists scope columns but no table could be read'})
    return sheets, unsupported


def package_quantities(quote, actor):
    """{'job_id', 'status', 'sheets', 'unsupported', 'unavailable'} of the proposal's tender, or {} when the
    tender has no page that looks like a quantity sheet. status: read | partial | unsupported | unavailable."""
    from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
    from rest_framework.exceptions import APIException

    from .kom_registers import _file
    from .kom_sources import latest_tender_job
    from .private_attachments import download_private_file
    from .proposal_figures import MAX_TENDER_FILE_BYTES, _tender_uploads

    job = latest_tender_job(quote)
    sources = ((job.summary or {}).get('read_sources') or []) if job else []
    wanted = [(source, candidate_pages(source)) for source in sources]
    wanted = {str(source.get('source_key')): (source, pages) for source, pages in wanted if pages}
    if not wanted:
        return {}
    sheets, unsupported, unavailable, budget = [], [], [], MAX_PAGES
    uploads = {key: (upload, rel) for upload, key, rel in _tender_uploads(quote.deal, [w[0] for w in wanted.values()])}
    for key, (source, pages) in list(wanted.items())[:MAX_FILES]:
        name = _file(PurePosixPath(str(source.get('source_path') or source.get('source_name') or '')
                                   .replace('\\', '/')).name)
        found = uploads.get(key)
        if found is None:
            unavailable.append({'source_file': name, 'reason': 'the stored tender PDF was not found'})
            continue
        upload, _ = found
        if upload.size > MAX_TENDER_FILE_BYTES:
            unavailable.append({'source_file': name, 'reason': 'the file exceeds the supported read size'})
            continue
        if len(pages) > budget:
            unavailable.append({'source_file': name, 'reason': f'only the first {budget} candidate pages were read'})
            pages = pages[:budget]
        budget -= len(pages)
        try:
            handle, _ = download_private_file(quote.deal, actor, upload.folder_key, f'radai-{upload.pk}')
            with handle:
                data = handle.read()
            found_sheets, found_unsupported = read_pdf_sheets(data, pages, name)
        except (DjangoPermissionDenied, APIException, OSError, RuntimeError, ValueError) as error:
            unavailable.append({'source_file': name, 'reason': f'the file could not be read ({type(error).__name__})'})
            continue
        sheets += found_sheets
        unsupported += found_unsupported
    if len(wanted) > MAX_FILES:
        unavailable.append({'source_file': '', 'reason': f'only {MAX_FILES} tender files were read for quantity sheets'})
    status = ('read' if sheets and not unsupported and not unavailable else 'partial' if sheets
              else 'unsupported' if unsupported else 'unavailable')
    return {'job_id': str(job.pk), 'status': status, 'sheets': sheets, 'unsupported': unsupported,
            'unavailable': unavailable}


def scope_facts(quantities):
    """(text, source_file, source_page) lines for the Scope of work item."""
    if not quantities:
        return []
    sheets = quantities.get('sheets') or []
    lines = []
    if sheets:
        files = list(dict.fromkeys(sheet['source_file'] for sheet in sheets))
        pages = [sheet['source_page'] for sheet in sheets]
        where = pages[0] if len(pages) == 1 else f"{pages[0]}–{pages[-1].removeprefix('p. ')}".replace('p. ', 'pp. ', 1)
        issues = sum(len(sheet['issues']) for sheet in sheets)
        lines.append((f"Package quantities: {len(sheets)} package sheet{'s' if len(sheets) != 1 else ''} read, by scope "
                      f"and location (demolition and construction kept separate)"
                      + (f"; {issues} total{'s' if issues != 1 else ''} to clarify" if issues else ''),
                      files[0] if len(files) == 1 else ', '.join(files), where if len(files) == 1 else ''))
    problems = [f"{row['source_file']} {row['source_page']} ({row['reason']})" for row in quantities.get('unsupported') or []]
    problems += [f"{row['source_file'] or 'tender files'} ({row['reason']})" for row in quantities.get('unavailable') or []]
    if problems:
        lines.append(('Package quantity tables not read reliably: ' + '; '.join(problems[:4])
                      + (f' and {len(problems) - 4} more' if len(problems) > 4 else '') + '. Confirm them in the meeting.',
                      '', ''))
    return lines
