"""Sign copies of the client's original form PDFs for the bidder.

A form's signature lines ("Signed by", "Signature", "Signed") belong to the party whose label is
nearest in the same column ("for and on behalf of <client>", "For Processor", "For and behalf of
Tenderer"). Lines that belong to the client stay blank. On the bidder's lines the stored signature
is placed after the label, the signatory's name and position are written on the party's Name and
Title / Position / Designation lines, and, when the proposal is finalized, the issue date on its
Date line and the company stamp on a line that asks for a seal or stamp. The original file is
never changed: the caller keeps it and receives a signed copy.

A signature line that cannot be assigned to a party is left blank and reported, so the form stays
open for the bid team.
"""
from __future__ import annotations

import re

SIGN_LABEL = re.compile(r'^\s*(signed\s+by|signature|signed)\b', re.I)
NAME_LABEL = re.compile(r'^\s*name\b', re.I)
TITLE_LABEL = re.compile(r'^\s*(job\s+title|title|position|designation)\b', re.I)
DATE_LABEL = re.compile(r'^\s*date\b', re.I)
SEAL = re.compile(r'\b(seal|stamp)\b', re.I)
BIDDER = re.compile(r'\b(contractor|tenderer|bidder|processor|supplier|vendor|consultant|service provider)\b', re.I)
PARTY = re.compile(r'\b(for\s+(and\s+)?(on\s+)?behalf\s+of|^for\s+\w+)', re.I)
ABOVE, BELOW, BLOCK = 90, 30, 180   # points: where a party label and the party's lines are looked for


def _lines(page):
    out = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            spans = [s for s in line['spans'] if s['text'].strip()]
            if spans:
                out.append({'bbox': line['bbox'], 'text': ''.join(s['text'] for s in line['spans']).strip(),
                            'size': spans[0]['size']})
    return sorted(out, key=lambda l: (round(l['bbox'][1]), l['bbox'][0]))


def _same_column(a, b):
    return min(a['bbox'][2], b['bbox'][2]) - max(a['bbox'][0], b['bbox'][0]) > 5 or abs(a['bbox'][0] - b['bbox'][0]) < 12


LEADER = re.compile(r'^[.…_\-\s]+$|^(\.\.|…|__)')


def _words(page, line):
    words = [w for w in page.get_text('words') if w[1] >= line['bbox'][1] - 2 and w[3] <= line['bbox'][3] + 2
             and w[0] >= line['bbox'][0] - 2 and w[2] <= line['bbox'][2] + 2]
    return sorted(words, key=lambda w: w[0])


def _label_end(page, line, pattern=None):
    """x after the label ("Signed by", "Signature with official seal", "Name:"): it stops at a
    dotted or underlined leader, after a colon, or before a following "Date"."""
    end = None
    for index, word in enumerate(_words(page, line)):
        text = word[4]
        if LEADER.match(text) or (index and text.casefold().startswith('date')):
            break
        end = word[2]
        if text.endswith(':'):
            break
    end = end if end is not None else line['bbox'][0] + 40
    # A colon printed apart from its label ("Name      :") belongs to the label.
    for word in page.get_text('words'):
        if word[4] == ':' and abs(word[1] - line['bbox'][1]) < 4 and end - 2 <= word[0] <= end + 90:
            end = max(end, word[2])
    return end + 6


def _write(page, x, line, value, size):
    """The value on the line, in a smaller size if needed to stay inside the page."""
    import pymupdf

    limit = page.rect.width - 30 - x
    size = min(9, size)
    while size > 6 and pymupdf.get_text_length(value, fontname='helv', fontsize=size) > limit:
        size -= 0.5
    page.insert_text((x, line['bbox'][3] - 2), value, fontsize=size, fontname='helv', color=(0, 0, 0.45))


def _party(line, lines, clients):
    """'client', 'bidder' or None for the signature line."""
    if any(c.casefold() in line['text'].casefold() for c in clients):
        return 'client'
    if BIDDER.search(line['text']):
        return 'bidder'
    near = []
    for other in lines:
        if other is line or not _same_column(line, other):
            continue
        dy = other['bbox'][1] - line['bbox'][1]
        if -ABOVE <= dy <= BELOW and (PARTY.search(other['text']) or BIDDER.search(other['text'])):
            near.append((abs(dy), other))
    for _, other in sorted(near, key=lambda item: item[0]):
        if any(c.casefold() in other['text'].casefold() for c in clients):
            return 'client'
        if BIDDER.search(other['text']):
            return 'bidder'
    return 'bidder' if not near else None


def _block_lines(line, lines, signatures):
    """The bidder party's own lines. Below the signature line down to the next signature line in
    the column; above it only when no other signature line is above (the party's lines then
    surround its signature). Lines in another column count when that column has no signature
    line of its own (a form printing "Date" or "Title" beside the signature)."""
    y = line['bbox'][1]
    others = [s['bbox'][1] for s in signatures if s is not line and _same_column(s, line)]
    above = [o for o in others if o < y and y - o <= BLOCK]
    below = [o for o in others if o > y and o - y <= BLOCK]
    top = y - 3 if above else y - BLOCK
    bottom = min(below) - 5 if below else y + BLOCK
    own = []
    for other in lines:
        if other is line or not top <= other['bbox'][1] <= bottom:
            continue
        if _same_column(other, line):
            own.append(other)
        elif not any(s is not line and _same_column(s, other) and abs(s['bbox'][1] - other['bbox'][1]) <= BLOCK
                     for s in signatures) and abs(other['bbox'][1] - y) <= 45:
            own.append(other)
    return own


MIN_SIGNATURE_HEIGHT = 12   # points


def _picture(page, image_path, x, line, width, centred=False, lines=()):
    """A signature stands on its line, no taller than the space below the printed line above it
    (the form's own text stays readable); a stamp is centred on its line. Returns the width used."""
    import pymupdf
    from PIL import Image

    with Image.open(image_path) as image:
        ratio = image.height / image.width
    height = width * ratio
    if centred:
        middle = (line['bbox'][1] + line['bbox'][3]) / 2
        top, bottom = middle - height / 2, middle + height / 2
    else:
        bottom = line['bbox'][3] + 3
        above = [o['bbox'][3] for o in lines if o['bbox'][3] <= line['bbox'][1] + 1
                 and min(o['bbox'][2], x + width) - max(o['bbox'][0], x) > 0]
        if above:
            room = bottom - (max(above) + 1)
            if room < height:
                height = max(room, MIN_SIGNATURE_HEIGHT)
                width = height / ratio
        top = bottom - height
    page.insert_image(pymupdf.Rect(x, top, x + width, bottom), filename=str(image_path), keep_proportion=True)
    return width


def sign_copy(data, *, signature, clients, name='', position='', stamp=None, date=None,
              signature_width=95, stamp_width=48, dry_run=False):
    """(signed PDF bytes, report). `clients`: the client's names as forms print them. `dry_run`
    only counts the lines (nothing placed)."""
    import pymupdf

    clients = [c for c in clients if c and len(c.strip()) >= 3]
    report = {'signed': 0, 'client_lines_left_blank': 0, 'unassigned': 0, 'names': 0, 'dates': 0, 'stamps': 0}
    with pymupdf.open(stream=data, filetype='pdf') as document:
        for page in document:
            lines = _lines(page)
            signatures = [l for l in lines if SIGN_LABEL.match(l['text'])]
            for line in signatures:
                party = _party(line, lines, clients)
                if party == 'client':
                    report['client_lines_left_blank'] += 1
                    continue
                if party is None:
                    report['unassigned'] += 1
                    continue
                if dry_run:
                    report['signed'] += 1
                    continue
                used = _picture(page, signature, _label_end(page, line, SIGN_LABEL), line, signature_width, lines=lines)
                report['signed'] += 1
                own = _block_lines(line, lines, signatures)
                if stamp and SEAL.search(line['text']):
                    _picture(page, stamp, _label_end(page, line, SIGN_LABEL) + used + 8, line, stamp_width,
                             centred=True)
                    report['stamps'] += 1
                for other in own:
                    value = None
                    if NAME_LABEL.match(other['text']) and name:
                        value, pattern = name, NAME_LABEL
                    elif TITLE_LABEL.match(other['text']) and position:
                        value, pattern = position, TITLE_LABEL
                    elif date and DATE_LABEL.search(other['text']) and not SIGN_LABEL.match(other['text']):
                        value, pattern = date, DATE_LABEL
                    elif stamp and SEAL.search(other['text']):
                        _picture(page, stamp, _label_end(page, other, SEAL), other, stamp_width, centred=True)
                        report['stamps'] += 1
                    if value:
                        _write(page, _label_end(page, other, pattern), other, value, other['size'])
                        report['dates' if pattern is DATE_LABEL else 'names'] += 1
                # A "Signature … Date" line asks for the date on the same line.
                if date and re.search(r'\bdate\b', line['text'], re.I):
                    match = [w for w in page.get_text('words') if w[4].casefold().startswith('date')
                             and abs(w[1] - line['bbox'][1]) < 4]
                    if match:
                        _write(page, match[0][2] + 6, line, date, line['size'])
                        report['dates'] += 1
        return document.tobytes(garbage=3, deflate=True), report
