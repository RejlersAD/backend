"""Client forms rebuilt from the tender as text and tables (DEC-TP-004).

A form the tender asks the bidder to complete (form of acknowledgement, secrecy declaration, data
processing appendix, questionnaire …) is found in the tender PDF by its title, read page by page
(text blocks and ruled tables, in reading order, without the running page heads) and returned as
blocks. Every blank (underscores, dotted lines, "[……]") becomes a field marker `{{field:<label>}}`
named after the words in front of it; the build fills the markers it can verify (company, tender,
authorised signatory) and leaves the others as "[Insert …]" fields. The client's lines (signature
blocks for the client) stay blank. No AI; nothing of the form is reworded.
"""
from __future__ import annotations

import re

from .form_tables import (block as table_block, continues, join, page_fills, page_lines, read_grid)

BLANK = re.compile(r'[._…]*(?:_{3,}|\.{5,}|…{2,}|\.{2,}…|…\.{2,})[._…]*|\[\s*[…\.]{2,}\s*\]|\(\s*[…\.]{3,}\s*\)')
RUNNING_HEAD = re.compile(r'page\s+\d+\s+(?:of|/)\s+\d+|^(?:[A-Za-z&]+\s+){0,2}classification\s*:|^rfq\s*[:#]|^tender\s+no\.?\s*[:#]?\s*\S+$|^\d{1,3}$|^`$',
                          re.I)
PAGE_OF = re.compile(r'page\s+(\d+)\s+of\s+(\d+)', re.I)
STOP = {'signed', 'copy', 'of', 'the', 'and', 'a', 'an', 'to', 'for', 'with', 'by', 'valid', 'completed', 'duly',
        'submit', 'submission', 'provide', 'bidder', 'tenderer', 'contractor', 'attached', 'fill', 'is', 'required',
        'in', 'on', 'all', 'as', 'per', 'our', 'your', 'be'}
MAX_INFERRED_PAGES = 16
HEAD_CHARS = 400


def _words(text):
    return {word for word in re.findall(r'[a-z]{3,}', str(text).casefold()) if word not in STOP}


def _variants(title):
    """A title naming two forms ("Secrecy Declaration and Form of Acknowledgment") is two requests."""
    title = re.sub(r'\([^)]*\)', '', title)
    parts = [part for part in re.split(r'\s+and\s+(?=form\b)|\s*/\s*|\s+&\s+', title, flags=re.I) if _words(part)]
    return parts or [title]


def _head(page):
    return ' '.join(page.get_text().split())[:HEAD_CHARS]


def _stem(word):
    return re.sub(r'(?:ements?|ments?|ings?|ions?|es|s|e)$', '', word)


# A line that is only a signing-block label ("Signature", "Name:", "On behalf of (Company)") is a field.
LABEL_ONLY = re.compile(r'^(signature|signed(?:\s+by)?|name|date|designation|position|title|company(?:\s+name)?'
                        r'|on\s+behalf\s+of(?:\s*\(?company\)?)?|address|telephone|tel\.?|fax(?:\s+number)?|e-?mail'
                        r'|company\s+(?:stamp|seal)|stamp|seal|witness)\s*:?\s*$', re.I)
SIGNING = re.compile(r'^(signature|signed|name)', re.I)


def _same(a, b):
    a, b = _stem(a), _stem(b)
    return a == b or (min(len(a), len(b)) >= 7 and a[:7] == b[:7])   # "Questionaire" (sic) = "Questionnaire"


def _score(words, head):
    have = _words(head)
    found = sum(1 for word in words if any(_same(word, other) for other in have))
    return found / len(words) if words else 0


def _title_line(words, lines):
    """True when a short line near the top (a title, in any case) carries the words."""
    return any(len(line) <= 90 and _score(words, line) >= 0.75 for line in lines)


def page_heads(pdf):
    out = []
    for page in pdf:
        text = page.get_text()
        lines = [' '.join(line.split()) for line in text.splitlines() if line.strip()][:45]
        out.append((' '.join(text.split())[:HEAD_CHARS], len(text.strip()), lines))
    return out


def locate(pdf, title, heads=None):
    """[(first page, last page)] (1-based) of the form(s) the title names, or []."""
    heads = heads or page_heads(pdf)
    out = []
    for variant in _variants(title):
        words = _words(variant)
        if not words:
            continue
        best = None
        for index, (head, size, lines) in enumerate(heads):
            score = _score(words, head)
            # The form's own heading (in capitals, or a short title line) must carry the words, not a
            # list or a sentence that names it.
            caps = ' '.join(re.findall(r'\b[A-Z][A-Z\-]{2,}\b', head))
            in_caps = _score(words, caps) >= 0.6
            if score >= 0.75 and (in_caps or _title_line(words, lines)) and size > 200:
                shortest = min([len(line) for line in lines if _score(words, line) >= 0.75] or [999])
                rank = (score, in_caps, -shortest)
                if best is None or rank > best[0]:
                    best = (rank, index)
        if best is None:
            continue
        start = best[1]
        # Controlled checklists sometimes repeat a document code instead of "page x of y".
        code = re.match(r'([\w]+(?:-[\w]+){2,}\s+Rev\.?\s*\d+)\b', heads[start][0], re.I)
        if code and 'checklist' in words:
            def same_header(index):
                text = heads[index][0]
                return text.startswith(code[1]) and _score(words, text) >= 0.75

            while start and same_header(start - 1):
                start -= 1
            end = start
            while end + 1 < len(heads) and same_header(end + 1):
                end += 1
            out.append((start + 1, end + 1))
            continue
        out.append((start + 1, _end(pdf, start) + 1))
    return list(dict.fromkeys(out))


def _end(pdf, start):
    head = _head(pdf[start])
    pages = PAGE_OF.search(head)
    if pages and pages[1] == '1':
        return min(start + int(pages[2]) - 1, len(pdf) - 1)
    end = start
    number = re.match(r'\s*(\d{1,3})\s', head)
    while end + 1 < len(pdf) and end - start < MAX_INFERRED_PAGES - 1:
        following = _head(pdf[end + 1])
        if PAGE_OF.search(following) and PAGE_OF.search(following)[1] == '1':
            break
        expected = (int(number[1]) + end + 1 - start) if number else None
        if expected and re.match(rf'\s*{expected}\s', following):
            end += 1
            continue
        if PAGE_OF.search(following) and pages and int(PAGE_OF.search(following)[1]) == int(pages[1]) + end + 1 - start:
            end += 1
            continue
        # A numbered table running on: the next page starts with the row after the last one here.
        rows = [int(value) for value in re.findall(r'(?m)^\s*(\d{1,3})\s*$', pdf[end].get_text())]
        if rows and re.match(rf'\s*{max(rows) + 1}\b', following):
            end += 1
            continue
        break
    return end


LABEL_TRAIL = {'the', 'of', 'and', 'or', 'a', 'an', 'to', 'by', 'for', 'in', 'on', 'at', 'as', 'with', 'from'}
# A blank for the date the document takes effect or is signed ("takes effect from ___", "effective
# as of ___", "Date: ___"). "No. ___ dated ___" names another document's date and is not one.
DATE_BLANK = re.compile(r'(?:\btakes?\s+effect\s+(?:from|on|as\s+of)|\beffective\s+(?:as\s+of|from|on)'
                        r'|\bcommenc\w*\s+(?:on|from)|\bdate\s*:?)\s*$', re.I)


def _label(before):
    """The field's name from the words before the blank: no initials ("Q.P.J.S.C."), no trailing
    "of the"/"and"; "date" for an effective or signing date; "details" when nothing meaningful
    precedes the blank."""
    if match := DATE_BLANK.search(before):
        return 'date' if match[0].lower().startswith('date') else 'effective date'
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z/\-']*", before) if len(w) > 1][-4:]
    while words and words[-1].casefold() in LABEL_TRAIL:
        words.pop()
    if words and not any(len(w) >= 3 and w.casefold() not in LABEL_TRAIL for w in words):
        words = []
    return ' '.join(words).strip() or ('details' if before.strip() else '')


# "and ______ will be referred to as "Processor"": the bidder's own name.
BIDDER_NAMED = re.compile(r'\s*(?:will|shall)\s+be\s+(?:referred\s+to|called|known)\s+as\s+["“”]?(?:the\s+)?'
                          r'(?:processor|contractor|supplier|consultant|vendor|bidder|tenderer|service\s+provider)\b', re.I)
DEFINED_TERM = re.compile(r'\(\s*["“”]([A-Za-z][A-Za-z ]{2,40})["“”]\s*\)')


def _document_label(before, after):
    """A blank naming another document ("the ____ No. ____ dated ____ ("Main Agreement")"): its name,
    number or date, called by the defined term the form gives it."""
    term = DEFINED_TERM.search(after[:160])
    if not term:
        return ''
    if re.search(r'\bNo\.?\s*$', before):
        return f'{term[1]} number'
    if re.search(r'\bdated\s*$', before):
        return f'{term[1]} date'
    if re.match(r'\s*No\.?\s', after):
        return f'{term[1]} name'
    return ''


FIELD_COLON = re.compile(r'[A-Za-z)]\s*:\s*$')   # a second label on the line ("… ____ Month: ____") names its own blank


def mark_fields(text):
    """Blanks become `{{field:<label>}}`, the label being the words just before the blank."""
    out, last = [], 0
    for match in BLANK.finditer(text):
        before = text[last:match.start()]
        after = text[match.end():]
        line_start = text.rfind('\n', 0, match.start()) + 1
        label = ('company name' if BIDDER_NAMED.match(after) else _document_label(before, after)
                 or (_label(before) if out and FIELD_COLON.search(before) and last > line_start else '')
                 or _label(text[line_start:match.start()]) or _label(before))
        out.append(re.sub(r'[ \t]{2,}$', ' ', before) + '{{field:' + label + '}}')
        last = match.end()
    out.append(text[last:])
    # A line of dots only continues the answer above it: no field of its own.
    return re.sub(r'\n[ \t]*\{\{field:\}\}[ \t]*(?=\n|$)', '', ''.join(out))


def _inside(box, areas):
    x0, y0, x1, y1 = box
    return any(x0 >= a[0] - 2 and y0 >= a[1] - 2 and x1 <= a[2] + 2 and y1 <= a[3] + 2 for a in areas)


def _clean(text):
    return re.sub(r'[ \t]+', ' ', text).strip()


# Symbol-font glyphs (private use area) that draw a tick box; any other symbol (✍, ➢, ✓ …) is a bullet.
BOX_GLYPHS = frozenset('')          # Wingdings
BOX_GLYPHS_2 = frozenset('')   # Wingdings 2
# "TO : QATAR …", "TENDER NO. : RFQ …": a capitalised label and its value on one line.
LABEL_LINE = re.compile(r'^[A-Z][A-Z .]{1,25}?\s+:\s*\S')
ANSWER_LINE = '_' * 60


def _symbols(span):
    font = re.sub(r'[^a-z0-9]', '', str(span.get('font') or '').casefold())
    boxes = BOX_GLYPHS_2 if 'wingdings2' in font else BOX_GLYPHS
    return re.sub(r'[-]', lambda m: '☐' if m[0] in boxes else '•', span['text'])


def _drawn(page):
    """(rules, boxes): horizontal strokes and hairline bars as (x0, y, x1, weight); empty square tick
    boxes as (x0, y0, x1, y1)."""
    rules, boxes = [], []
    try:
        drawings = page.get_drawings()
    except Exception:
        return rules, boxes
    for drawing in drawings:
        for item in drawing.get('items') or []:
            if item[0] == 'l':
                a, b = item[1], item[2]
                if abs(a.y - b.y) <= 1 and abs(b.x - a.x) >= 20:
                    rules.append((min(a.x, b.x), (a.y + b.y) / 2, max(a.x, b.x), drawing.get('width') or 0))
            elif item[0] == 're':
                r = item[1]
                if r.height <= 2 and r.width >= 20:
                    rules.append((r.x0, (r.y0 + r.y1) / 2, r.x1, r.height))
                elif (6 <= r.width <= 20 and abs(r.width - r.height) <= 3 and drawing.get('color') is not None
                      and 's' in str(drawing.get('type') or '')
                      and (drawing.get('fill') is None or min(drawing['fill']) > 0.9)):
                    boxes.append((r.x0, r.y0, r.x1, r.y1))
    return rules, boxes


def _tick(box, boxes):
    """True (and the box is used) when a drawn tick box stands just left of the line."""
    for found in boxes:
        if 0 <= box[0] - found[2] <= 30 and found[1] < box[3] and found[3] > box[1]:
            boxes.remove(found)
            return True
    return False


def _union(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _title_layout(box, rules, width):
    """A form title printed centred (and underlined) on the client's page keeps that layout."""
    x0, _, x1, y1 = box
    if not (abs((x0 + x1) / 2 - width / 2) <= 20 and x1 - x0 < width * 0.6):
        return {}
    out = {'align': 'center'}
    if any(y1 - 3 <= y <= y1 + 4 and min(x1, rx1) - max(x0, rx0) >= 0.8 * (x1 - x0) and rx1 - rx0 <= 1.3 * (x1 - x0)
           for rx0, y, rx1, _ in rules):
        out['underline'] = True
    return out


def _answer_lines(rules, texts, areas, height):
    """Ruled lines for a written answer (two or more alike, one under the other): (top, length,
    number of lines) per group. A line that starts right after a label ("Name ____") is that label's field, not an answer."""
    lines = sorted((r for r in rules if r[3] <= 1.5 and r[2] - r[0] >= 150 and height * 0.09 < r[1] < height * 0.92
                    and not _inside((r[0], r[1], r[2], r[1]), areas)
                    and not any(0 <= r[0] + 2 - t[2] <= 152 and abs(t[3] - r[1]) <= 8 for t in texts)),
                   key=lambda r: r[1])
    groups = []
    for line in lines:
        last = groups[-1][-1] if groups else None
        if last and abs(line[0] - last[0]) <= 3 and abs(line[2] - last[2]) <= 3 and 8 <= line[1] - last[1] <= 40:
            groups[-1].append(line)
        else:
            groups.append([line])
    # Text between the lines (a label in each row) makes them a grid's rows, not a space to write in.
    return [(group[0][1], group[0][2] - group[0][0], len(group)) for group in groups if len(group) >= 2
            and not any(group[0][1] < (t[1] + t[3]) / 2 < group[-1][1] and t[2] > group[0][0] - 150
                        and t[0] < group[0][2] for t in texts)]


def _signing_area(page, table):
    """True for the client's signing boxes: every text beside or inside the drawn boxes is a signing
    label ("Signature", "Date", "Address" …), three or more of them."""
    left, top, right, bottom = table.bbox
    texts = []
    for block in page.get_text('dict', clip=(0, top, page.rect.width, bottom))['blocks']:
        for line in block.get('lines') or []:
            middle = (line['bbox'][1] + line['bbox'][3]) / 2
            text = ' '.join(''.join(span['text'] for span in line['spans']).split())
            if text and top <= middle <= bottom:
                texts.append(text)
    return len(texts) >= 3 and all(LABEL_ONLY.match(text) for text in texts)


def _signing_table(run, rules):
    """Signing labels ("Signature", "Date", "Name" …) as one table, in the order the client's boxes
    print them: row by row (the rule above each label's box), left to right. Labels the client prints
    side by side ("Signature … Date …") stay side by side."""
    top = min(item[1]['_signing'][1] for item in run) - 15

    def key(block):
        box = block['_signing']
        if block.get('_order') is not None:
            return (block['_order'], box[0])
        centre = (box[1] + box[3]) / 2
        tops = [y for rx0, y, rx1, _ in rules if top <= y <= centre and rx0 < box[2] + 120 and rx1 > box[2]]
        return (max(tops) if tops else box[1], box[0])

    ordered = sorted((item[1] for item in run), key=key)
    labels = [re.sub(r':\s*\{\{field:.*\}\}$', '', block['text']) for block in ordered]
    if pairs := _side_by_side(ordered, labels, key):
        return pairs
    return {'type': 'table', 'columns': ['', ''], 'header': False, 'signing': True,
            'rows': [[label, f'{{{{field:{label}}}}}'] for label in labels]}


def _side_by_side(ordered, labels, key):
    """The signing table with two label/box pairs per row, as the client's boxes stand, or None."""
    lefts = sorted({round(block['_signing'][0]) for block in ordered if block.get('_order') is None})
    if len(lefts) < 2 or lefts[-1] - lefts[0] < 120:
        return None
    middle = (lefts[0] + lefts[-1]) / 2
    rows = []   # [top, left label, right label]
    for block, label in zip(ordered, labels):
        side = 2 if block['_signing'][0] > middle else 1
        top = key(block)[0]
        if rows and abs(rows[-1][0] - top) <= 6 and rows[-1][side] is None and (side == 2 or rows[-1][2] is None):
            rows[-1][side] = label
        else:
            rows.append([top, None, None])
            rows[-1][side] = label
    if not any(left and right for _, left, right in rows) or any(left is None for _, left, _ in rows[:1]):
        return None
    text, layout = [], []
    for index, (_, left, right) in enumerate(rows):
        cells, entry = ['', '', '', ''], [{}, {}, {}, {}]
        if left:
            cells[0], cells[1] = left, '{{field:%s}}' % left
        else:   # a second right-hand label beside a tall box (Telephone over Fax number)
            owner = next(i for i in range(index - 1, -1, -1) if rows[i][1])
            entry[0] = entry[1] = None
            for column in (0, 1):
                layout[owner][column]['down'] = (layout[owner][column].get('down') or 1) + 1
        if right:
            cells[2], cells[3] = right, '{{field:%s}}' % right
        else:
            entry[1], entry[2], entry[3] = {'span': 3}, None, None
        text.append(cells)
        layout.append(entry)
    if any(layout[i][1] and layout[i][1].get('span') and layout[i][1].get('down') for i in range(len(layout))):
        return None
    return {'type': 'table', 'columns': [], 'signing': True, 'rows': text, 'cell_layout': layout,
            'column_shares': [18, 32, 18, 32]}


def _pair_bare_labels(items):
    """"TITLE :" printed beside its value (a block of its own, a hair higher): the label leads it."""
    out = list(items)
    for entry in list(out):
        top, block, box = entry
        if block['type'] != 'heading' or not LABEL_BARE.match(str(block.get('text') or '')) or box is None:
            continue
        partners = [other for other in out if other is not entry and other[2] is not None
                    and other[1]['type'] in ('heading', 'paragraph') and not other[1].get('_signing')
                    and not LABEL_BARE.match(str(other[1].get('text') or ''))
                    and not LABEL_VALUE.match(str(other[1].get('text') or ''))
                    and other[2][0] >= box[2] - 2 and other[2][1] < box[3] and other[2][3] > box[1]]
        if not partners:
            continue
        partner = min(partners, key=lambda other: other[2][0])
        label = LABEL_BARE.match(block['text'])[1].strip()
        value = ' '.join(str(partner[1].get('text') or '').split())
        out[out.index(partner)] = (min(top, partner[0]), {'type': 'paragraph', 'text': f'{label}: {value}',
                                                          'label_value': True}, partner[2])
        out.remove(entry)
    return out


def _reading_order(items, width):
    """Sort key of a page's items: top to bottom; on a page printed in two columns (each holding real
    text), a full-width block first, then the left column, then the right one, band by band."""
    mid = width / 2

    def box(item):
        return item[2] or item[1].get('_signing')

    def side(found):
        if found[2] <= mid + 8:
            return 0
        return 1 if found[0] >= mid - 8 else -1   # -1: across both columns

    chars = [0, 0, 0]
    for item in items:
        found = box(item)
        if found and item[1]['type'] in ('paragraph', 'heading'):
            chars[side(found)] += len(str(item[1].get('text') or ''))
    total = sum(chars)
    if not total or min(chars[0], chars[1]) < max(300, total * 0.2):
        return lambda item: (item[0],)
    full_tops = sorted(box(item)[1] for item in items if box(item) and side(box(item)) == -1)

    def key(item):
        found = box(item)
        if not found:
            return (0, 0, item[0])
        where = side(found)
        band = sum(1 for top in full_tops if (top < found[1] if where == -1 else top <= found[1]))
        return (band, where, item[0])
    return key


def _header_row(row):
    """A table's first row is its header only when it holds column titles: short, no sentence and no
    answer (a definitions table's first row is a definition, like the rows below it)."""
    cells = [str(cell).strip() for cell in row if str(cell or '').strip()]
    return bool(cells) and all(len(cell.split()) <= 6 and not cell.endswith((';', ':')) and '{{field:' not in cell
                               for cell in cells)


def _bold_line(line):
    spans = [span for span in line['spans'] if span['text'].strip()]
    return all('bold' in span['font'].casefold() or span['flags'] & 16 for span in spans)


def _other_size(above, box, text):
    """A new text printed in clearly larger or smaller letters under a list or note."""
    return (abs((above[3] - above[1]) - (box[3] - box[1])) > 1.8 and box[1] >= above[3] - 2 and text[:1].isupper())


def _foot(page):
    """Top of the page's foot when it prints its own page number there ("Page 1 of 3"), else its height."""
    height = page.rect.height
    tops = [line['bbox'][1] for block in page.get_text('dict')['blocks'] for line in block.get('lines') or []
            if line['bbox'][1] > height * 0.88 and PAGE_OF.search(''.join(span['text'] for span in line['spans']))]
    return min(tops) - 1 if tops else height


def _beside(box, others):
    """A line printed just right of this one on the same row (a term and its definition)."""
    return any(abs(other[1] - box[1]) <= 2.5 and 5 <= other[0] - box[2] <= 80 for other in others)


DEFINED_WORD = re.compile(r'^["“”]?[A-Za-z]{3,}')


def _pair_definitions(items):
    """A bold term printed left of its meaning on the same row ("Authorised Person" | "Any director …")
    is one definition; a blank for the meaning is named after the term."""
    out = list(items)
    for entry in list(out):
        top, block, box = entry
        term = ' '.join(str(block.get('text') or '').split())
        if (not block.get('_bold') or box is None or block.get('_signing') or len(term.split()) > 6
                or not DEFINED_WORD.match(term) or term.endswith(':') or '{{field' in term):
            continue
        partners = [other for other in out if other is not entry and other[2] is not None
                    and other[1]['type'] == 'paragraph' and not other[1].get('_bold')
                    and not other[1].get('label_value') and not other[1].get('_signing')
                    and not other[1].get('definition') and not other[1].get('answer_line')
                    and abs(other[2][1] - box[1]) <= 2.5 and 5 <= other[2][0] - box[2] <= 80]
        if not partners:
            continue
        partner = min(partners, key=lambda other: other[2][0])
        meaning = str(partner[1]['text']).replace('{{field:}}', '{{field:' + term + '}}')
        out[out.index(partner)] = (min(top, partner[0]), {'type': 'paragraph', 'text': meaning, 'definition': term},
                                   _union(box, partner[2]))
        out.remove(entry)
    return out


def _continuation_rules(page, tables):
    """Close a missing top border where parallel rules extend above the first detected row."""
    lines = []
    if not tables:
        return lines
    strokes = [item['rect'] for item in page.get_drawings()
               if item['rect'].width <= 2 and item['rect'].height > 8]
    for table in tables:
        left, top, right, _ = table.bbox
        ends = [r for r in strokes if left - 2 <= r.x0 <= right + 2 and r.y0 < top - 5 and r.y1 >= top]
        if len(ends) < 3 or max(r.y0 for r in ends) - min(r.y0 for r in ends) > 2:
            continue
        if min(r.x0 for r in ends) <= left + 2 and max(r.x0 for r in ends) >= right - 2:
            lines.append(((left, ends[0].y0), (right, ends[0].y0)))
    return lines


def _running(pdf, first, last):
    """The texts a controlled form repeats at the head or foot of its pages (document code, title,
    classification, version). The head prints once, at the start of the form; the foot is page furniture."""
    found = []
    for number in range(first, last + 1):
        page = pdf[number - 1]
        height, seen = page.rect.height, []
        for block in page.get_text('dict')['blocks']:
            for line in block.get('lines') or []:
                text = ' '.join(''.join(span['text'] for span in line['spans']).split())
                if text and (line['bbox'][3] < height * 0.14 or line['bbox'][1] > height * 0.9):
                    seen.append(_running_key(text))
        found.append(seen)
    if len(found) < 2:
        return set()
    counts = {}
    for seen in found:
        for key in set(seen):
            counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if key and count >= 2}


def _running_key(text):
    return re.sub(r'\d+', '#', ' '.join(re.findall(r'[a-z0-9]+', str(text).casefold())))


def _is_running(text, running):
    key = _running_key(text)
    if not key or not running:
        return False
    words = set(key.split())
    return key in running or any(len(words & set(item.split())) >= 0.7 * len(words | set(item.split())) for item in running)


def _table_running(grid, page, running):
    """True when the table is the running head or foot of the page (its lines repeat on the others)."""
    top, bottom = grid.bbox[1], grid.bbox[3]
    if not running or not (bottom < page.rect.height * 0.14 or top > page.rect.height * 0.9):
        return False
    texts = [line.text for cell in grid.cells for line in cell['lines']]
    return bool(texts) and sum(_is_running(text, running) for text in texts) >= len(texts) / 2


def page_blocks(page, running=frozenset(), first=True):
    """Blocks of one form page in reading order. A table keeps its positioned cells (`_grid`) for
    `extract`, which joins tables that run over a page. `running` texts print once: the head on the
    form's first page; the foot is left to the proposal's own pages."""
    height, width, foot = page.rect.height, page.rect.width, _foot(page)
    tables, grids, data_areas = [], [], []
    found = page.find_tables().tables
    extra = _continuation_rules(page, found)
    if extra:
        found = page.find_tables(add_lines=extra).tables
    rules, boxes = _drawn(page)
    marks = [box for box in boxes if any(_inside(box, [table.bbox]) for table in found)]
    boxes = [box for box in boxes if box not in marks]
    lines, fills = (page_lines(page, _symbols, marks), page_fills(page)) if found else ([], [])
    for table in found:
        if _signing_area(page, table):
            grids.append((table.bbox, []))   # the client's signing boxes: their labels are read below
            continue
        grid = read_grid(table, lines, fills)
        if grid is None:
            continue
        if _table_running(grid, page, running) and not (first and grid.bbox[1] < height / 2):
            data_areas.append(table.bbox)
            continue
        texts = [line.text for cell in grid.cells for line in cell['lines']]
        blank = sum(1 for cell in grid.cells if not cell['lines'])
        parts = [_clean(BLANK.sub('', part)).strip(' :') for text in texts for part in re.split(r'[ \t]{3,}', text)]
        labels = [part for part in parts if part]
        if labels and blank > 0.65 * len(grid.cells) and all(GRID_LABEL.fullmatch(part) for part in labels):
            grids.append((table.bbox, list(dict.fromkeys(labels))))   # a signing grid: labels and empty boxes
            continue
        if not texts:
            continue
        data_areas.append(table.bbox)
        grid.title = grid.bbox[3] < height * 0.14   # the form's own title block: nothing to answer in it
        tables.append(grid)
    grid_areas = [bbox for bbox, _ in grids]
    items, since_signing, texts = [], 99, []   # items: (top, block, box)
    page_text = [block for block in page.get_text('dict')['blocks'] if block.get('type') == 0]
    # Plain lines that start a text (first in their block, or after a bold line): a bold line beside one
    # starts a new term ("Authorised" beside "Any director …"); the term's second line does not.
    starts = []
    for block in page_text:
        shown = [line for line in block['lines'] if ''.join(span['text'] for span in line['spans']).strip()]
        for index, line in enumerate(shown):
            if not _bold_line(line) and (index == 0 or _bold_line(shown[index - 1])):
                starts.append(tuple(line['bbox']))
    for block in page_text:
        if _inside(block['bbox'], data_areas):
            continue
        in_grid = _inside(block['bbox'], grid_areas)
        segments = []   # the block's lines, split where a label line or a ticked option starts
        for line in block['lines']:
            text = ''.join(_symbols(span) for span in line['spans']).strip()
            box, top = tuple(line['bbox']), line['bbox'][1]
            if _inside(box, data_areas) or top >= foot:
                continue
            if not text or ((top < height * 0.09 or top > height * 0.92) and RUNNING_HEAD.search(text)):
                continue
            if _is_running(text, running) and (top < height * 0.14 and not first or top > height * 0.9):
                continue
            if RUNNING_HEAD.search(text) and len(text) < 90 and (top < height * 0.12 or top > height * 0.9):
                continue
            texts.append(box)
            last = segments[-1][-1] if segments else None
            same_line = bool(last) and (abs(last[2][3] - box[3]) <= 2 or _same_middle(last[2], box)) and box[0] >= last[2][2] - 1
            if (same_line and last[1] and not _bold_line(line) and box[0] - last[2][2] >= 5
                    and not text.startswith((':', '–', '- ')) and not last[0].rstrip().endswith(':')):
                same_line = False   # a bold term and its plain meaning beside it ("Purpose" "……"): two texts
            if re.fullmatch(r'[:.\-–]+', text) and not same_line:
                continue   # the ":" column of a signing block ("TITLE" ":" on one line stays a label)
            bold = _bold_line(line)
            label = LABEL_ONLY.match(text)
            since_signing += 1
            if label and (not re.match(r'title', text, re.I) or since_signing <= 4):
                since_signing = 0 if SIGNING.match(text) else since_signing
                name = text.rstrip(': ')
                items.append((top, {'type': 'paragraph', 'text': f'{name}: {{{{field:{name}}}}}', '_signing': box}, None))
                continue
            if in_grid:
                continue   # a signing grid's own text is its labels
            tick = _tick(box, boxes)
            if same_line and not tick:
                # "TO" … ": QATAR …" on one baseline is one line
                segments[-1][-1] = (f'{last[0]} {text}', last[1] and bold, _union(last[2], box))
                if LABEL_LINE.match(segments[-1][-1][0]) and len(segments[-1]) > 1:
                    segments.append([segments[-1].pop()])
                continue
            # A bold title or term starts its own text, and so does the plain text after it ("1. Disclosure"
            # over its clause; a definition's term under the definition before it).
            if (not segments or tick or LABEL_LINE.match(text) or LABEL_LINE.match(last[0])
                    or LABEL_BARE.match(last[0]) or bold != last[1] or (bold and _beside(box, starts))
                    or _other_size(last[2], box, text)):
                segments.append([])
            segments[-1].append((f'☐ {text}' if tick and not text.startswith('☐') else text, bold, box))
        for lines in segments:
            text = '\n'.join(text for text, _, _ in lines)
            box = lines[0][2]
            for other in lines[1:]:
                box = _union(box, other[2])
            heading = (len(text) <= 120 and (text.isupper() or all(bold for _, bold, _ in lines)) and len(lines) <= 2)
            entry = {'type': 'heading' if heading else 'paragraph', 'text': mark_fields(text if heading else _flow(text))}
            if heading and len(lines) == 1:
                entry.update(_title_layout(box, rules, width))
            if all(bold for _, bold, _ in lines):
                entry['_bold'] = True
            items.append((box[1], entry, box))
    items = _pair_definitions(_pair_bare_labels(items))
    for _, block, _ in items:
        block.pop('_bold', None)
    asked = ' '.join(str(block.get('text') or '') for _, block, _ in items).casefold()
    for bbox, labels in grids:   # a label the form already asks for elsewhere on the page is not repeated
        for offset, label in enumerate(label for label in labels if f'{label.casefold()}:' not in asked):
            items.append((bbox[1] + offset * 0.01, {'type': 'paragraph', 'text': f'{label}: {{{{field:{label}}}}}',
                                                    '_signing': tuple(bbox), '_order': offset}, None))
    for top, length, count in _answer_lines(rules, texts, data_areas + grid_areas, height):
        x0 = next((r[0] for r in rules if r[1] == top), 0)
        items.append((top, {'type': 'paragraph', 'text': '\n'.join([ANSWER_LINE] * count), 'answer_line': True},
                      (x0, top, x0 + length, top)))
    for grid in tables:
        items.append((grid.bbox[1], {'type': 'table', '_grid': grid}, grid.bbox))
    ordered, run = [], []
    for item in sorted(items, key=_reading_order(items, width)) + [(None, {'type': 'end'}, None)]:
        if item[1].get('_signing'):
            run.append(item)
            continue
        if len(run) >= 2:
            ordered.append(_signing_table(run, rules))
        elif run:
            ordered.append({key: value for key, value in run[0][1].items() if not key.startswith('_')})
        run = []
        if item[1]['type'] != 'end':
            ordered.append(item[1])
    return _label_values(ordered)


LABEL_VALUE = re.compile(r'^([A-Z][A-Za-z .]{0,30}?)\s*\n?\s*:\s*(\S.*)$', re.S)
LABEL_BARE = re.compile(r'^([A-Z][A-Za-z .]{0,30}?)\s*\n?\s*:\s*$')
GRID_LABEL = re.compile(r'(?:date|title|name|signature|designation|position|telephone|fax|e-?mail|company|address)'
                        r'(?: number| name| of signatory)?', re.I)


def _label_values(blocks):
    """'TO' over ': QATAR …' is one label and its value, not a heading; a wrapped value line that
    follows it (title case, no label of its own) belongs to that value."""
    out = []
    for block in blocks:
        text = str(block.get('text') or '')
        match = LABEL_VALUE.match(text) if block['type'] == 'heading' else None
        if match:
            out.append({'type': 'paragraph', 'text': f"{match[1].strip()}: {' '.join(match[2].split())}",
                        'label_value': True})
            continue
        bare = LABEL_BARE.match(text) if block['type'] == 'heading' else None
        if bare and out and out[-1]['type'] == 'paragraph' and not out[-1].get('label_value'):
            # the value printed a hair above its label ("TITLE" / ":"): the label leads that value
            out[-1] = {**out[-1], 'text': f"{bare[1].strip()}: {out[-1]['text']}", 'label_value': True}
            continue
        if (block['type'] == 'heading' and out and out[-1].get('label_value') and not text.isupper()
                and ':' not in text):
            out[-1]['text'] += ' ' + ' '.join(text.split())
            continue
        out.append(block)
    return out


def _flow(text):
    """Lines of one paragraph joined; a line that ends a field label or a list item keeps its break."""
    lines = text.split('\n')
    out = lines[:1]
    for line in lines[1:]:
        # (a number needs its full stop or a second level: "Attachment" / "1 of this Appendix" runs on)
        if re.match(r'^(?:[A-Za-z]\)|\(?[ivx]+\)|\d+(?:\.\d+)*\.\s|\d{1,2}\.(?=["“A-Z])|\d+(?:\.\d+)+\s|[•\-–]\s|ITEM\s+\d+\s*(?::|$)'
                    r'|[A-Z]{4,},?$)', line) \
                or re.match(r'^\([A-Z]\)\s', line) and re.search(r'[.:;]\s*$', out[-1]) \
                or out[-1].rstrip().endswith(':') \
                or BLANK.search(out[-1]) and len(out[-1]) < 70 \
                or re.match(r'^[A-Z][A-Z .]{1,20}\s:\s\S', out[-1]) and len(out[-1]) < 70 \
                or re.match(r'^[A-Z][A-Z .]{1,20}\s:\s\S', line):   # "ATTENTION : …" is its own line
            out.append(line)
        else:
            out[-1] = out[-1].rstrip() + ' ' + line.lstrip()
    # "… Complex ATTENTION : Manager": a capitalised label inside a line starts a line of its own.
    text = re.sub(r'[ \t]+(?=[A-Z]{4,}(?: [A-Z]{2,})?\s:\s)', '\n', '\n'.join(out))
    # "… (ii). ITEM 3: That …": a numbered item of the form starts a line, and so does its text;
    # "…; (B) reproduce …": a lettered clause after a semicolon starts a line.
    # ("… contained in ITEM 1 paragraphs (A) …" is a reference, not an item.)
    text = re.sub(r'[ \t]+(ITEM[ \t]+\d+[ \t]*:)[ \t]*\n?', r'\n\1\n', text)
    text = re.sub(r'(?<=[.;])[ \t]+(ITEM[ \t]+\d+)[ \t]+(?=[A-Z])', r'\n\1\n', text)
    text = re.sub(r'(?m)^(ITEM[ \t]+\d+)[ \t]+(?=[A-Z])', r'\1\n', text)
    # "…; (B) reproduce …" / "…; II. If …" / "…; or ii. uses …" / "…; (b) The measures …": a lettered or
    # roman clause after a semicolon starts a line.
    text = SEMICOLON_CLAUSE.sub(r'\1\n', text)
    # "… recovery process 2.2.7. The security …" / "… information. 3.2. This …": a numbered clause printed
    # on from the line before starts a line ("clause 2.2.7" / "Law No 13 of 2016" are references).
    text = re.sub(r'(?<=[a-z).;:])[ \t]+(?=\d{1,2}(?:\.\d{1,2}){1,3}\.?[ \t]+[A-Z])', _clause_break, text)
    text = re.sub(r'(?<=\.)[ \t]+(?=\d{1,2}\.[ \t]+[A-Z])', _clause_break, text)
    # "… staff. B. Technical measures" (a lettered title at the end of the line) starts a line.
    return re.sub(r'(?m)(?<=[.;])[ \t]+(?=[A-Z]\.[ \t]+[A-Z][a-z]+(?:[ \t]+[a-z]+){0,4}[ \t]*$)', '\n', text)


SEMICOLON_CLAUSE = re.compile(r'(;(?:[ \t]+(?:or|and))?)[ \t]+(?=(?:\([A-Za-z]\)|\(?[ivx]{1,4}[.)]|[IVX]+\.)\s)')
REFERENCE_WORD = re.compile(r'\b(?:clause|clauses|section|sections|item|items|paragraph|paragraphs|article|articles|'
                            r'no|of|in|under|see|and|to|per|with)\s*$', re.I)


def _clause_break(match):
    return ' ' if REFERENCE_WORD.search(match.string[max(0, match.start() - 20):match.start()]) else '\n'


def extract(pdf, first, last):
    blocks = _form_blocks(pdf, first, last)
    for block in blocks:
        block.pop('_reliable', None), block.pop('_repeated', None)
    return blocks


def _form_blocks(pdf, first, last):
    running, blocks = _running(pdf, first, last), []
    for number in range(first, last + 1):
        found = page_blocks(pdf[number - 1], running, first=number == first)
        # A table that runs over the page is one table: its last part, then the next page's first block.
        if blocks and found and '_grid' in blocks[-1] and '_grid' in found[0] \
                and continues(blocks[-1]['_grid'], found[0]['_grid']):
            blocks[-1] = {'type': 'table', '_grid': join(blocks[-1]['_grid'], found[0]['_grid'])}
            found = found[1:]
        blocks += found
    out = []
    for block in blocks:
        if '_grid' not in block:
            out.append(block)
            continue
        table = table_block(block['_grid'], _header_row)
        if table is None:
            continue
        for row, cells in zip(table['rows'], table['cell_layout']):
            for column, value in enumerate(row):
                row[column] = mark_fields(value)
        out.append(table)
    return _form_layout(_join_blocks(out))


WORDS = re.compile(r'[^\W_]+')


def tables_of(page):
    return [table.bbox for table in page.find_tables().tables]


def _shaded_outside(page, tables):
    """True when the client drew shaded label or note boxes that are not part of any table (a highlighted
    word is not a box): the rebuilt form would lose them."""
    height = page.rect.height
    for (x0, y0, x1, y1), rgb in page_fills(page):
        if y1 < height * 0.1 or y0 > height * 0.9 or _inside((x0, y0, x1, y1), tables) or x1 - x0 < 40 or y1 - y0 < 9:
            continue
        lines = [line for block in page.get_text('dict', clip=(x0, y0, x1, y1))['blocks'] for line in block.get('lines') or []
                 if ''.join(span['text'] for span in line['spans']).strip()]
        if lines and y1 - y0 > 1.7 * (lines[0]['bbox'][3] - lines[0]['bbox'][1]) - 1:
            return True
    return False


def printed_area(pdf, first, last):
    """The part of the client's pages that holds anything, the same on every page of the form: its
    white margins are left out when the pages themselves are printed, so the text stays readable."""
    import pymupdf

    area, whole = pymupdf.Rect(), pdf[first - 1].rect
    for number in range(first, last + 1):
        page = pdf[number - 1]
        if page.rect != whole:
            return None
        for box in ([block['bbox'] for block in page.get_text('dict')['blocks']]
                    + [drawing['rect'] for drawing in page.get_drawings()]
                    + [annotation.rect for annotation in page.widgets() or []]):
            area |= pymupdf.Rect(box)
    area = (area + (-8, -8, 8, 8)) & whole
    return None if area.is_empty or area.width < whole.width * 0.4 or area.height < whole.height * 0.25 else area


def _same_middle(left, right):
    """Two texts on one line although a symbol makes one of them taller ("Pass" "– Put a tick mark (✓)")."""
    return (abs((left[1] + left[3]) - (right[1] + right[3])) <= 2 and abs(left[3] - right[3]) <= 5)


def fidelity(pdf, first, last, blocks):
    """How completely the rebuilt form carries the client's pages: {'ok', 'missing', 'share', 'reason'}.
    Every word (running heads aside) and every tick box of the pages must be in the blocks, and every
    table must have resolved to one clean grid."""
    from collections import Counter

    running, wanted, boxes, lost_layout = _running(pdf, first, last), Counter(), 0, False
    for number in range(first, last + 1):
        page = pdf[number - 1]
        height, foot = page.rect.height, _foot(page)
        lost_layout = lost_layout or _shaded_outside(page, tables_of(page))
        for block in page.get_text('dict')['blocks']:
            for line in block.get('lines') or []:
                if line['bbox'][1] >= foot:
                    continue
                text = ''.join(_symbols(span) for span in line['spans'])
                top = line['bbox'][1]
                if _is_running(text, running) or (RUNNING_HEAD.search(' '.join(text.split())) and len(' '.join(text.split())) < 90
                                                  and (top < height * 0.12 or top > height * 0.9)):
                    continue
                boxes += text.count('☐')
                wanted.update(word.casefold() for word in WORDS.findall(text))
        boxes += len(_drawn(page)[1])
    texts = []
    for block in blocks:
        texts += [str(block.get('text') or ''), *(str(item) for item in block.get('items') or [])]
        for row in ([block['columns']] if block.get('columns') else []) + list(block.get('rows') or []):
            texts += [str(cell) for cell in row]
        if block.get('definition'):
            texts.append(block['definition'])
        texts.append(block.get('_repeated') or '')   # header rows the client prints on every page, kept once
    built = '\n'.join(texts)
    have = Counter(word.casefold() for word in WORDS.findall(re.sub(r'\{\{field:[^}]*\}\}', ' ', built)))
    missing = wanted - have
    # A row number spread over its cell ("1   0") is one number in the rebuilt form.
    joined = Counter(digit for word, count in (have - wanted).items() if word.isdigit() for digit in word * count)
    missing -= Counter({word: count for word, count in joined.items() if word in missing})
    total = sum(wanted.values())
    lost = sum(missing.values())
    share = 1 - lost / total if total else 0.0
    reason = ''
    if not total:
        reason = 'the pages have no readable text'
    elif share < MIN_WORDS:
        reason = f'{lost} of {total} words could not be placed'
    elif built.count('☐') != boxes:
        reason = f"{built.count('☐')} of {boxes} tick boxes were read"
    elif any(block.get('_reliable') is False for block in blocks):
        reason = 'a table could not be resolved to clean rows and columns'
    elif lost_layout:
        reason = 'answer boxes drawn outside a table could not be rebuilt'
    return {'ok': not reason, 'share': round(share, 4), 'missing': sorted(missing)[:30], 'reason': reason}


MIN_WORDS = 0.985


def _form_layout(blocks):
    """The client's form layout: label/value lines ("TO", "TENDER NO.", "TITLE" …) one under the other
    print as a two-column table with the labels in bold; "•" lines print as bullets."""
    out, run, terms = [], [], []
    for block in blocks + [{'type': 'end'}]:
        if block['type'] == 'paragraph' and block.get('definition'):
            terms.append(block)
            continue
        if terms:
            # Terms and their meanings, as the form prints them: the term in bold beside its meaning.
            rows = [[item['definition'], item['text']] for item in terms]
            out.append({'type': 'table', 'columns': [], 'rows': rows, 'column_shares': [25, 75],
                        'cell_runs': {f'{index}:0': [{'text': row[0], 'bold': True}] for index, row in enumerate(rows)}})
            terms = []
        if block['type'] == 'paragraph' and block.get('label_value'):
            run.append(block)
            continue
        if len(run) >= 2:
            rows = [[part.strip() for part in str(item['text']).split(':', 1)] for item in run]
            out.append({'type': 'table', 'columns': ['', ''], 'header': False, 'label_value': True, 'rows': rows,
                        'cell_runs': {f'{index}:0': [{'text': row[0], 'bold': True}] for index, row in enumerate(rows)}})
        else:
            out.extend(run)
        run = []
        lines = str(block.get('text') or '').split('\n')
        if block['type'] == 'paragraph' and all(line.startswith('• ') for line in lines):
            out.append({'type': 'bullets', 'items': [line[2:].strip() for line in lines]})
        elif block['type'] == 'paragraph' and not block.get('answer_line'):
            out.extend(_clauses(block))
        elif block['type'] == 'heading' and '\n' in str(block.get('text') or ''):
            # "Receiving" / "Party" is one title; a title over its first sentence ("… AGREEMENT" /
            # "This Agreement takes effect …") is the title and a paragraph.
            title, _, rest = block['text'].partition('\n')
            if rest.upper() == rest or not re.search(r'[a-z]{2,}.*\s\S+\s', rest):
                out.append({**block, 'text': ' '.join(block['text'].split())})
            else:
                out.extend([{**block, 'text': title.strip()}, *_clauses({'type': 'paragraph', 'text': rest})])
        elif block['type'] != 'end':
            out.append(block)
    return out


# Rejlers layout guide (RADAI_LAYOUT_GUIDE.md), points from the left margin: list text at 43 pt, a bullet
# 18 pt before it; a clause number at the margin with its text at 43 pt; a lettered or roman sub-clause
# marker a little wider than a bullet, its text also at 43 pt. Wrapped lines align with the text.
CLAUSE_INDENT = {'left': 43, 'first': -43}
SUB_CLAUSE_INDENT = {'left': 43, 'first': -21.2}   # one decimal: a reviewer's save keeps it exactly
BULLET_LINE_INDENT = {'left': 43, 'first': -18}
CLAUSE_NUMBER = re.compile(r'^(\d{1,2}\.(?:\d{1,2}\.?){0,3})[ \t]+(?=\S)')   # "2." "2.1" "2.2.6." (not "15 days")
SUB_CLAUSE = re.compile(r'^(\(?[a-z]{1,2}\)|\([A-Z]\)|[A-Z]\)|\(?[ivx]{1,5}\)|[ivx]{1,5}\.|[IVX]{1,5}\.(?=[ \t]+[A-Z])|•)'
                        r'[ \t]+(?=\S)')
# A form's own sub-title: "ITEM 1:", "4. Rights", "2.3. Functions and obligations of staff",
# "B. Technical measures", "DEFINITIONS".
INLINE_HEADING = re.compile(r"^(?:ITEM[ \t]+\d+[ \t]*:?|(?:\d{1,2}(?:\.\d{1,2}){0,3}\.?|[A-Z]\.)[ \t]+[A-Z][A-Za-z&/,()'’\- ]{2,48}"
                            r"|[A-Z][A-Z0-9&/\- ]{3,48}[A-Z])$")
LEADING_TITLE = re.compile(r'^((?:[A-Z][A-Z&\-]+[ \t]+){1,7}[A-Z][A-Z&\-]+)[ \t]+(?=[A-Z][a-z])')


def _clauses(block):
    """A form paragraph as the client prints it: one paragraph per clause or sub-clause (each its own
    paragraph, not lines of one), numbered clauses and sub-clauses on a hanging indent, the form's
    sub-titles as headings. The wording is not changed."""
    text = LEADING_TITLE.sub(r'\1\n', str(block.get('text') or ''))   # "DATA PROCESSING APPENDIX This …"
    text = SEMICOLON_CLAUSE.sub(r'\1\n', text)   # "…; or iv. is …" joined across a page or column
    out = []
    for line in (line.strip() for line in text.split('\n')):
        if not line:
            continue
        if INLINE_HEADING.match(line) and len(line.split()) <= 7 and '{{field' not in line:
            out.append({'type': 'heading', 'text': line})
            continue
        sub, number = SUB_CLAUSE.match(line), CLAUSE_NUMBER.match(line)
        if line.startswith('☐') or not (sub or number):
            out.append({**block, 'text': line})
        elif sub:
            indent = BULLET_LINE_INDENT if sub[1] == '•' else SUB_CLAUSE_INDENT
            out.append({**block, 'text': f'{sub[1]}\t{line[sub.end():]}', 'indent': indent})
        else:
            out.append({**block, 'text': f'{number[1]}\t{line[number.end():]}', 'indent': CLAUSE_INDENT})
    return out


def _join_blocks(blocks):
    """The form's own paragraphs: a sentence the PDF split over two text blocks (or two pages) is
    one paragraph again; the form's title repeated at the top of each page is printed once."""
    out, headings = [], set()
    for block in blocks:
        text = str(block.get('text') or '')
        if block['type'] == 'heading':
            key = ' '.join(text.split()).casefold()
            if key in headings:
                continue   # the running title of the form's next page
            headings.add(key)
        previous = out[-1] if out else None
        if (previous and block['type'] == 'paragraph' and previous['type'] == 'paragraph'
                and not previous.get('label_value') and not block.get('label_value') and not previous.get('answer_line')
                and not previous.get('definition') and not block.get('definition')
                and re.match(r'^[a-z(]', text) and not re.match(r'^\(?[a-z]{1,4}\)|^[ivx]{1,4}\.\s', text)
                and not re.search(r'[.:;!?]\s*$|\}\}\s*$', str(previous.get('text') or ''))):
            out[-1] = {**previous, 'text': previous['text'].rstrip() + ' ' + text.lstrip()}
            continue
        out.append(block)
    return out


def read_forms(path, requests):
    """{request key: [{'pages': [first, last], 'blocks': [...]}]} for the forms found in one PDF.
    `requests` is [(key, title)]."""
    import pymupdf

    found = {}
    if not requests:
        return found
    with pymupdf.open(str(path)) as pdf:
        heads = page_heads(pdf)
        for key, title in requests:
            spans = locate(pdf, title, heads)
            for span in spans:
                blocks = _form_blocks(pdf, *span)
                checked = fidelity(pdf, *span, blocks)
                for block in blocks:
                    block.pop('_reliable', None), block.pop('_repeated', None)
                # `original`: the rebuilt form is not a faithful copy, so the client's own pages print.
                found.setdefault(key, []).append({'pages': list(span), 'blocks': blocks, 'fidelity': checked,
                                                  **({} if checked['ok'] else {
                                                      'original': True, 'original_reason': checked['reason']})})
    return found
