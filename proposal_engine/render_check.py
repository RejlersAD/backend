"""Checks of the delivered Word file and PDF: what a reader would see as a formatting defect.

Used twice: `submission_document` corrects what it can (a heading left alone at the foot of a page)
before the draft is shown, and `rules_check` lists what is left on the review screen. Everything is
measured from the two files and the stored blocks; no AI, no client rules.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path

WORD = re.compile(r'[^\W_]+')
FIELD = re.compile(r'\{\{[^}]*\}\}|\[Insert[^\]]*\]')
BLANK_SHARE = 0.45     # a page whose text ends above this share of its text area, while the section goes on
MISSING_WORDS = 0      # words of a section that may be lost or broken before it is reported


def words(text):
    return [word.casefold() for word in WORD.findall(unicodedata.normalize('NFKC', str(text or '')))]


def _key(text):
    return ' '.join(words(text))


def _lines(page):
    """[(top, bottom, x0, x1, text)] of the page's horizontal text, top to bottom."""
    out = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines') or []:
            text = ''.join(span['text'] for span in line['spans']).strip()
            if text and abs(line['dir'][1]) < 0.1:
                x0, y0, x1, y1 = line['bbox']
                out.append((y0, y1, x0, x1, text))
    return sorted(out)


def _furniture(pages):
    """The header and footer lines: the same words (numbers aside) on most pages."""
    counts = Counter()
    for lines in pages:
        counts.update({re.sub(r'\d+', '#', _key(line[4])) for line in lines})
    return {key for key, count in counts.items() if count >= max(3, len(pages) * 0.6)}


def headings_of(document):
    """Texts of the heading paragraphs of the Word file, in order."""
    from docx.oxml.ns import qn

    out = []
    for paragraph in document.element.body.iter(qn('w:p')):
        style = paragraph.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        if style is not None and str(style.get(qn('w:val')) or '').startswith('Heading'):
            text = _key(''.join(node.text or '' for node in paragraph.iter(qn('w:t'))))
            if text:
                out.append(text)
    return out


def measure(pdf_path, headings=()):
    """{'orphans': [(page, heading)], 'blank': [page], 'short': [(page, share)], 'outside': [...],
    'overlap': [...]} of the PDF."""
    import pymupdf

    headings = set(headings)
    result = {'orphans': [], 'blank': [], 'short': [], 'outside': [], 'overlap': []}
    with pymupdf.open(str(pdf_path)) as pdf:
        pages = [_lines(page) for page in pdf]
        furniture = _furniture(pages)
        bodies = [[line for line in lines if re.sub(r'\d+', '#', _key(line[4])) not in furniture] for lines in pages]
        pictures = [[tuple(item['bbox']) for item in page.get_image_info()
                     if item['bbox'][3] - item['bbox'][1] > page.rect.height * 0.15] for page in pdf]
        # the text area: where body text starts and ends on the document's own pages
        top = min((lines[0][0] for lines in bodies[1:] if lines), default=0)
        foot = max((lines[-1][1] for lines in bodies[1:] if lines), default=0)
        for number, (page, lines, images) in enumerate(zip(pdf, bodies, pictures), 1):
            if not lines and not images:
                result['blank'].append(number)
                continue
            for y0, y1, x0, x1, text in pages[number - 1]:
                if x0 < -2 or y0 < -2 or x1 > page.rect.width + 2 or y1 > page.rect.height + 2:
                    result['outside'].append((number, text))
            for index, (y0, y1, x0, x1, text) in enumerate(lines):
                for b0, b1, c0, c1, other in lines[index + 1:index + 12]:
                    if b0 >= y1:
                        break
                    if (min(y1, b1) - max(y0, b0) > 0.55 * min(y1 - y0, b1 - b0)
                            and min(x1, c1) - max(x0, c0) > 0.3 * min(x1 - x0, c1 - c0) and min(x1, c1) - max(x0, c0) > 6):
                        result['overlap'].append((number, f'{text[:40]} / {other[:40]}'))
            if number == len(pages) or images or not lines:
                continue
            last = [line for line in lines if line[1] > lines[-1][0]]   # the last printed line (may be in parts)
            after = bodies[number]
            if after and len(lines) > 1 and _key(' '.join(line[4] for line in sorted(last, key=lambda l: l[2]))) in headings:
                result['orphans'].append((number, ' '.join(line[4] for line in last)))
            waiting = any(line[4].startswith('Upload ') for line in lines)   # a page kept for a missing document
            if page.rect.width < page.rect.height and foot > top and not waiting:
                result['short'].append((number, (lines[-1][1] - top) / (foot - top)))
    return result


TEMPLATES = Path(__file__).resolve().parent / 'templates'


@lru_cache(maxsize=1)
def template_grids():
    """The column grids of the approved company templates' own tables (the letter's address table, ...):
    a table printed as the template draws it is the approved layout, not a defect (§2, §14)."""
    from docx import Document
    from docx.oxml.ns import qn

    grids = set()
    for path in sorted(TEMPLATES.rglob('*.docx')):
        try:
            body = Document(str(path)).element.body
        except Exception:   # an unreadable template is reported by the build, not here
            continue
        for table in body.iter(qn('w:tbl')):
            grids.add(tuple(int(col.get(qn('w:w')) or 0) for col in table.findall(f"{qn('w:tblGrid')}/{qn('w:gridCol')}")))
    return frozenset(grids)


def table_problems(document):
    """Tables of the Word file that cannot print cleanly: wider than their page, or a column too narrow
    for a word in it. A table with the grid of an approved template table is the template's layout."""
    from docx.oxml.ns import qn

    from .table_layout import longest_word

    body = document.element.body
    problems, waiting, number = [], [], 0

    def usable(section):
        size, margin = section.find(qn('w:pgSz')), section.find(qn('w:pgMar'))
        return int(size.get(qn('w:w'))) - int(margin.get(qn('w:left'))) - int(margin.get(qn('w:right')))

    def close(section):
        for index, table, width in waiting:
            if width > usable(section) + 300:
                problems.append(f'table {index} is wider than its page')
        waiting.clear()

    for element in body:
        if element.tag == qn('w:tbl'):
            if element.find(f".//{qn('w:drawing')}") is not None:
                continue   # a page frame (contents, divider), not a table of text
            number += 1
            grid = [int(col.get(qn('w:w')) or 0) for col in element.findall(f"{qn('w:tblGrid')}/{qn('w:gridCol')}")]
            if tuple(grid) not in template_grids():
                waiting.append((number, element, sum(grid)))
            for row in element.findall(qn('w:tr')):
                column, narrow = 0, None
                for cell in row.findall(qn('w:tc')):
                    span = cell.find(f"{qn('w:tcPr')}/{qn('w:gridSpan')}")
                    count = int(span.get(qn('w:val'))) if span is not None else 1
                    upright = cell.find(f"{qn('w:tcPr')}/{qn('w:textDirection')}") is not None
                    text = ' '.join(''.join(n.text or '' for n in p.iter(qn('w:t'))) for p in cell.iter(qn('w:p')))
                    if grid and not upright and longest_word(text) * 0.7 > sum(grid[column:column + count]):
                        narrow = text
                    column += count
                if narrow is not None:
                    problems.append(f'table {number}: a column is too narrow for "{narrow[:40]}"')
                    break
        section = element if element.tag == qn('w:sectPr') else element.find(f"{qn('w:pPr')}/{qn('w:sectPr')}")
        if section is not None:
            close(section)
    return problems


def _wanted(blocks):
    """The words the section should print: its stored text without the drafting notes, file names and
    approval marks the printer leaves out on purpose (client_content), so they are not "missing"."""
    from .client_content import _without_drafting_notes

    texts = []
    for block in blocks or []:
        if block.get('type') in ('upload', 'figure', 'placeholder') or block.get('internal_only'):
            continue
        texts.append(block.get('text'))
        texts += [item for item in block.get('items') or []]
        if block.get('header') is not False or block.get('cell_layout'):
            texts += list(block.get('columns') or [])
        previous = set()
        for row in block.get('rows') or []:
            # A merged cell read back from a template table repeats in the next row; it prints once.
            texts += [cell for cell in row if not (str(cell).strip() and str(cell) in previous)]
            previous = {str(cell) for cell in row if str(cell).strip()}
    printed = (_without_drafting_notes(str(text or ''))[0] for text in texts)
    return Counter(word for text in printed for word in words(FIELD.sub(' ', text)))


def missing_text(pdf_path, sections):
    """[(section title, [words])]: stored text that does not appear on the section's own pages: cut
    off, or broken in the middle of a word by a narrow column."""
    import pymupdf

    out = []
    with pymupdf.open(str(pdf_path)) as pdf:
        pages = [Counter(words(page.get_text())) for page in pdf]
        joined = [re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', page.get_text())).casefold() for page in pdf]
        for section in sections:
            span = section.get('pages')
            if not span or section.get('attachments') or section.get('kind') in ('cover', 'toc', 'divider'):
                continue
            first, last = span[0] - 1, min(len(pages), span[1] + 1)   # its last lines may share the next page
            have = sum(pages[first:last], Counter())
            lost = _wanted(section.get('blocks')) - have
            text = ''.join(joined[first:last])
            broken = [word for word in lost if len(word) > 3 and word in text]
            gone = [word for word in lost if len(word) > 3 and word not in text]
            if len(gone) > MISSING_WORDS or len(broken) > MISSING_WORDS:
                out.append((str(section.get('title') or section.get('key')), gone, broken))
    return out


def check(pdf_path, docx_path, sections):
    """The defects of the delivered files, as review-screen lines."""
    from docx import Document

    items, headings = [], []
    if docx_path and Path(docx_path).is_file():
        document = Document(str(docx_path))
        headings = headings_of(document)
        items += table_problems(document)
    found = measure(pdf_path, headings)
    items += [f'page {page}: heading "{text[:60]}" stands alone at the foot of the page' for page, text in found['orphans']]
    items += [f'page {page} is blank' for page in found['blank']]
    items += [f'page {page}: text runs off the page ("{text[:40]}")' for page, text in found['outside']]
    items += [f'page {page}: text overlaps ({text})' for page, text in found['overlap']]
    starts = {section['pages'][0] for section in sections if section.get('pages')}
    for page, share in found['short']:
        inside = any(section.get('pages') and section['pages'][0] <= page < section['pages'][1]
                     and section.get('kind') in ('authored', 'evidence') and not section.get('attachments')
                     for section in sections)
        if inside and page + 1 not in starts and page not in starts and share < BLANK_SHARE:
            items.append(f'page {page}: more than half of the page is empty')
    for title, gone, broken in missing_text(pdf_path, sections):
        if len(gone) > MISSING_WORDS:
            items.append(f'{title}: {len(gone)} word(s) of its text are not printed ({", ".join(gone[:5])})')
        if len(broken) > MISSING_WORDS:
            items.append(f'{title}: {len(broken)} word(s) are broken by a narrow column ({", ".join(broken[:5])})')
    return list(dict.fromkeys(items))
