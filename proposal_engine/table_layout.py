"""One set of table rules for every printed table (the Word master and the submission layout).

Widths come from the content: no column is narrower than its longest word, a short index column
stays narrow, and the remaining width goes where it shortens the table most. A client form keeps the
client's own proportions unless a column would break its words. Merged cells are described by
`cell_layout`, stored beside the plain `rows` a reviewer edits:

    cell_layout[row][column] = None (covered by a merged cell) or
        {'span': columns, 'down': rows, 'align': 'center', 'fill': 'BFBFBF', 'color': 'FFFFFF',
         'vertical': True, 'open': True (an answer the bidder gives)}     (only the keys that apply)

Units are twips. Measured on the template's table text (Arial, 9-10 pt). No AI, no client rules.
"""
from __future__ import annotations

import re

TEXT_WIDTH = 9638          # the template's text width (portrait)
CHAR = 100                 # average character of running text
CELL_MARGINS, NARROW_MARGINS = 230, 60
LINE_HEIGHT = 235
MAX_WORD = 24 * 118        # a longer "word" (a path, a URL) may break
SHORT_LINE = 28            # characters: the lines of a list of labels stay on one line each
SHORT_ROW = 5200           # a row up to about a third of a page is kept whole; a taller one may continue
LAYOUT_KEYS = {'span', 'down', 'align', 'fill', 'color', 'vertical', 'open'}
FIELD = re.compile(r'\{\{field:[^}]*\}\}')


# Arial Bold character widths (thousandths of the letter size), by width.
_LETTERS = {278: " ,./Iijl", 333: "!()-:;ft[]", 238: "'’", 280: '|', 389: '*r', 556: '#$0123456789Jaceksvxy_', 500: 'z–“”',
            584: '+<=>', 611: '?FLTZbdghnopqu', 667: 'EPSVXY', 722: '&ABCDHKNRU', 778: 'GOQw', 833: 'M', 889: '%m', 944: 'W', 975: '@'}
CHAR_WIDTH = {char: width * 220 / 1000 for width, chars in _LETTERS.items() for char in chars}


def word_width(word):
    """Printed width of an unbroken text: bold Arial 11 pt, the widest the tables print."""
    return round(sum(CHAR_WIDTH.get(char, 135) for char in word))


def longest_word(text):
    """Width of the longest word of a text (a long path or address may break)."""
    return min(MAX_WORD, max((word_width(word) for word in re.split(r'[\s/–]+|(?<=-)', FIELD.sub('', str(text or '')))),
                             default=0))


def minimum_width(texts, margins=CELL_MARGINS):
    return max((longest_word(text) for text in texts), default=0) + margins


def _label_lines(text):
    """Width of the longest line of a list of short labels in one cell (their answers stand line by line
    in the cell beside it), else 0."""
    lines = [line for line in str(text or '').split('\n') if line.strip()]
    return max(map(word_width, lines)) if len(lines) > 1 and all(len(line) <= SHORT_LINE for line in lines) else 0


def cell_lines(text, width, margins=CELL_MARGINS):
    room = max(1, width - margins)
    return sum(max(1.0, len(line) * CHAR / room) for line in str(text or '').split('\n'))


def row_height(cells, widths):
    """Estimated printed height of a row of texts."""
    return max((cell_lines(text, width) for text, width in zip(cells, widths)), default=1) * LINE_HEIGHT


def _column(rows, index):
    return [str(row[index]) if index < len(row) and row[index] is not None else '' for row in rows]


def content_widths(columns, rows, total=TEXT_WIDTH, floor=0, least=None):
    """Column widths (sum = total) that keep words whole and the table as short as possible.
    `least`: the smallest widths, when they are already known."""
    grid = ([list(columns)] if columns else []) + [list(row) for row in rows]
    count = max((len(row) for row in grid), default=1) or 1
    texts = [_column(grid, index) for index in range(count)]
    least = least or [max(floor, minimum_width(column)) for column in texts]
    if sum(least) >= total:   # too many columns for the page: shared by need (a landscape page is the remedy)
        return _exact([value * total / sum(least) for value in least], total)
    one_line = [max(least[i], max((len(line) for text in texts[i] for line in text.split('\n')), default=0) * CHAR * 1.08
                    + CELL_MARGINS) for i in range(count)]
    if sum(one_line) <= total:   # every cell fits on one line: short columns stay short
        grow = [i for i in range(count) if one_line[i] > 1500] or list(range(count))
        spare, share = total - sum(one_line), sum(one_line[i] for i in grow)
        return _exact([value + (spare * value / share if i in grow else 0) for i, value in enumerate(one_line)], total)
    widths = [float(value) for value in least]
    sizes = [[_size(text) for text in column] for column in texts]
    step = max(40.0, (total - sum(widths)) / 90)
    while sum(widths) + 1 < total:
        add = min(step, total - sum(widths))
        heights = [[_lines(size, widths[i]) for size in sizes[i]] for i in range(count)]
        best, gain = None, 0.0
        for i in range(count):
            if widths[i] >= one_line[i]:
                continue
            saved = 0.0
            for row in range(len(grid)):
                others = max((heights[k][row] for k in range(count) if k != i), default=1.0)
                if heights[i][row] > others:
                    saved += heights[i][row] - max(others, _lines(sizes[i][row], widths[i] + add))
            if saved > gain:
                best, gain = i, saved
        if best is None:   # nothing is shortened: the column furthest from one line
            best = max(range(count), key=lambda i: one_line[i] - widths[i])
        widths[best] += add
    return _exact(widths, total)


def _size(text):
    return [len(line) * CHAR for line in str(text or '').split('\n')]


def _lines(size, width):
    room = max(1.0, width - CELL_MARGINS)
    return sum(max(1.0, value / room) for value in size)


def _exact(widths, total):
    out = [round(value) for value in widths]
    out[max(range(len(out)), key=lambda i: out[i])] += int(total) - sum(out)
    return out


def _single(rows, layout, index):
    """The horizontal texts that stand in this one column (not merged over several)."""
    out = []
    for number, row in enumerate(rows):
        cell = layout[number][index] if layout and number < len(layout) and index < len(layout[number]) else {}
        if cell is None or (cell.get('span') or 1) > 1 or cell.get('vertical'):
            continue
        out.append(str(row[index]) if index < len(row) else '')
    return out


def share_widths(shares, rows, total=TEXT_WIDTH, layout=None):
    """The client's column proportions, with a column too narrow for its longest word widened at
    the cost of the columns that have room. On a landscape page the client's proportions (made for
    smaller print) give way to the text; a column the bidder fills in keeps most of its width."""
    widths = [total * value / sum(shares) for value in shares]
    texts = [_single(rows, layout, i) for i in range(len(widths))]
    least = [minimum_width(column) for column in texts]
    if sum(least) > total or max(least) > total / 2:   # tight: the narrow cell margins make room for the words
        least = [min(minimum_width(column, NARROW_MARGINS), total) for column in texts]
    words = list(least)
    if layout:
        least = [max(value, min(total * 0.4, max(map(_label_lines, column), default=0) + CELL_MARGINS))
                 if any(map(_label_lines, column)) else value for value, column in zip(least, texts)]
    if layout and total > TEXT_WIDTH:
        single = [[str(row[i]) if (cell := layout[r][i]) is not None and (cell.get('span') or 1) == 1 and not cell.get('vertical') else ''
                   for i in range(len(widths))] for r, row in enumerate(rows)]
        answers = [sum(bool(entry[i] and entry[i].get('open')) for entry in layout) > len(rows) / 3 for i in range(len(widths))]
        floor = [max(value, min(widths[i] * 0.8, 2400)) if answers[i] else value for i, value in enumerate(words)]
        if sum(floor) < total:
            return content_widths([], single, total, least=floor)
    short = [i for i, value in enumerate(widths) if value < least[i]]
    if short:
        missing = sum(least[i] - widths[i] for i in short)
        room = {i: widths[i] - least[i] for i in range(len(widths)) if i not in short}
        spare = sum(room.values())
        if spare > 0:
            taken = min(1.0, missing / spare)
            for i in short:
                widths[i] += (least[i] - widths[i]) * min(1.0, spare / missing)
            for i, value in room.items():
                widths[i] -= value * taken
    return _exact(widths, total)


def too_wide(columns, rows, total=TEXT_WIDTH, layout=None):
    """True when the words of the table cannot stand whole in portrait columns."""
    grid = ([list(columns)] if columns else []) + [list(row) for row in rows]
    count = max((len(row) for row in grid), default=0)
    if count < 5:
        return False
    if layout:
        return sum(minimum_width(_single(rows, layout, i), NARROW_MARGINS) for i in range(count)) > total
    return sum(minimum_width(_column(grid, i)) for i in range(count)) > total


def valid_layout(layout, rows):
    """`cell_layout` that matches the rows it describes: one entry per cell, merges inside the table
    and every covered cell belonging to exactly one merged cell."""
    if not isinstance(layout, list) or not rows or len(layout) != len(rows):
        return False
    count = len(layout[0]) if isinstance(layout[0], list) else 0
    if not count or any(not isinstance(entry, list) or len(entry) != count for entry in layout) \
            or any(len(row) != count for row in rows):
        return False
    covered = [[0] * count for _ in layout]
    for r, entry in enumerate(layout):
        for c, cell in enumerate(entry):
            if cell is None:
                continue
            if not isinstance(cell, dict) or set(cell) - LAYOUT_KEYS:
                return False
            span, down = cell.get('span') or 1, cell.get('down') or 1
            if type(span) is not int or type(down) is not int or span < 1 or down < 1 \
                    or c + span > count or r + down > len(layout):
                return False
            if any(cell.get(key) and not re.fullmatch(r'[0-9A-F]{6}', str(cell[key])) for key in ('fill', 'color')):
                return False
            for y in range(r, r + down):
                for x in range(c, c + span):
                    covered[y][x] += 1
    return all(covered[r][c] == 1 and (layout[r][c] is not None or not str(rows[r][c]).strip())
               for r in range(len(layout)) for c in range(count))


def printed_cells(layout):
    """Per row: [(column, cell, state)]; state None | 'restart' | 'continue' (Word's vertical merge)."""
    out = []
    below = {}   # column → (rows left, cell)
    for entry in layout:
        line = []
        for column, cell in enumerate(entry):
            if cell is not None:
                line.append((column, cell, 'restart' if (cell.get('down') or 1) > 1 else None))
                if (cell.get('down') or 1) > 1:
                    below[column] = [(cell['down'] - 1), cell]
            elif column in below:
                left, owner = below[column]
                line.append((column, owner, 'continue'))
                if left <= 1:
                    del below[column]
                else:
                    below[column][0] = left - 1
        out.append(line)
    return out
