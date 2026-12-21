"""Tables from tender PDFs, read locally (DEC-TP-004). No AI, no network.

Some tender tables carry no text layer: the page is a scan, or the table was printed as vector
outlines. Their cells are read here with local OCR (Tesseract):

* a vector table whose cells have no text: each cell is cut out and read on its own;
* a scanned page (an image and almost no text): the page gets an OCR text layer and its table
  is found from the word layout.

A quantity table (a column headed QTY / Quantity / No. of …) is totalled per column. Where the
breakdown columns add up to the quantity in most rows, a row that does not add up is checked:
one misread digit (OCR confuses 1/7, 3/5/6/8/9, 0/8) is corrected from the row total and
recorded; anything else is marked unverified. Nothing here knows any client or tender.
"""
from __future__ import annotations

import re
import shutil

MAX_OCR_PAGES = 40          # pages per document whose tables are read with OCR
MIN_DRAWINGS = 40           # vector paths on a page whose table text is drawn as outlines
SCANNED_TEXT_CHARS = 40     # a page with less native text than this and an image is a scan
OCR_DPI = 400
QUANTITY_HEAD = re.compile(r'\bqty\b|\bquantit(?:y|ies)\b|\bno\.?\s+of\b|\bnumber\s+of\b', re.I)
QUANTITY_PAGE = re.compile(r'\bqty\b|\bquantit(?:y|ies)\b|\bbreakdown\b|\bestimated\b', re.I)
NUMBER = re.compile(r'^\d{1,3}(?:,\d{3})+$|^\d{1,6}$')
NOT_APPLICABLE = re.compile(r'^(?:n\s*/?\s*a|nil|-+|–)$', re.I)
TOTAL_ROW = re.compile(r'^\s*(?:grand\s+)?total\b', re.I)
CONFUSED = ({'1', '7'}, {'3', '5', '6', '8', '9'}, {'0', '8', '6'})
AGREEMENT = 0.6             # share of complete rows that must add up before rows are repaired


def available():
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return bool(shutil.which('tesseract'))


def _clean(text):
    return re.sub(r'\s+', ' ', str(text or '').replace('|', ' ')).strip(' ]|[')


def number(text):
    """An int, 0 for "N/A", or None when the cell is not a number."""
    value = _clean(text)
    if NOT_APPLICABLE.match(value):
        return 0
    if NUMBER.match(value):
        return int(value.replace(',', ''))
    return None


def _ocr_cell(page, rect):
    import fitz
    import pytesseract
    from PIL import Image

    clip = fitz.Rect(rect) + (1, 1, -1, -1)
    if clip.is_empty or clip.width < 4 or clip.height < 4:
        return ''
    pix = page.get_pixmap(dpi=OCR_DPI, clip=clip)
    image = Image.frombytes('RGB' if pix.n < 4 else 'RGBA', (pix.width, pix.height), pix.samples)
    return _clean(pytesseract.image_to_string(image, config='--psm 6'))


def _grid(page, table, ocr):
    rows = []
    for row in table.rows:
        cells = []
        for rect in row.cells:
            if rect is None:
                cells.append('')
                continue
            text = _clean(page.get_text('text', clip=rect))
            cells.append(text or (_ocr_cell(page, rect) if ocr else ''))
        rows.append(cells)
    return rows


def _scanned(page):
    return len(page.get_text('text').strip()) < SCANNED_TEXT_CHARS and bool(page.get_images())


LINE_DPI = 200


def _runs(indexes, gap=2):
    """Centres of runs of consecutive pixel indexes (one ruled line can be several pixels thick)."""
    out, start, last = [], None, None
    for value in list(indexes) + [None]:
        if value is not None and last is not None and value - last <= gap:
            last = value
            continue
        if start is not None:
            out.append((start + last) // 2)
        start = last = value
    return out


def _image_grid(page):
    """The ruled table of a scanned page, cell by cell, read with OCR: the ruling lines are found in
    the page image (long dark rows; in each row band, dark columns), then every cell is read."""
    import fitz
    import numpy

    pix = page.get_pixmap(dpi=LINE_DPI, colorspace=fitz.csGRAY)
    dark = numpy.frombuffer(pix.samples, numpy.uint8).reshape(pix.height, pix.width) < 140
    lines = _runs(numpy.where(dark.sum(axis=1) > 0.3 * pix.width)[0])
    if len(lines) < 3:
        return []
    bands = []
    for top, bottom in zip(lines, lines[1:]):
        if bottom - top < 8:
            continue
        band = dark[top + 2:bottom - 1]
        bands.append((top, bottom, _runs(numpy.where(band.mean(axis=0) > 0.9)[0])))
    bounds = []
    for x in sorted(x for _, _, xs in bands for x in xs):
        if not bounds or x - bounds[-1] > 6:
            bounds.append(x)
    if len(bounds) < 2:
        return []
    scale = 72 / LINE_DPI
    grid = []
    for top, bottom, xs in bands:
        row = [''] * (len(bounds) - 1)
        for left, right in zip(xs, xs[1:]):
            at = min(range(len(bounds)), key=lambda i: abs(bounds[i] - left))
            if at < len(row) and right - left > 8:
                rect = fitz.Rect((left + 2) * scale, (top + 2) * scale, (right - 2) * scale, (bottom - 2) * scale)
                row[at] = _ocr_cell(page, rect)
        grid.append(row)
    return [grid]


def page_tables(page, *, force_ocr=False):
    """[[row cells…]…] for each table on one page, OCR where the table has no text layer."""
    if _scanned(page):
        return _image_grid(page), True
    found, used = [], False
    # Outlined text: on a page drawn with many vector paths, a cell empty in the text layer may
    # still carry printed text, so each empty cell is read with OCR (cells with text are kept).
    outlined = force_ocr or len(page.get_drawings()) >= MIN_DRAWINGS
    for table in page.find_tables().tables:
        native = _grid(page, table, False)
        native_quantity = quantity_table(native)
        # Outlined text is not itself a reason to OCR every empty cell. Quantity pages commonly
        # contain merged cells and deliberately blank columns; a valid native table already has
        # the required values. OCR is retained for incomplete/scanned quantity tables.
        if outlined and not force_ocr and native_quantity and native_quantity['rows']:
            found.append(native)
            continue
        native_text = ' '.join(cell for row in native for cell in row)
        incomplete_quantity = QUANTITY_HEAD.search(native_text) and any(
            sum(number(cell) is not None for cell in row) >= 2 for row in native
        )
        if outlined and incomplete_quantity and any(not cell for row in native for cell in row):
            ocr = _grid(page, table, True)
            used = used or ocr != native
            native = ocr
        found.append(native)
    return found, used


def candidate_pages(doc):
    """Pages worth reading: quantity wording in the text layer, or a scanned page."""
    pages = []
    for index in range(doc.page_count):
        page = doc[index]
        if _scanned(page) or QUANTITY_PAGE.search(page.get_text('text')):
            pages.append(index)
        if len(pages) >= MAX_OCR_PAGES:
            break
    return pages


def _header(rows):
    """(column names, first data row): data rows have at least two numeric or N/A cells."""
    start = next((i for i, row in enumerate(rows) if sum(1 for cell in row if cell and number(cell) is not None) >= 2),
                 len(rows))
    width = max((len(row) for row in rows), default=0)
    names = [' '.join(row[j] for row in rows[:start] if j < len(row) and row[j]).strip() for j in range(width)]
    # A merged header cell can sit one grid column away from its values: a column with values
    # and no name takes the name of the neighbouring column that has a name and no values.
    has_data = [any(j < len(row) and row[j] for row in rows[start:]) for j in range(width)]
    for j in range(width):
        if has_data[j] and not names[j]:
            for k in (j + 1, j - 1):
                if 0 <= k < width and names[k] and not has_data[k]:
                    names[j], names[k] = names[k], ''
                    break
    return names, start


def _confusable(read, used):
    read, used = str(read), str(used)
    return len(read) == len(used) and read != used and all(
        a == b or any({a, b} <= group for group in CONFUSED) for a, b in zip(read, used))


def quantity_table(rows):
    """Totals of one quantity table, or None.

    {'quantity_column', 'columns': {name: total}, 'total', 'rows', 'corrected': [...], 'unverified': [...]}
    """
    names, start = _header(rows)
    qty = next((j for j, name in enumerate(names) if QUANTITY_HEAD.search(name)), None)
    if qty is None:
        return None
    data = [row for row in rows[start:] if not any(TOTAL_ROW.match(cell or '') for cell in row[:3])]
    breakdown = [j for j in range(qty + 1, len(names))
                 if names[j] and any(j < len(row) and row[j] and number(row[j]) is not None for row in data)]
    values = []
    for row in data:
        cells = [row[j] if j < len(row) else '' for j in [qty, *breakdown]]
        parsed = [number(cell) for cell in cells]
        if parsed[0] is None:
            continue
        values.append({'cells': cells, 'values': parsed})
    complete = [row for row in values if None not in row['values'][1:] and breakdown]
    adds_up = [row for row in complete if sum(row['values'][1:]) == row['values'][0]]
    check = bool(complete) and len(adds_up) >= AGREEMENT * len(complete)
    corrected, unverified = [], []
    for index, row in enumerate(values):
        numbers = row['values']
        if not check or None in numbers[1:] or sum(numbers[1:]) == numbers[0]:
            continue
        fixes = []
        for k in range(1, len(numbers)):
            needed = numbers[0] - (sum(numbers[1:]) - numbers[k])
            if needed > 0 and _confusable(numbers[k], needed):
                fixes.append((k, needed))
        total = sum(numbers[1:])
        if len(fixes) == 1:
            k, needed = fixes[0]
            corrected.append({'row': index + 1, 'column': names[[qty, *breakdown][k]], 'read': numbers[k], 'used': needed})
            numbers[k] = needed
        elif _confusable(numbers[0], total):
            corrected.append({'row': index + 1, 'column': names[qty], 'read': numbers[0], 'used': total})
            numbers[0] = total
        else:
            unverified.append({'row': index + 1, 'cells': row['cells']})
    columns = {names[j]: sum((row['values'][1 + i] or 0) for row in values) for i, j in enumerate(breakdown)}
    return {'quantity_column': names[qty], 'columns': columns, 'total': sum(row['values'][0] for row in values),
            'rows': len(values), 'corrected': corrected, 'unverified': unverified, 'checked_by_row_total': check}


def _same_header(left, right):
    """The same table continued: the same named columns, most names alike (OCR may misread a few)."""
    left = [re.sub(r'\W', '', name).casefold() for name in left]
    right = [re.sub(r'\W', '', name).casefold() for name in right]
    named = [j for j, name in enumerate(left) if name]
    if len(left) != len(right) or named != [j for j, name in enumerate(right) if name] or not named:
        return False
    return sum(1 for j in named if left[j] == right[j]) * 2 >= len(named)


def read_quantities(path, source):
    """Quantity tables of one PDF: [{'source', 'pages', 'ocr', ...quantity_table}] (tables continued
    over pages with the same header are read as one)."""
    import fitz

    doc = fitz.open(path)
    out = []
    for index in candidate_pages(doc):
        tables, used = page_tables(doc[index])
        for rows in tables:
            totals = quantity_table(rows)
            if not totals or not totals['rows']:
                continue
            piece = {'source': source, 'pages': [index + 1], 'ocr': used, **totals}
            last = out[-1] if out else None
            if last and _continued(last, piece):
                _merge(last, piece)
            else:
                out.append(piece)
    return out


def _continued(left, right):
    """The same quantity table continued (on the same or the next page): its breakdown columns
    carry the same names, allowing for a few OCR misreads."""
    if right['pages'][0] - left['pages'][-1] not in (0, 1):
        return False
    return _same_header(list(left['columns']), list(right['columns']))


def _merge(left, right):
    for (name, value), extra in zip(left['columns'].items(), right['columns'].values()):
        left['columns'][name] = value + extra
    offset = left['rows']
    left['total'] += right['total']
    left['rows'] += right['rows']
    left['ocr'] = left['ocr'] or right['ocr']
    left['checked_by_row_total'] = left['checked_by_row_total'] and right['checked_by_row_total']
    left['corrected'] += [dict(item, row=item['row'] + offset) for item in right['corrected']]
    left['unverified'] += [dict(item, row=item['row'] + offset) for item in right['unverified']]
    if right['pages'][-1] not in left['pages']:
        left['pages'].append(right['pages'][-1])
