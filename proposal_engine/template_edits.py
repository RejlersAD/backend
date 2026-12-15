"""Reviewer edits written into a template page (covering letter, cover) in place.

The page is first rendered from its Word template exactly as when unedited. The reviewer's blocks
are then compared with the template's own blocks and only the differences are written into the
template's paragraphs and table cells, so fonts, column widths, merged cells, borders, spacing,
text boxes, images and the signature block stay as designed. Added paragraphs and table rows copy
the formatting of their neighbours; removed ones are taken out.

Text is compared with its line breaks ("\n": a w:br, or the next paragraph of a table cell). Blocks
saved before line breaks were shown in the editor carry spaces where the template has breaks: when
the edited text has no "\n" at all, a space matches a break and the template's breaks are kept.
Paragraph alignment, indent and spacing the reviewer set are applied; character formatting is the
template's own.
"""
from __future__ import annotations

import re
from copy import deepcopy
from difflib import SequenceMatcher

from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from docx.table import Table
from docx.text.paragraph import Paragraph
from docx.text.run import Run

PARAGRAPH_CHARS, CELL_CHARS, MAX_COLUMNS, MAX_BLOCKS = 4000, 600, 8, 400
_PLACEHOLDER = re.compile(r'\[[^\[\]]+\]')
_FIXED = {qn('w:tab'): '\t', qn('w:br'): '\n', qn('w:cr'): '\n'}
_KEEP = (qn('w:drawing'), qn('w:pict'), qn('w:object'))
_ALIGN = {'left': WD_ALIGN_PARAGRAPH.LEFT, 'center': WD_ALIGN_PARAGRAPH.CENTER,
          'right': WD_ALIGN_PARAGRAPH.RIGHT, 'justify': WD_ALIGN_PARAGRAPH.JUSTIFY}
_FORMAT_KEYS = ('align', 'indent', 'space_before', 'space_after', 'line_spacing')


def _norm(text):
    """All whitespace as single spaces: the words only."""
    return ' '.join(str(text or '').split())


def _tidy(text):
    """Line breaks kept, other whitespace as single spaces, none around a break or at the ends."""
    lines = [' '.join(line.split()) for line in str(text or '').replace('\r', '\n').split('\n')]
    return '\n'.join(lines).strip()


def _owner(node, tag='w:p'):
    return next(node.iterancestors(qn(tag)), None)


def _key(block):
    if block['type'] == 'table':
        return 'table', tuple(_row_key(row) for row in block.get('rows') or [])
    return 'paragraph', _tidy(block.get('text'))


def _row_key(row):
    cells = [_tidy(cell) for cell in row]
    while cells and not cells[-1]:
        cells.pop()
    return tuple(cells)


# --- the page's own blocks ----------------------------------------------------------------------

def letter_slots(document):
    """[(block, handle)] for the body in document order: the blocks the editor shows, each with the
    paragraph or table (rows and cells) it came from."""
    slots = []
    for child in document.element.body.iterchildren():
        if child.tag == qn('w:p'):
            paragraph = Paragraph(child, document)
            text = _tidy(paragraph.text)[:PARAGRAPH_CHARS]
            if not text:
                continue
            block = {'type': 'paragraph', 'text': text}
            runs = [run for run in paragraph.runs if run.text.strip()]
            if runs and all(run.bold for run in runs):
                block['runs'] = [{'text': text, 'bold': True}]
            slots.append((block, ('p', child)))
        elif child.tag == qn('w:tbl'):
            rows, handles = [], []
            for row in Table(child, document).rows:
                cells, tcs, seen = [], [], set()
                for cell in row.cells:
                    if id(cell._tc) in seen:   # merged cells repeat
                        continue
                    seen.add(id(cell._tc))
                    cells.append(_tidy(cell.text)[:CELL_CHARS])
                    tcs.append(cell._tc)
                if any(cells):
                    rows.append(cells[:MAX_COLUMNS])
                    handles.append((row._tr, tcs[:MAX_COLUMNS]))
            if rows:
                width = max(len(row) for row in rows)
                rows = [row + [''] * (width - len(row)) for row in rows]
                slots.append(({'type': 'table', 'text': '', 'header': False, 'columns': [''] * width, 'rows': rows},
                              ('t', child, handles)))
    return slots[:MAX_BLOCKS]


def textbox_slots(document, baseline):
    """[(block, handle)] lists, one per text box holding exactly the baseline lines in order (a
    text box is stored twice, as DrawingML and as its VML fallback)."""
    wanted = [_norm(block.get('text')) for block in baseline]
    groups = []
    for box in document.element.body.iter(qn('w:txbxContent')):
        lines = []
        for paragraph in box.iter(qn('w:p')):
            if _owner(paragraph, 'w:txbxContent') is not box:
                continue
            text = _norm(''.join(node.text or '' for node in paragraph.iter(qn('w:t')) if _owner(node) is paragraph))
            if text:
                lines.append(paragraph)
        if wanted and len(lines) == len(wanted) and _norm(_paragraph_text(lines[0])) == wanted[0]:
            groups.append([(block, ('p', paragraph)) for block, paragraph in zip(baseline, lines)])
    return groups


def _paragraph_text(paragraph):
    return ''.join(node.text or '' for node in paragraph.iter(qn('w:t')) if _owner(node) is paragraph)


# --- text written into existing runs ----------------------------------------------------------------

def _segments(paragraphs):
    """[kind, node, text, paragraph] in reading order; kind is t (editable text), fixed (tab/break)
    or sep (between paragraphs)."""
    segments = []
    for index, paragraph in enumerate(paragraphs):
        if index:
            segments.append(['sep', None, '\n', paragraph])
        for node in paragraph.iter(qn('w:t'), *_FIXED):
            if _owner(node) is not paragraph:
                continue   # a text box or nested paragraph has its own text
            if node.tag == qn('w:t'):
                segments.append(['t', node, node.text or '', paragraph])
            else:
                segments.append(['fixed', node, _FIXED[node.tag], paragraph])
    return segments


def _normalized(raw, breaks=False):
    """The text as `_norm` (or, with `breaks`, `_tidy`) gives it and, per character, its position
    in `raw`."""
    out, index, gap = [], [], []
    for position, char in enumerate(raw):
        if char.isspace():
            if out:
                gap.append(position)
            continue
        if gap:
            newlines = [at for at in gap if raw[at] == '\n'] if breaks else []
            out.extend('\n' * len(newlines) or ' ')
            index.extend(newlines or gap[:1])
            gap = []
        out.append(char)
        index.append(position)
    return ''.join(out), index


def _insert(node, offset, text):
    """Insert text into a w:t; each "\n" becomes a w:br in the same run."""
    current = node.text or ''
    pieces = text.split('\n')
    if len(pieces) == 1:
        _set_text(node, current[:offset] + text + current[offset:])
        return
    tail = current[offset:]
    _set_text(node, current[:offset] + pieces[0])
    anchor = node
    for piece in pieces[1:]:
        brk, following = OxmlElement('w:br'), OxmlElement('w:t')
        anchor.addnext(brk)
        brk.addnext(following)
        _set_text(following, piece)
        anchor = following
    _set_text(anchor, (anchor.text or '') + tail)


def _text_rpr(elements):
    for element in elements:
        for node in element.iter(qn('w:t')):
            if (node.text or '').strip():
                rpr = node.getparent().find(qn('w:rPr'))
                return deepcopy(rpr) if rpr is not None else None
    return None


def _uncolour(run):
    """A reviewer's text replacing a "[placeholder]" loses the placeholder's highlight colour."""
    rpr = run.find(qn('w:rPr'))
    for tag in ('w:color', 'w:highlight', 'w:shd'):
        node = rpr.find(qn(tag)) if rpr is not None else None
        if node is not None:
            rpr.remove(node)


def _append_run(paragraph, text, rpr, formatting=None):
    run = paragraph.add_r()
    if rpr is not None:
        run.insert(0, deepcopy(rpr))
    wrapper = Run(run, None)
    wrapper.text = text
    formatting = formatting or {}
    for name in ('bold', 'italic', 'underline'):
        if name in formatting:
            setattr(wrapper, name, bool(formatting[name]))
    if 'strike' in formatting:
        wrapper.font.strike = bool(formatting['strike'])
    if isinstance(formatting.get('size'), (int, float)):
        wrapper.font.size = Pt(formatting['size'])
    if formatting.get('font'):
        wrapper.font.name = str(formatting['font'])
    colour = str(formatting.get('color') or '').lstrip('#')
    if re.fullmatch(r'[0-9A-Fa-f]{6}', colour):
        wrapper.font.color.rgb = RGBColor.from_string(colour.upper())
    return run


def _set_text(node, text):
    node.text = text
    node.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')


def write_text(paragraphs, new_text, shown=None, limit=None, rpr=None):
    """Make the paragraphs read `new_text`, changing only the characters that differ so the
    surrounding runs keep their formatting. A "\n" is a line break; text without any compares
    whitespace-insensitively, so the template's own breaks stay. `shown` is the text the editor
    showed, which may have been cut at `limit` characters."""
    if not paragraphs:
        return
    segments = _segments(paragraphs)
    raw = ''.join(segment[2] for segment in segments)
    breaks = '\n' in str(new_text or '').strip()
    clean = _tidy if breaks else _norm
    old, index = _normalized(raw, breaks)
    new = clean(new_text)
    seen = clean(shown) if shown is not None else ''
    if limit and seen and len(old) > limit and old.startswith(seen):
        new = clean(new + old[len(seen):])   # the part the editor did not show stays
    if new == old:
        return
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(old), len(new)) - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    after_last = index[-1] + 1 if index else 0
    start = index[prefix] if prefix < len(old) else after_last
    end = index[len(old) - suffix] if suffix else after_last
    middle = new[prefix:len(new) - suffix]

    bounds, position = [], 0
    for segment in segments:
        bounds.append((position, position + len(segment[2])))
        position += len(segment[2])
    if start == end and middle.endswith(' ') and any(
            segment[0] == 'sep' and hi == start for segment, (_, hi) in zip(segments, bounds)):
        # Text added at the start of a line belongs to the end of the line before ("Suominen Jr.").
        start = end = next(lo for segment, (lo, hi) in zip(segments, bounds) if segment[0] == 'sep' and hi == start)
        middle = ' ' + middle[:-1]
    if any(segment[0] == 'sep' and start <= lo < end for segment, (lo, _) in zip(segments, bounds)):
        _rewrite_whole(paragraphs, segments, new, rpr)
        return

    placeholder = bool(_PLACEHOLDER.search(raw[start:end]))
    target = None
    texts = [segment for segment in zip(segments, bounds) if segment[0][0] == 't']
    for segment, (lo, hi) in texts:
        if lo <= start < hi or (target is None and hi == start and lo < hi):
            target = (segment, lo, hi)
            if lo <= start < hi:
                break
    if target is None:
        target = next(((segment, lo, hi) for segment, (lo, hi) in texts if lo >= start), None)
    for segment, (lo, hi) in zip(segments, bounds):
        if hi <= start or lo >= end or segment[0] == 'sep':
            continue
        if segment[0] == 'fixed':
            segment[1].getparent().remove(segment[1])
        else:
            text = segment[2]
            _set_text(segment[1], text[:max(0, start - lo)] + text[max(0, end - lo):])
    if not middle:
        return
    if target is None:
        holder = next((segment[3] for segment, (lo, _) in zip(segments, bounds) if lo >= start), paragraphs[-1])
        _append_run(holder, middle, rpr if rpr is not None else _text_rpr(paragraphs))
        return
    (kind, node, original, _), lo, hi = target
    _insert(node, max(0, start - lo), middle)
    if placeholder and lo >= start and hi <= end:
        _uncolour(node.getparent())


def _rewrite_whole(paragraphs, segments, new, rpr):
    """A change across paragraphs: the text goes into the first paragraph that had text."""
    first = next((segment for segment in segments if segment[0] == 't' and segment[2].strip()), None)
    model = first[1].getparent().find(qn('w:rPr')) if first else None
    placeholder = bool(first and _PLACEHOLDER.search(first[2]))
    holder = first[3] if first else paragraphs[0]
    for segment in segments:
        if segment[0] == 'fixed':
            segment[1].getparent().remove(segment[1])
        elif segment[0] == 't':
            _set_text(segment[1], '')
    if new:
        run = _append_run(holder, new, model if model is not None else rpr)
        if placeholder:
            _uncolour(run)
    for paragraph in paragraphs:
        if paragraph is not holder and not _paragraph_text(paragraph).strip() and not _keeps(paragraph):
            paragraph.getparent().remove(paragraph)


def _keeps(paragraph):
    """A paragraph that carries an image, an object or the section settings is cleared, never removed."""
    ppr = paragraph.find(qn('w:pPr'))
    return any(paragraph.iter(*_KEEP)) or (ppr is not None and ppr.find(qn('w:sectPr')) is not None)


# --- added and removed blocks -------------------------------------------------------------------------

def _remove(handle):
    element = handle[1]
    if handle[0] == 'p' and _keeps(element):
        write_text([element], '')
    else:
        element.getparent().remove(element)


def _new_paragraph(model, block):
    paragraph = deepcopy(model)
    ppr = paragraph.find(qn('w:pPr'))
    for child in list(paragraph):
        if child is not ppr:
            paragraph.remove(child)
    if ppr is not None:
        for tag in ('w:numPr', 'w:sectPr', 'w:pageBreakBefore'):
            for node in ppr.findall(qn(tag)):
                ppr.remove(node)
    rpr = _text_rpr([model])
    for run in block.get('runs') or [{'text': block.get('text') or ''}]:
        _append_run(paragraph, str(run.get('text') or ''), rpr, run)
    _apply_format(paragraph, block)
    return paragraph


def _apply_format(element, block):
    """Paragraph alignment, indent and spacing the reviewer set (points; line spacing a multiple)."""
    if not any(key in block for key in _FORMAT_KEYS):
        return
    layout = Paragraph(element, None).paragraph_format
    if block.get('align') in _ALIGN:
        layout.alignment = _ALIGN[block['align']]
    indent = block.get('indent') or {}
    if indent:
        layout.left_indent = Pt(indent.get('left') or 0)
        layout.first_line_indent = Pt(indent.get('first') or 0)
    for key in ('space_before', 'space_after'):
        if isinstance(block.get(key), (int, float)):
            setattr(layout, key, Pt(block[key]))
    if isinstance(block.get('line_spacing'), (int, float)):
        layout.line_spacing = float(block['line_spacing'])


def _cells(tr):
    return [tc for tc in tr.iter(qn('w:tc')) if _owner(tc, 'w:tr') is tr]


def _blank_row(model):
    """A copy of a template row with its text removed, and each cell's text formatting."""
    row = deepcopy(model)
    formats = []
    for tc in _cells(row):
        formats.append(_text_rpr([tc]))
        props = tc.find(qn('w:tcPr'))
        merge = props.find(qn('w:vMerge')) if props is not None else None
        if merge is not None:
            props.remove(merge)
        paragraphs = tc.findall(qn('w:p'))
        for paragraph in paragraphs[1:]:
            tc.remove(paragraph)
        for child in list(paragraphs[0]) if paragraphs else []:
            if child.tag != qn('w:pPr'):
                paragraphs[0].remove(child)
    return row, formats


def _fill_row(row, formats, values, rpr):
    cells = _cells(row)
    values = [_tidy(value) for value in values]
    if len(values) > len(cells):   # more cells than the template row has: the rest share the last
        values = values[:len(cells) - 1] + [' '.join(value for value in values[len(cells) - 1:] if value)]
    for tc, own, value in zip(cells, formats, values):
        if value:
            write_text(tc.findall(qn('w:p')), value, rpr=own if own is not None else rpr)


def _add_row(model, anchor, values, rpr, before=None):
    row, formats = _blank_row(model)
    if anchor is not None:
        anchor.addnext(row)
    else:
        before.addprevious(row)
    _fill_row(row, formats, values, rpr)
    return row


def _update_table(handle, old_rows, new_rows):
    rows = handle[2]
    rpr = _text_rpr([tc for _, tcs in rows for tc in tcs])
    matcher = SequenceMatcher(None, [_row_key(row) for row in old_rows], [_row_key(row) for row in new_rows],
                              autojunk=False)
    removed = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == 'equal':
            continue
        anchor = rows[i1 - 1][0] if i1 else None
        for k in range(max(i2 - i1, j2 - j1)):
            if k < i2 - i1 and k < j2 - j1:
                _update_row(rows[i1 + k][1], old_rows[i1 + k], new_rows[j1 + k], rpr)
                anchor = rows[i1 + k][0]
            elif k < i2 - i1:
                removed.append(rows[i1 + k][0])
                anchor = rows[i1 + k][0]
            else:
                anchor = _add_row(anchor if anchor is not None else rows[0][0], anchor, new_rows[j1 + k], rpr,
                                  before=rows[0][0])
    for tr in removed:
        tr.getparent().remove(tr)


def _update_row(tcs, old, new, rpr):
    for column in range(max(len(old), len(new))):
        before = old[column] if column < len(old) else ''
        after = new[column] if column < len(new) else ''
        if _tidy(before) == _tidy(after):
            continue
        if column < len(tcs):
            write_text(tcs[column].findall(qn('w:p')), after, shown=before, limit=CELL_CHARS, rpr=rpr)
        elif after.strip() and tcs:   # a column the template row does not have: added to the last cell
            paragraphs = tcs[-1].findall(qn('w:p'))
            write_text(paragraphs, ' '.join(_paragraph_text(p) for p in paragraphs) + ' ' + after, rpr=rpr)


def _new_table(model_handle, block):
    _, element, rows = model_handle
    table = deepcopy(element)
    model = deepcopy(rows[0][0])
    for tr in [tr for tr in table.iter(qn('w:tr')) if _owner(tr, 'w:tbl') is table]:
        table.remove(tr)
    rpr = _text_rpr([element])
    anchor = None
    for values in block.get('rows') or []:
        row, formats = _blank_row(model)
        if anchor is not None:
            anchor.addnext(row)
        else:
            table.append(row)
        _fill_row(row, formats, values, rpr)
        anchor = row
    return table


def _flatten(blocks):
    """Edited blocks as the paragraphs and tables a template page holds."""
    flat = []
    for block in blocks or []:
        kind = block.get('type')
        if kind == 'table' and block.get('rows'):
            flat.append(block)
        elif kind == 'bullets':
            if _norm(block.get('text')):
                flat.append({'type': 'paragraph', 'text': block['text'], 'runs': block.get('runs')})
            flat += [{'type': 'paragraph', 'text': f'• {item}'} for item in block.get('items') or []]
        elif kind in ('paragraph', 'heading'):
            # An empty paragraph is a blank line the reviewer added.
            runs = block.get('runs') or ([{'text': block['text'], 'bold': True}] if kind == 'heading' else None)
            if kind == 'paragraph' or _norm(block.get('text')):
                flat.append({'type': 'paragraph', 'text': str(block.get('text') or ''), **({'runs': runs} if runs else {}),
                             **{key: block[key] for key in _FORMAT_KEYS if key in block}})
    return flat


_UNFILLED = re.compile(r'\[[A-Za-z][^\[\]]{2,}\]')   # "[Insert addressee …]", "[New Contact Person]"; not "[1]"


_GENERIC_GREETING = re.compile(r'dear\s+(?:sir|madam|sir\s*(?:/|or)\s*madam)\s*[,.:;]?', re.I)
_REVISION = re.compile(r'\b(rev(?:ision)?\.?\s*)\d+\b', re.I)
_ISSUE_DATE = re.compile(r'\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s+\d{4}\b', re.I)


def _system_masked(text):
    return _ISSUE_DATE.sub('#date', _REVISION.sub(r'\1#', _tidy(text)))


def _fills(edited, own):
    """The page's own text replaces the edited text when the edited text is a value the system owns
    that has since changed: a "[placeholder]" the source now fills, the generic greeting where the
    addressee is now known, or the same revision reference with an older revision number or issue
    date. A reviewer's own wording is never replaced."""
    edited, own = str(edited or ''), str(own or '')
    if not _tidy(own) or _tidy(edited) == _tidy(own) or _UNFILLED.search(own):
        return False
    if _UNFILLED.search(edited):
        return True
    if _GENERIC_GREETING.fullmatch(_tidy(edited)):
        return bool(re.match(r'dear\s', _tidy(own), re.I)) and not _GENERIC_GREETING.fullmatch(_tidy(own))
    # A date counts only inside a revision reference ("REV. 1, 14th DECEMBER 2026"): a date the
    # reviewer corrected elsewhere (e.g. the scheduled submission) is their own wording.
    return bool(_REVISION.search(own)) and _system_masked(edited) == _system_masked(own)


def _pairs(old_keys, new_keys):
    """(old index, new index) of the blocks or rows that correspond, in order."""
    matcher = SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op in ('equal', 'replace'):
            yield from zip(range(i1, i2), range(j1, j2))


def fill_placeholders(edited, own):
    """(blocks, count): a reviewer's edited page with every paragraph or table cell that still
    holds a system value from an earlier build (a "[placeholder]", the generic greeting, an older
    revision number or issue date) taken from the page's own generated text (e.g. the addressee
    detected in the correspondence, the current revision). Everything else stays as the reviewer
    wrote it."""
    blocks = [dict(block) for block in edited or []]
    count = 0
    keyed = lambda items: [_key(b) if b.get('type') in ('paragraph', 'table') else (b.get('type'), id(b)) for b in items]  # noqa: E731
    for i, j in _pairs(keyed(own), keyed(blocks)):
        mine, block = own[i], blocks[j]
        if block.get('type') != mine.get('type'):
            continue
        if block['type'] == 'paragraph' and _fills(block.get('text'), mine.get('text')):
            block['text'] = mine['text']
            block.pop('runs', None)
            count += 1
        elif block['type'] == 'table':
            rows = [list(row) for row in block.get('rows') or []]
            runs = dict(block.get('cell_runs') or {})
            own_rows = mine.get('rows') or []
            for r, s in _pairs([_row_key(row) for row in own_rows], [_row_key(row) for row in rows]):
                for c, value in enumerate(rows[s]):
                    if c < len(own_rows[r]) and _fills(value, own_rows[r][c]):
                        rows[s][c] = own_rows[r][c]
                        runs.pop(f'{s}:{c}', None)
                        count += 1
            block['rows'] = rows
            block.pop('cell_runs', None)
            if runs:
                block['cell_runs'] = runs
    return blocks, count


def _reformat(element, old, new):
    """Paragraph formatting the reviewer changed from the page's own block."""
    if any(old.get(key) != new.get(key) for key in _FORMAT_KEYS):
        _apply_format(element, {key: new[key] for key in _FORMAT_KEYS if key in new})


def apply_edits(slots, edited):
    """Write the edited blocks into the page whose own blocks and elements are `slots`."""
    if not slots:
        return False
    baseline = [block for block, _ in slots]
    handles = [handle for _, handle in slots]
    edited = _flatten(edited)
    tail = [handles[-1][1]]

    def place(element, position):
        if position < len(handles):
            handles[position][1].addprevious(element)
        else:
            tail[0].addnext(element)
            tail[0] = element

    def create(block, position):
        if block['type'] == 'table':
            model = next((handles[i] for i in [*range(position - 1, -1, -1), *range(position, len(handles))]
                          if handles[i][0] == 't'), None)
            if model is not None:
                place(_new_table(model, block), position)
                return
            block = {'type': 'paragraph', 'text': ' | '.join(' '.join(_norm(c) for c in row if _norm(c))
                                                            for row in block['rows'])}
        model = next((handles[i][1] for i in [*range(position - 1, -1, -1), *range(position, len(handles))]
                      if handles[i][0] == 'p'), None)
        if model is not None:
            place(_new_paragraph(model, block), position)

    matcher = SequenceMatcher(None, [_key(block) for block in baseline], [_key(block) for block in edited],
                              autojunk=False)
    removed = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == 'equal':
            for k in range(i2 - i1):
                if handles[i1 + k][0] == 'p':
                    _reformat(handles[i1 + k][1], baseline[i1 + k], edited[j1 + k])
            continue
        for k in range(max(i2 - i1, j2 - j1)):
            if k < i2 - i1 and k < j2 - j1:
                old, new, handle = baseline[i1 + k], edited[j1 + k], handles[i1 + k]
                if old['type'] == new['type'] == 'table':
                    _update_table(handle, old['rows'], new['rows'])
                elif old['type'] == new['type']:
                    write_text([handle[1]], new['text'], shown=old['text'], limit=PARAGRAPH_CHARS)
                    _reformat(handle[1], old, new)
                else:
                    create(new, i1 + k)
                    removed.append(handle)
            elif k < i2 - i1:
                removed.append(handles[i1 + k])
            else:
                create(edited[j1 + k], i2)
    for handle in removed:
        _remove(handle)
    return True
