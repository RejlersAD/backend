"""PDF reader: page text without running headers/footers, plus tables as labelled rows.

Running headers and footers are found by position and repetition (a line in the top or bottom
margin of most pages), never by matching any particular wording.
"""
from collections import Counter
import re
import time

from .spreadsheet import Sheet, render_sheet
from .text import normalise, repair_hyphenation

MAX_TEXT = 2_000_000
EDGE_LINES = 3
MARGIN = 0.1  # share of the page height at the top and bottom where running headers sit
TABLE_SECONDS = 15  # table detection budget per document; text is always read in full
MIN_RULING, MAX_RULING = 4, 3000  # line and rectangle count of a page worth checking for tables


def _signature(line):
    return re.sub(r'\d+', '#', ' '.join(line.casefold().split()))


def _inside(block, box):
    x = (block[0] + block[2]) / 2
    y = (block[1] + block[3]) / 2
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _may_hold_table(page):
    """Table detection needs ruling lines; pages without them, or full of vector art, are skipped.

    Detection is the slow part of reading a PDF, and on a page with no lines or rectangles it
    finds nothing anyway. Pages with thousands of paths are drawings, not tables.
    """
    try:
        ruling = sum(1 for path in page.get_cdrawings() for item in path.get('items', ()) if item[0] in {'l', 're', 'qu'})
    except Exception:
        return False
    return MIN_RULING <= ruling <= MAX_RULING


def read_pdf(data):
    """Return ([(location, text)], diagnostic)."""
    import pymupdf

    doc = pymupdf.open(stream=data, filetype='pdf')
    pages, tables, diagnostic = [], [], ''
    started = time.monotonic()
    try:
        for number, page in enumerate(doc, 1):
            boxes = []
            if time.monotonic() - started < TABLE_SECONDS and _may_hold_table(page):
                try:
                    found = page.find_tables()
                except Exception:  # malformed drawings: keep the page text
                    found = None
                for index, table in enumerate(getattr(found, 'tables', None) or [], 1):
                    rows = [[' '.join(str(cell or '').split()) for cell in row] for row in table.extract()]
                    if len(rows) < 2 or max((len(row) for row in rows), default=0) < 2:
                        continue  # a framed paragraph, not a table
                    rendered = render_sheet(Sheet(name='', rows=rows))
                    if rendered.strip():
                        boxes.append(tuple(table.bbox))
                        tables.append((number, f'Page {number}, table {index}', rendered))
            lines, height = [], page.rect.height or 1
            for block in page.get_text('blocks', sort=True):
                if block[6] != 0 or any(_inside(block, box) for box in boxes):
                    continue  # images, and text already read as a table
                margin = block[3] <= height * MARGIN or block[1] >= height * (1 - MARGIN)
                lines.extend((line, margin) for line in normalise(block[4]).split('\n') if line.strip())
            pages.append((number, lines, bool(boxes)))
    finally:
        doc.close()

    # Lines repeated in a page margin on most pages are running headers or footers.
    def edge(lines, position):
        return (position < EDGE_LINES or position >= len(lines) - EDGE_LINES) and lines[position][1]

    counts = Counter()
    for _, lines, _ in pages:
        edges = {_signature(line) for position, (line, _) in enumerate(lines) if edge(lines, position)}
        counts.update(edges)
    threshold = max(3, int(0.4 * len(pages)) + 1)
    running = {key for key, count in counts.items() if len(pages) >= 3 and count >= threshold}

    pieces, total = [], 0
    for number, lines, had_tables in pages:
        kept = [line for position, (line, _) in enumerate(lines)
                if not (edge(lines, position) and _signature(line) in running)]
        text = repair_hyphenation('\n'.join(kept)).strip()
        if not text and not had_tables:
            diagnostic = diagnostic or 'some_pages_have_no_text'
        if total + len(text) > MAX_TEXT:
            text, diagnostic = text[:MAX_TEXT - total], 'text_limit'
        if text:
            pieces.append((f'Page {number}', text))
            total += len(text)
        pieces.extend((location, rendered) for page_number, location, rendered in tables if page_number == number)
        if total >= MAX_TEXT:
            break
    return pieces, diagnostic
