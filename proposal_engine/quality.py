"""Proposal quality checks from defects found in submitted bids (DEC-TP-002).

Framework-independent: durations stated in text, numbered table rows left empty, and the
comparison of durations from different sources. The Django layer adds Planning and the
opportunity; the CLI can run the same checks on a folder.
"""
from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

DAYS_PER = {'day': 1.0, 'week': 7.0, 'month': 30.4375, 'year': 365.25}

_AMOUNT_UNIT = (r'(\d{1,4}(?:\.\d{1,4})?)\s*(?:\([\w\s-]{1,30}\)\s*)?(?:calendar\s+|working\s+)?'
                r'(days?|weeks?|months?|years?)\b')
DURATION = re.compile(_AMOUNT_UNIT, re.I)
# An overall duration as a proposal states it ("project duration of 12 months", "Overall completion
# 193 days"); phase and activity durations are not overall durations and are not matched.
OVERALL_DURATION = re.compile(
    r'\b(?:overall|total|project|contract|completion)\s+(?:project\s+)?(?:period|duration|time|schedule|completion)\b'
    r'[^.\n]{0,60}?\b' + _AMOUNT_UNIT, re.I)
NUMBERING = re.compile(r'^\(?\d{1,3}(?:\.\d{1,3})*[.)]?$')
QUALIFICATION_DOCUMENT = re.compile(r'qualif|assumption|exclusion|deviation|clarification', re.I)


def duration_days(text):
    """'12 months' -> 365, '193 (one hundred ninety-three) days' -> 193; None if no duration."""
    match = DURATION.search(str(text or ''))
    if not match:
        return None
    return round(float(match.group(1)) * DAYS_PER[match.group(2).casefold().rstrip('s')])


def duration_months(text):
    """Preserve contractual month values; convert other calendar units at Planning precision."""
    match = DURATION.search(str(text or ''))
    if not match or re.search(r'\bworking\b', match[0], re.I):
        return None
    value = Decimal(match[1])
    unit = match[2].casefold().rstrip('s')
    if unit == 'month':
        return value if value > 0 else None
    if unit == 'year':   # a contract year is twelve contractual months
        return value * 12 if value > 0 else None
    return (value * Decimal(str(DAYS_PER[unit])) / Decimal('30.4375')).quantize(Decimal('0.0001')) if value > 0 else None


def _block_texts(block):
    texts = [str(block.get('text') or '')]
    texts += [str(item) for item in block.get('items') or []]
    texts += [' '.join(str(cell or '') for cell in row) for row in block.get('rows') or []]
    return texts


def stated_durations(blocks):
    """[(days, statement)] for each overall duration stated in drafted blocks."""
    found = []
    for block in blocks or []:
        for text in _block_texts(block):
            for match in OVERALL_DURATION.finditer(text):
                statement = ' '.join(match.group(0).split())
                found.append((duration_days(f'{match.group(1)} {match.group(2)}'), statement))
    return found


def same_duration(a, b):
    return abs(a - b) <= max(7, 0.05 * max(a, b))


def duration_conflict(entries):
    """True when any two (days, label) entries disagree beyond the tolerance."""
    values = [days for days, _ in entries if days]
    return any(not same_duration(a, b) for i, a in enumerate(values) for b in values[i + 1:])


def blank_numbered_rows(rows):
    """Numbers of rows whose first cell is only a number ("1.") and whose other cells are empty."""
    out = []
    for row in rows or []:
        cells = [' '.join(str(cell or '').split()) for cell in row]
        if len(cells) >= 2 and NUMBERING.match(cells[0]) and not any(cells[1:]):
            out.append(cells[0])
    return out


def docx_blank_numbered_rows(path):
    """Numbers of blank numbered rows in every table of a Word document (nested tables included)."""
    from docx import Document
    from docx.oxml.ns import qn

    def text(element):
        return ''.join(node.text or '' for node in element.iter(qn('w:t')))

    document = Document(str(path))
    out = []
    for table in document.element.body.iter(qn('w:tbl')):
        rows = [[text(tc) for tc in tr.findall(qn('w:tc'))] for tr in table.findall(qn('w:tr'))]
        out += blank_numbered_rows(rows)
    return out


def folder_blank_row_findings(results, out_root):
    """ERROR findings for qualification-type documents of the updated folder with blank numbered rows."""
    found = []
    for result in results:
        if result.status not in ('updated', 'retained') or not result.output:
            continue
        if not result.output.casefold().endswith('.docx') or not QUALIFICATION_DOCUMENT.search(result.path):
            continue
        try:
            numbers = docx_blank_numbered_rows(Path(out_root) / result.output)
        except Exception:   # an unreadable document is reported by the update itself
            continue
        if numbers:
            found.append(('ERROR', 'QUALIFICATION_BLANK_ROW',
                          f"{result.path}: table row(s) {', '.join(numbers[:5])} are numbered but empty; "
                          f"fill or delete them"))
    return found
