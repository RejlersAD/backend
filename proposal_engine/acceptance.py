"""Acceptance check on a finished technical proposal PDF (Q-102142 Rev 26 review).

Runs on the printed PDF, not on the draft content, so it sees exactly what COMPANY would receive.
Every rule returns its failures with page numbers; any failure blocks publication.

    python -m proposal_engine.acceptance proposal.pdf --expect expect.json
    python manage.py check_proposal_pdf Q-102142            (expectations from the stored version)

Expectations (all optional; a rule without its expectation checks what it can):
    {"packages": [{"number": 1, "code": "P11732", "title": "..."}, ...],
     "overall_duration": "9 months",
     "signatory": ["Mr. Jarmo Suominen", "Senior Vice President", ...],
     "client": "ADNOC Onshore", "reference_list_pages": 24}
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field

HEADER_LIMIT = 60          # points from the top: "Technical Proposal Q-…", "Confidential"
FOOTER_LIMIT = 770         # points from the top: company footer lines
FORBIDDEN = ('supplied material', 'in this draft', 'open points', 'tender applicability', '[insert')
ENCLOSURE = '[enclosed document]'   # a merged-line marker for a page picture, never printed text
RULES = ('packages', 'empty_headings', 'overall_duration', 'reference_list', 'forbidden_text', 'letter',
         'not_applicable_basis')


@dataclass
class Line:
    page: int                # 1-based
    y: float
    x: float
    text: str
    size: float
    bold: bool
    heading: bool
    level: int | None = None


@dataclass
class Page:
    number: int
    text: str
    generated: bool
    lines: list = field(default_factory=list)
    enclosure: bool = False  # carries a page picture of an enclosed document


def _norm(text):
    return re.sub(r'[^0-9a-z]+', '', str(text or '').casefold())


def _is_heading_style(span):
    colour = span['color']
    red, green, blue = colour >> 16 & 255, colour >> 8 & 255, colour & 255
    return bool(span['flags'] & 16) and blue >= 200 and red <= 120 and green <= 120


def _level(text, size):
    number = re.match(r'^\s*(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s', text)
    if number:
        return number.group(1).count('.') + 1
    return 1 if size >= 14 else 2 if size >= 13 else 3


def read_pdf(path):
    """[Page] with the generated pages' body lines (header and footer furniture removed)."""
    import pymupdf

    pages = []
    with pymupdf.open(str(path)) as document:
        for index, pdf_page in enumerate(document, 1):
            raw = []
            for block in pdf_page.get_text('dict')['blocks']:
                for line in block.get('lines', []):
                    spans = [span for span in line['spans'] if span['text'].strip()]
                    if spans:
                        raw.append((line['bbox'][1], line['bbox'][0], spans))
            raw.sort(key=lambda item: (round(item[0]), item[1]))
            text = pdf_page.get_text()
            top = ' '.join(''.join(s['text'] for s in spans) for y, _, spans in raw if y < HEADER_LIMIT)
            generated = bool(re.search(r'technical proposal', top, re.I))
            area = pdf_page.rect.width * pdf_page.rect.height
            enclosure = any((i['bbox'][2] - i['bbox'][0]) * (i['bbox'][3] - i['bbox'][1]) > 0.25 * area
                            for i in pdf_page.get_image_info())
            page = Page(index, text, generated, enclosure=enclosure)
            if generated:
                for y, x, spans in raw:
                    if y < HEADER_LIMIT or y > FOOTER_LIMIT:
                        continue
                    content = ' '.join(''.join(s['text'] for s in spans).split())
                    first = spans[0]
                    heading = all(_is_heading_style(span) for span in spans)
                    # A numbered heading's number can be set in another font size: the line's size is its largest.
                    size = max(span['size'] for span in spans) if heading else first['size']
                    page.lines.append(Line(index, y, x, content, size, bool(first['flags'] & 16), heading,
                                           _level(content, size) if heading else None))
            pages.append(page)
    return pages


def _merged_lines(pages):
    """Generated-page lines in reading order; a heading wrapped onto two lines is one heading.

    None marks a boundary: a divider page, an enclosed document or a page without the header.
    """
    out = []
    for page in pages:
        if not page.generated:
            if out and out[-1] is not None:
                out.append(None)
            continue
        for line in page.lines:
            previous = out[-1] if out else None
            if (line.heading and previous is not None and previous.heading and previous.page == line.page
                    # a numbered heading ("26 Title", "27.a Title") starts anew; "2023, 2024 and 2025" continues
                    and not re.match(r'^\s*\d+(?:\.\w{1,3})*\.?\s+[A-Za-z]', line.text)
                    and abs(previous.size - line.size) < 0.5
                    and line.y - previous.y < previous.size * 2.2):
                previous.text = f'{previous.text} {line.text}'
                previous.y = line.y          # a third wrapped line is measured from the second
                continue
            out.append(Line(**line.__dict__))
        if page.enclosure and out and out[-1] is not None and out[-1].text != ENCLOSURE:
            # the enclosed document is the content under the heading above it
            out.append(Line(page.number, FOOTER_LIMIT, 0, ENCLOSURE, 0, False, False))
    return out


def _failure(rule, message, pages=()):
    return {'rule': rule, 'message': message, 'pages': sorted(set(pages))}


# --- rules ----------------------------------------------------------------------------------

def check_empty_headings(lines):
    failures = []
    for index, line in enumerate(lines):
        if line is None or not line.heading or re.search(r'table of contents', line.text, re.I):
            continue
        following = next((other for other in lines[index + 1:] if other is None or other.text.strip()), None)
        if following is None or (following.heading and following.level <= line.level):
            failures.append(_failure('empty_headings', f'"{line.text[:90]}" has no text under it.', [line.page]))
    return failures


def _region(lines, start_pattern, *, contents=False):
    """Text of the first heading matching `start_pattern` (not a contents entry) up to the next
    heading of the same or a higher level, with the pages it covers."""
    for index, line in enumerate(lines):
        if line is None or not line.heading or not re.search(start_pattern, line.text, re.I):
            continue
        texts, pages = [line.text], {line.page}
        for other in lines[index + 1:]:
            if other is None or (other.heading and other.level <= line.level):
                break
            texts.append(other.text)
            pages.add(other.page)
        return ' '.join(texts), pages
    return '', set()


def check_packages(lines, packages, *, require_codes=False):
    failures = []
    if not packages:
        return failures
    regions = {'Introduction': _region(lines, r'^\s*\d*\s*INTRODUCTION\b'),
               'Section 4 (Scope of Services)': _region(lines, r'^\s*\d*\s*SCOPE OF SERVICES\b'),
               'Appendix II (List of Deliverables)': _region(lines, r'LIST OF DELIVERABLES')}
    for label, (text, pages) in regions.items():
        if not text:
            failures.append(_failure('packages', f'{label} was not found.'))
            continue
        body = _norm(text)
        missing = []
        for package in packages:
            title = _norm(package['title'])
            needle = f"{package['number']}{title}" if label == 'Introduction' else f"scope{package['number']}{title}"
            if require_codes:
                needle += _norm(package.get('code') or '')
            if needle not in body:
                missing.append(f"{package['number']} {package.get('code', '')} {package['title'][:60]}".strip())
        if missing:
            failures.append(_failure('packages', f'{label}: missing or renumbered: ' + '; '.join(missing), pages))
        if require_codes and label != 'Introduction':
            numbers = [int(value) for value in re.findall(r'\bSCOPE\s+(\d+)\s*:', text, re.I)]
            if sorted(numbers) != sorted(package['number'] for package in packages):
                failures.append(_failure('packages', f'{label}: package headings do not match the tender count.', pages))
    return failures


_OVERALL = re.compile(r'\b(?:overall|total)\b[^.]{0,80}\bduration\b|\bduration\b[^.]{0,40}\b(?:for all|of all)\b|'
                      r'\bcompletion of the work within\b|\bwithin the overall duration\b|\bplanned duration\b', re.I)
_MONTHS = re.compile(r'(\d+(?:\.\d+)?)\s*months?\b', re.I)


def check_overall_duration(pages, expected):
    failures, found = [], []
    want = _MONTHS.search(expected or '')
    for page in pages:
        if not page.generated:
            continue
        text = ' '.join(line.text for line in page.lines)
        for sentence in re.split(r'(?<=[.!?])\s+', text):
            if not _OVERALL.search(sentence):
                continue
            for value in _MONTHS.findall(sentence):
                found.append((page.number, value))
                if want and float(value) != float(want.group(1)):
                    failures.append(_failure('overall_duration', f'States {value} months as the overall duration; '
                                                                 f'the governing value is {expected}: "{sentence[:140]}"',
                                             [page.number]))
    if want and not any(float(value) == float(want.group(1)) for _, value in found):
        failures.append(_failure('overall_duration', f'The overall duration ({expected}) is not stated.'))
    return failures


def check_reference_list(pages, expected_total=24):
    pages_with_list = [page for page in pages if re.search(r'MIDDLE EAST REFERENCE LIST', page.text)]
    if not pages_with_list:
        return [_failure('reference_list', 'The Middle East reference list was not found.')]
    failures, numbers = [], []
    for page in pages_with_list:
        footers = re.findall(r'(?m)^\s*(\d{1,3})\s*\((\d{1,3})\)\s*$', page.text)
        if not footers:
            failures.append(_failure('reference_list', 'Page has no "n (total)" footer.', [page.number]))
            continue
        number, total = map(int, footers[-1])
        numbers.append(number)
        if total != expected_total:
            failures.append(_failure('reference_list', f'Footer reads "{number} ({total})", expected "n ({expected_total})".',
                                     [page.number]))
    if numbers != list(range(1, expected_total + 1)):
        failures.append(_failure('reference_list', f'Footers run {numbers[:3]}…{numbers[-3:]}, expected 1 to '
                                                   f'{expected_total} once, in order.', [p.number for p in pages_with_list]))
    last = pages_with_list[-1].number
    following = pages[last] if last < len(pages) else None
    if following is None or not re.search(r'THANK YOU', following.text, re.I):
        failures.append(_failure('reference_list', '"THANK YOU!" does not follow the reference list.', [last]))
    return failures


def check_forbidden_text(pages):
    failures = []
    for phrase in FORBIDDEN:
        hits = [page.number for page in pages if phrase in ' '.join(page.text.split()).casefold()]
        if hits:
            failures.append(_failure('forbidden_text', f'"{phrase}" is printed.', hits))
    return failures


_LABEL = re.compile(r'^[A-Z][A-Za-z. /]{1,30}:$')
_GENERIC = {'adnoc', 'onshore', 'abu', 'dhabi', 'united', 'arab', 'emirates', 'uae', 'po', 'box', 'company',
            'the', 'of', 'for', 'and', 'p', 'o', 'national', 'oil', 'group'}


def check_letter(pages, signatory=(), client=''):
    letter = next((page for page in pages if page.generated and re.search(r'\bDear\b', page.text)
                   and re.search(r'\bTo:', page.text)), None)
    if letter is None:
        return [_failure('letter', 'The covering letter was not found.')]
    failures = []
    to = next((line for line in letter.lines if line.text in ('To:', 'To')), None)
    value = ''
    if to is not None:
        # The next entry of the label column ("Your Ref. No.", with or without a colon) ends the value.
        below = [line.y for line in letter.lines if line.y > to.y + 1 and abs(line.x - to.x) < 20]
        limit = min(below) if below else to.y + 40
        value = ' '.join(line.text for line in letter.lines
                         if to.y - 2 <= line.y < limit - 1 and line.x > to.x + 20)
    words = [w for w in re.findall(r'[A-Za-z][A-Za-z.\'-]+', value)
             if _norm(w) not in _GENERIC and _norm(w) not in {_norm(c) for c in client.split()}]
    if '[insert' in value.casefold() or len(words) < 2:
        failures.append(_failure('letter', f'The "To:" line has no named addressee ("{value[:80]}").', [letter.number]))
    closing = next((page for page in pages if re.search(r'\bYours (?:sincerely|faithfully)\b', page.text)), None)
    if closing is not None:
        after = closing.text[re.search(r'\bYours (?:sincerely|faithfully)\b', closing.text).end():]
        if signatory:
            missing = [line for line in signatory if _norm(line) not in _norm(after)]
            if missing:
                failures.append(_failure('letter', 'The signature block is split across pages: ' + '; '.join(missing)
                                         + ' not on the closing page.', [closing.number, closing.number + 1]))
        else:
            following = pages[closing.number] if closing.number < len(pages) else None
            if following is not None and following.generated and 0 < len(following.lines) <= 3:
                failures.append(_failure('letter', 'The signature block runs onto the next page.',
                                         [closing.number, following.number]))
    return failures


_NA = re.compile(r'\bnot applicable\b|\bN/A\b', re.I)
# The term named in quotes ("record it as “Not Applicable”") is not a statement that something does not apply.
_NA_QUOTED = re.compile(r'["“‘\']\s*(?:not applicable|N/A)\s*["”’\']', re.I)
_BASIS = re.compile(r'\bbasis\b|\bbecause\b|\bsince\b|\bapplies only\b|\bonly (?:for|if|where|to|when)\b|'
                    r'\bmarks?\b|\bper (?:the )?(?:RFT|tender)\b|\bas (?:stated|set out|required) in\b|\bdoes not apply\b', re.I)


def check_not_applicable(pages):
    failures = []
    for page in pages:
        if not page.generated:
            continue
        text = ' '.join(line.text for line in page.lines)
        sentences = re.split(r'(?<=[.!?])\s+', text)
        for index, sentence in enumerate(sentences):
            # The basis may follow at once: "Not applicable. Basis: …".
            context = sentence + ' ' + (sentences[index + 1] if index + 1 < len(sentences) else '')
            if _NA.search(_NA_QUOTED.sub(' ', sentence)) and not _BASIS.search(context):
                failures.append(_failure('not_applicable_basis', f'"Not applicable" without its basis: "{sentence[:140]}"',
                                         [page.number]))
    return failures


def check_pdf(path, expect=None):
    """{'passed', 'rules': {rule: 'pass'|'fail'}, 'failures': [...], 'insert_fields_only': bool}."""
    expect = expect or {}
    pages = read_pdf(path)
    lines = _merged_lines(pages)
    failures = (check_packages(lines, expect.get('packages'), require_codes=bool(expect.get('require_package_codes')))
                + check_empty_headings(lines)
                + check_overall_duration(pages, expect.get('overall_duration'))
                + (check_reference_list(pages, int(expect.get('reference_list_pages') or 24))
                   if expect.get('reference_list', True) else [])
                + check_forbidden_text(pages)
                + check_letter(pages, expect.get('signatory') or (), expect.get('client') or '')
                + check_not_applicable(pages))
    rules = {rule: 'fail' if any(f['rule'] == rule for f in failures) else 'pass' for rule in RULES}
    reviewer_only = all(f['rule'] == 'forbidden_text' and '[insert' in f['message'] or
                        f['rule'] == 'letter' and '[insert' in f['message'].casefold() for f in failures)
    return {'passed': not failures, 'pages': len(pages), 'rules': rules, 'failures': failures,
            'insert_fields_only': bool(failures) and reviewer_only}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description='Acceptance check of a technical proposal PDF.')
    parser.add_argument('pdf')
    parser.add_argument('--expect', help='JSON file with packages, overall_duration, signatory, client')
    args = parser.parse_args(argv)
    expect = json.loads(open(args.expect, encoding='utf-8').read()) if args.expect else {}
    result = check_pdf(args.pdf, expect)
    print(format_report(result))
    return 0 if result['passed'] else 1


def format_report(result):
    lines = [f"Acceptance: {'PASSED' if result['passed'] else 'FAILED'} ({result['pages']} pages)"]
    for rule, outcome in result['rules'].items():
        lines.append(f'  {outcome.upper():4} {rule}')
        for failure in result['failures']:
            if failure['rule'] == rule:
                where = f" [pages {', '.join(map(str, failure['pages']))}]" if failure['pages'] else ''
                lines.append(f"       - {failure['message']}{where}")
    if result.get('insert_fields_only'):
        lines.append('  Only "[Insert …]" fields waiting for a reviewer remain.')
    return '\n'.join(lines)


if __name__ == '__main__':
    sys.exit(main())
