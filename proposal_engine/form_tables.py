"""The tables of a client form, read from the lines and cells the client drew.

A table is kept as positioned cells (`Grid`) until the whole form is read, so a table that runs over
several pages is one table again. `block` then gives the plain rows a reviewer edits and the
`cell_layout` (merged cells, shading, alignment) that prints them as the client did. No wording is
changed and nothing is guessed: a grid that cannot be resolved is marked unreliable, and the form is
then printed from the client's own pages.
"""
from __future__ import annotations

import re
from collections import Counter

MAX_HEAD = 4   # rows a repeated table header may have
THIN_COLUMN, THIN_ROW = 10.0, 5.5   # points: a strip between two rules, not a column or a row
# Wingdings arrows; every other symbol glyph is a tick box or a bullet (form_builder._symbols).
ARROWS = {'\uf0df': '←', '\uf0e0': '→', '\uf0e1': '↑', '\uf0e2': '↓', '\uf0e8': '→'}
LIST_MARK = re.compile(r'^(?:•|☐|[A-Z]\.\s|\(?[a-z0-9]{1,3}[.)]\s|[–\-]\s)')


class Line:
    """Text printed on one line inside one cell."""

    def __init__(self, text, box, bold, vertical=False):
        self.text, self.box, self.bold, self.vertical = text, box, bold, vertical


def page_lines(page, symbols, boxes=()):
    """[(characters: [(char, x, y)], bold, bbox, vertical)] of the page, symbols replaced by plain
    characters, plus the drawn tick boxes."""
    out = []
    for block in page.get_text('rawdict')['blocks']:
        if block.get('type') != 0:
            continue
        for line in block['lines']:
            vertical = abs(line['dir'][1]) > 0.7
            chars = []
            for span in line['spans']:
                bold = 'bold' in span['font'].casefold() or bool(span['flags'] & 16)
                for char in span['chars']:
                    text = ARROWS.get(char['c']) or symbols({'text': char['c'], 'font': span['font']})
                    chars.append((text, char['bbox'], bold))
            if chars:
                out.append((chars, vertical))
    for x0, y0, x1, y1 in boxes:
        out.append(([('☐', (x0, y0, x1, y1), False)], False))
    return out


def _snap(edges, limit, weight, empty):
    """Edges without the strips between two close rules. Returns {edge: kept edge}."""
    kept = sorted(edges)
    move = {edge: edge for edge in kept}
    while len(kept) > 2:
        strips = [(b - a, a, b) for a, b in zip(kept, kept[1:]) if b - a < limit and empty(a, b)]
        if not strips:
            break
        _, a, b = min(strips)
        if a == kept[0]:
            gone, stays = b, a
        elif b == kept[-1]:
            gone, stays = a, b
        else:
            gone, stays = (a, b) if weight[a] <= weight[b] else (b, a)
        kept.remove(gone)
        for edge, target in move.items():
            if target == gone:
                move[edge] = stays
    return move


def _cluster(values, tolerance=2.5):
    """{value: representative} for coordinates that are one rule."""
    out, group = {}, []
    for value in sorted(values):
        if group and value - group[-1] > tolerance:
            for item in group:
                out[item] = sum(group) / len(group)
            group = []
        group.append(value)
    for item in group:
        out[item] = sum(group) / len(group)
    return out


class Grid:
    """Positioned cells: {'x0','x1' (points), 'r0','r1' (rows), 'lines': [Line], 'fill'}."""

    title = False   # a form's title block at the head of the page
    head = 0        # rows the client repeats on every page
    dropped = ''    # the text of the repeated header rows, which print once here and repeat in Word

    def __init__(self, bbox, rows, cells, reliable=True):
        self.bbox, self.rows, self.cells, self.reliable = bbox, rows, cells, reliable

    def text(self):
        return ' '.join(line.text for cell in self.cells for line in cell['lines'])


def _luminance(rgb):
    return 0.3 * rgb[0] + 0.59 * rgb[1] + 0.11 * rgb[2]


def read_grid(table, lines, fills):
    """A `Grid` from a PyMuPDF table, the page's text lines and its filled rectangles."""
    boxes = list(dict.fromkeys(tuple(cell) for cell in table.cells if cell))
    if not boxes:
        return None
    xs = _cluster([v for box in boxes for v in (box[0], box[2])])
    ys = _cluster([v for box in boxes for v in (box[1], box[3])])
    boxes = list(dict.fromkeys((xs[b[0]], ys[b[1]], xs[b[2]], ys[b[3]]) for b in boxes))
    boxes = [b for b in boxes if b[2] > b[0] and b[3] > b[1]]
    weight_x, weight_y = Counter(), Counter()
    for x0, y0, x1, y1 in boxes:
        for x in (x0, x1):
            weight_x[x] += y1 - y0
        for y in (y0, y1):
            weight_y[y] += x1 - x0
    left, top, right, bottom = table.bbox
    chars = []
    for index, (line, vertical) in enumerate(lines):
        for text, box, bold in line:
            x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            if left - 1 <= x <= right + 1 and top - 1 <= y <= bottom + 1:
                chars.append((index, text, box, bold, vertical, x, y))

    def empty_column(a, b):   # upright text never stands in so narrow a strip
        return not any(a <= x <= b and text.strip() and not vertical and (box[2] - box[0]) < (b - a)
                       and _fits(a, b, index) for index, text, box, _, vertical, x, _ in chars)

    spans = {}
    for index, text, box, _, vertical, _, _ in chars:
        if text.strip() and not vertical:
            old = spans.get(index)
            spans[index] = (min(box[0], old[0]), max(box[2], old[1])) if old else (box[0], box[2])

    def _fits(a, b, index):
        found = spans.get(index)
        return bool(found) and found[0] >= a - 1 and found[1] <= b + 1

    move_x = _snap(set(xs.values()), THIN_COLUMN, weight_x, empty_column)
    move_y = _snap(set(ys.values()), THIN_ROW, weight_y, lambda a, b: True)
    placed, collapsed = {}, []
    for x0, y0, x1, y1 in boxes:
        box = (move_x[x0], move_y[y0], move_x[x1], move_y[y1])
        (placed.setdefault(box, []) if box[2] > box[0] and box[3] > box[1] else collapsed).append((x0, y0, x1, y1))
    row_edges = sorted({v for box in placed for v in (box[1], box[3])})
    column_edges = sorted({v for box in placed for v in (box[0], box[2])})
    if len(row_edges) < 2 or len(column_edges) < 2:
        return None
    reliable = True
    # Each place of the grid belongs to one cell. A cell drawn across others (an L-shaped area) is not a table.
    owner = {}
    for box in sorted(placed, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])):
        for r in range(row_edges.index(box[1]), row_edges.index(box[3])):
            for c in range(column_edges.index(box[0]), column_edges.index(box[2])):
                if (r, c) in owner:
                    reliable = False
                owner.setdefault((r, c), box)
    cells = {box: {'x0': box[0], 'x1': box[2], 'r0': row_edges.index(box[1]), 'r1': row_edges.index(box[3]),
                   'y0': box[1], 'y1': box[3], 'lines': [], 'fill': None} for box in placed}
    for r in range(len(row_edges) - 1):   # a place no rule closed (a missing border) is a blank cell
        for c in range(len(column_edges) - 1):
            if (r, c) not in owner:
                box = (column_edges[c], row_edges[r], column_edges[c + 1], row_edges[r + 1])
                owner[(r, c)] = box
                cells[box] = {'x0': box[0], 'x1': box[2], 'r0': r, 'r1': r + 1, 'y0': box[1], 'y1': box[3],
                              'lines': [], 'fill': None}

    def at(x, y):
        c = next((i for i in range(len(column_edges) - 1) if x <= column_edges[i + 1]), len(column_edges) - 2)
        r = next((i for i in range(len(row_edges) - 1) if y <= row_edges[i + 1]), len(row_edges) - 2)
        return owner[(r, c)]

    pieces = {}
    for index, text, box, bold, vertical, x, y in chars:
        pieces.setdefault((at(x, y), index), []).append((text, box, bold, vertical))
    for (box, _), found in pieces.items():
        text = ''.join(item[0] for item in found)
        if not text.strip():
            continue
        shown = [item for item in found if item[0].strip()]
        cells[box]['lines'].append(Line(
            re.sub(r'[ \t\xa0]+', ' ', text).strip(),
            (min(i[1][0] for i in shown), min(i[1][1] for i in shown), max(i[1][2] for i in shown), max(i[1][3] for i in shown)),
            all(item[2] for item in shown), found[0][3]))
    for cell in cells.values():
        area = (cell['x1'] - cell['x0']) * (cell['y1'] - cell['y0'])
        shades = Counter()
        for (x0, y0, x1, y1), rgb in fills:
            wide, high = min(x1, cell['x1']) - max(x0, cell['x0']), min(y1, cell['y1']) - max(y0, cell['y0'])
            if wide > 0 and high > 0:
                shades[rgb] += wide * high
        if shades and shades.most_common(1)[0][1] >= 0.6 * area:
            cell['fill'] = shades.most_common(1)[0][0]
    return Grid(tuple(table.bbox), len(row_edges) - 1, list(cells.values()), reliable)


def page_fills(page):
    """[(rectangle, rgb)] of the coloured areas (not the rules) drawn on the page."""
    out = []
    for drawing in page.get_drawings():
        rgb = drawing.get('fill')
        if rgb is None or len(rgb) != 3 or min(rgb) > 0.97:
            continue
        for item in drawing.get('items') or []:
            if item[0] == 're' and item[1].width > 4 and item[1].height > 4:
                out.append((tuple(item[1]), tuple(rgb)))
    return out


# --- one table over several pages ------------------------------------------------------------

def _rows(grid):
    rows = [[] for _ in range(grid.rows)]
    for cell in sorted(grid.cells, key=lambda c: c['x0']):
        rows[cell['r0']].append(cell)
    return rows


def _row_text(cells):
    return tuple(' '.join(cell_text(cell)[0].split()) for cell in cells)


def continues(first, second):
    """True when `second` (the next page's table) has the same outer borders as `first`."""
    return abs(first.bbox[0] - second.bbox[0]) <= 6 and abs(first.bbox[2] - second.bbox[2]) <= 6


def _repeated_head(first, second):
    """Rows at the top of `second` that repeat the top rows of `first`: the header the client prints on
    every page."""
    count, named = 0, False
    for above, below in zip(_rows(first)[:MAX_HEAD], _rows(second)[:MAX_HEAD]):
        if _row_text(above) != _row_text(below):
            break
        count, named = count + 1, named or any(_row_text(above))
    count = count if named else 0
    while count and any(cell['r0'] < count < cell['r1'] for grid in (first, second) for cell in grid.cells):
        count -= 1   # a merged cell reaches below: not a clean cut
    return count


def join(first, second):
    """`second` added under `first`: its repeated header rows are dropped, and a row split by the page
    break is one row again."""
    rows, head = _rows(second), _repeated_head(first, second)
    dropped = first.dropped + ''.join(f'\n{line.text}' for row in rows[:head] for cell in row for line in cell['lines'])
    if head:
        second = Grid(second.bbox, second.rows - head, [
            {**cell, 'r0': cell['r0'] - head, 'r1': cell['r1'] - head} for cell in second.cells if cell['r0'] >= head],
            second.reliable)
        rows = rows[head:]
    if not rows or not second.rows:
        first.dropped = dropped
        return first
    cells, base = list(first.cells), first.rows
    top = rows[0]
    last = [cell for cell in cells if cell['r1'] == base]
    if (len(top) > 1 and not cell_text(top[0])[0].strip() and all(cell['r1'] == 1 for cell in top)
            and any(re.match(r'[a-z(]', cell_text(cell)[0].strip()) for cell in top)):
        for cell in top:   # the rest of the row above
            above = next((c for c in last if abs(c['x0'] - cell['x0']) <= 8 and abs(c['x1'] - cell['x1']) <= 8), None)
            if above is None:
                break
            if cell['lines']:   # its lines follow the ones above, so a sentence runs on
                down = max((line.box[3] for line in above['lines']), default=0) - min(line.box[1] for line in cell['lines']) + 1
                above['lines'] = above['lines'] + [
                    Line(line.text, (line.box[0], line.box[1] + down, line.box[2], line.box[3] + down), line.bold, line.vertical)
                    for line in cell['lines']]
        else:
            second = Grid(second.bbox, second.rows - 1, [
                {**cell, 'r0': cell['r0'] - 1, 'r1': cell['r1'] - 1} for cell in second.cells if cell['r0'] > 0], second.reliable)
    cells += [{**cell, 'r0': cell['r0'] + base, 'r1': cell['r1'] + base} for cell in second.cells]
    joined = Grid((first.bbox[0], first.bbox[1], first.bbox[2], second.bbox[3]), base + second.rows, cells,
                  first.reliable and second.reliable)
    joined.head, joined.title, joined.dropped = max(first.head, head), first.title, dropped
    return joined


# --- plain rows and their layout --------------------------------------------------------------

def cell_text(cell):
    """(text, runs): the cell's paragraphs, one per line; wrapped lines are joined. `runs` keep the
    bold of a cell that mixes bold and plain paragraphs."""
    lines = cell['lines']
    if not lines:
        return '', None
    if any(line.vertical for line in lines):
        ordered = sorted(lines, key=lambda line: (line.box[0], -line.box[3]))
        return ' '.join(line.text for line in ordered), ([{'text': ' '.join(line.text for line in ordered), 'bold': True}]
                                                        if all(line.bold for line in lines) else None)
    ordered = sorted(lines, key=lambda line: (line.box[1] + line.box[3]) / 2)
    printed = []
    for line in ordered:   # pieces on one baseline are one line, left to right
        middle = (line.box[1] + line.box[3]) / 2
        if printed and abs(middle - printed[-1][0]) <= 3.5:
            printed[-1][1].append(line)
        else:
            printed.append([middle, [line]])
    paragraphs = []
    for _, parts in printed:
        parts.sort(key=lambda line: line.box[0])
        text = parts[0].text
        for before, part in zip(parts, parts[1:]):
            text += ('   ' if part.box[0] - before.box[2] > 10 and '☐' in part.text else ' ') + part.text
        if len(printed) == 1 and re.fullmatch(r'\d( \d){1,2}', text):
            text = text.replace(' ', '')   # a row number spread over its cell ("1   0")
        bold = all(part.bold for part in parts if part.text not in ('•', '☐'))
        left, right, top, bottom = parts[0].box[0], parts[-1].box[2], min(p.box[1] for p in parts), max(p.box[3] for p in parts)
        last = paragraphs[-1] if paragraphs else None
        room = cell['x1'] - (last['right'] if last else 0)
        first_word = len(text.split()[0]) * 5.5 if text.split() else 0
        if (last and not LIST_MARK.match(text) and bold == last['bold'] and top - last['bottom'] < (bottom - top) * 0.8
                and (room < first_word + 14 or re.match(r'[a-z(]', text))):
            last['text'] += ' ' + text   # the line was full, or the sentence runs on
            last['right'], last['bottom'] = right, bottom
        else:
            paragraphs.append({'text': text, 'bold': bold, 'left': left, 'right': right, 'bottom': bottom})
    text = '\n'.join(item['text'] for item in paragraphs)
    if not any(item['bold'] for item in paragraphs):
        return text, None
    runs = []
    for index, item in enumerate(paragraphs):
        piece = item['text'] + ('\n' if index < len(paragraphs) - 1 else '')
        if runs and bool(runs[-1].get('bold')) == item['bold']:
            runs[-1]['text'] += piece
        else:
            runs.append({'text': piece, **({'bold': True} if item['bold'] else {})})
    return text, runs


def _centred(cell):
    middle, width = (cell['x0'] + cell['x1']) / 2, cell['x1'] - cell['x0']
    return bool(cell['lines']) and all(
        abs((line.box[0] + line.box[2]) / 2 - middle) <= max(3.0, width * 0.04) and line.box[0] - cell['x0'] > 7
        for line in cell['lines'])


def _title_rows(rows, layout, is_header):
    """The shaded rows at the top that name the columns (their cells may be merged), else 0."""
    top = [(str(rows[0][c]).strip(), cell) for c, cell in enumerate(layout[0]) if cell is not None]
    if len(top) < 3 or not all(text and cell.get('fill') for text, cell in top) or not is_header(rows[0]):
        return 0
    count = 1
    while count < min(MAX_HEAD, len(rows)) and not any(str(value).strip() for value in rows[count]) \
            and all(cell is None or cell.get('fill') for cell in layout[count]):
        count += 1
    ends = max(r + (cell.get('down') or 1) for r in range(count) for cell in layout[r] if cell is not None)
    return count if ends == count < len(rows) else 0


def block(grid, is_header):
    """The table block of a grid: plain rows, column proportions, layout, bold runs, answer cells."""
    edges = sorted(set(_cluster([v for cell in grid.cells for v in (cell['x0'], cell['x1'])], 6.0).values()))
    if len(edges) < 2:
        return None

    def column(value):
        return min(range(len(edges)), key=lambda i: abs(edges[i] - value))

    count = len(edges) - 1
    rows = [[''] * count for _ in range(grid.rows)]
    layout = [[None] * count for _ in range(grid.rows)]
    runs, opened, reliable = {}, 0, grid.reliable
    for cell in sorted(grid.cells, key=lambda c: (c['r0'], c['x0'])):
        c0, c1 = column(cell['x0']), column(cell['x1'])
        if c1 <= c0 or layout[cell['r0']][c0] is not None:
            reliable = reliable and not cell['lines']
            continue
        text, formatted = cell_text(cell)
        entry = {}
        if c1 - c0 > 1:
            entry['span'] = c1 - c0
        if cell['r1'] - cell['r0'] > 1:
            entry['down'] = cell['r1'] - cell['r0']
        if _centred(cell):
            entry['align'] = 'center'
        if cell['fill']:
            entry['fill'] = ''.join(f'{round(value * 255):02X}' for value in cell['fill'])
            if _luminance(cell['fill']) < 0.55:
                entry['color'] = 'FFFFFF'
        if any(line.vertical for line in cell['lines']):
            entry['vertical'] = True
        rows[cell['r0']][c0], layout[cell['r0']][c0] = text, entry
        if formatted:
            runs[f"{cell['r0']}:{c0}"] = formatted
    from .table_layout import valid_layout

    keep = [i for i in range(grid.rows) if any(cell is not None for cell in layout[i])]
    if len(keep) != grid.rows:   # a row holding only the rest of merged cells above stays with them
        reliable = reliable and valid_layout(layout, rows)
    for r, entry in enumerate(layout):
        labelled = any(str(value).strip() for value in rows[r]) or sum(cell is not None for cell in entry) == 1
        # the columns a cell merged from above names count as the row's label
        labelled = labelled or any(cell is None for cell in entry)
        for c, cell in enumerate(entry):
            if cell is not None and not rows[r][c].strip() and labelled and not cell.get('fill') and not grid.title:
                cell['open'] = True
                opened += 1
    total = edges[-1] - edges[0]
    out = {'type': 'table', 'columns': [], 'rows': rows,
           'column_shares': [round(100 * (b - a) / total, 2) for a, b in zip(edges, edges[1:])], 'cell_layout': layout}
    if runs:
        out['cell_runs'] = runs
    if opened:
        out['open_cells'] = opened
    if grid.head and grid.head < grid.rows:
        out['repeat_rows'] = grid.head
    elif grid.rows > 1 and count > 1 and all(cell is not None and 'down' not in cell for cell in layout[0]) and is_header(rows[0]):
        out['repeat_rows'] = 1
    elif titles := _title_rows(rows, layout, is_header):
        out['repeat_rows'] = titles
    out['_reliable'] = reliable and valid_layout(layout, rows)
    if grid.dropped:
        out['_repeated'] = grid.dropped
    return out
