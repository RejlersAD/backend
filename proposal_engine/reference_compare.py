"""Compare a generated proposal with an approved reference (Word and rendered PDF).

`compare_documents(generated_docx, reference_docx)` splits both files into items at their divider
frames (the covering letter is the text between the cover section and the contents) and reports,
per item: text missing compared with the reference, extra text, a different order, tables whose
rows, columns or cells differ, "Upload the …" pages and "[Insert …]" fields that differ, and
paragraphs whose formatting (style, paragraph and run properties) differs.

`compare_renders(generated_pdf, reference_pdf, out_dir)` pairs the pages of both PDFs by their
text, writes side-by-side sheets of every page, and checks each generated page for the running
header and footer, fonts the reference page does not use, overlapping lines, text outside the page
or its margins, and pages that are pictures of text (screenshots) rather than text.

Neither function changes either file. A check is never relaxed to make a document match.
"""
from __future__ import annotations

import collections
import difflib
import re
from pathlib import Path

from docx import Document
from lxml import etree

from .rich_blocks import w

INSERT = re.compile(r'\[Insert[^\]]*\]')
UPLOAD = re.compile(r'^Upload the (.+)$')
NOISE_ATTRS = re.compile(r'\s+(?:w14|wp14|w15|w16\w*):\w+="[^"]*"|\s+w:rsid\w*="[^"]*"')


def _text(element):
    return ' '.join(''.join(t.text or '' for t in element.iter(w('t'))).split())


def _is_frame(element):
    return element.tag == w('tbl') and len(list(element.iter(w('drawing')))) == 2


def _props(element, tag):
    found = element.find(w(tag)) if element is not None else None
    if found is None:
        return ''
    xml = etree.tostring(found, encoding='unicode')
    xml = re.sub(r'\s+xmlns:\w+="[^"]+"', '', xml)
    xml = NOISE_ATTRS.sub('', xml)
    return re.sub(r'<w:(?:rsid\w*|lastRenderedPageBreak)[^>]*/>', '', xml)


def _paragraph_format(p):
    runs = tuple(_props(r, 'rPr') for r in p.iter(w('r')) if ''.join(t.text or '' for t in r.iter(w('t'))).strip())
    ppr = re.sub(r'<w:sectPr.*?</w:sectPr>', '', _props(p, 'pPr'), flags=re.S)
    return ppr, tuple(dict.fromkeys(runs))


def _tables(elements):
    for element in elements:
        if element.tag == w('tbl'):
            rows = []
            for tr in element.findall(w('tr')):
                rows.append([_text(tc) for tc in tr.findall(w('tc'))])
            yield rows


def _paragraphs(elements):
    for element in elements:
        for p in ([element] if element.tag == w('p') else element.iter(w('p'))):
            yield p


def split_items(path):
    """[(item title, [body elements])] in document order."""
    document = Document(path)
    elements = [e for e in document.element.body if e.tag != w('sectPr')]
    cover_end = next((i for i, e in enumerate(elements) if e.find(f'{w("pPr")}/{w("sectPr")}') is not None), -1)
    frames = [i for i, e in enumerate(elements) if _is_frame(e) and i > cover_end]
    items = [('Cover', elements[:cover_end + 1])]
    if frames:
        items.append(('Covering Letter', elements[cover_end + 1:frames[0]]))
        for position, index in enumerate(frames):
            stop = frames[position + 1] if position + 1 < len(frames) else len(elements)
            rows = elements[index].findall(w('tr'))
            title = _text(rows[1]) if len(rows) > 1 else _text(elements[index])
            title = 'Contents' if position == 0 and title.upper().startswith('TABLE OF CONTENTS') else title
            # The contents frame holds its entries; every other frame is the divider before its item.
            items.append((title, [elements[index]] if title == 'Contents' else elements[index + 1:stop]))
    return items


def _item_facts(elements):
    lines = [_text(p) for p in _paragraphs(elements)]
    lines = [line for line in lines if line]
    return {
        'lines': lines,
        'tables': list(_tables(elements)),
        'uploads': [m[1] for line in lines if (m := UPLOAD.match(line))],
        'inserts': [field for line in lines for field in INSERT.findall(line)],
        'formats': [(_text(p), _paragraph_format(p)) for p in _paragraphs(elements) if _text(p)],
    }


def _multiset_diff(a, b):
    ca, cb = collections.Counter(a), collections.Counter(b)
    return list((ca - cb).elements()), list((cb - ca).elements())


def _table_diff(generated, reference):
    out = []
    if len(generated) != len(reference):
        out.append(f'{len(generated)} tables, reference has {len(reference)}')
    for index, (g, r) in enumerate(zip(generated, reference), 1):
        if len(g) != len(r):
            out.append(f'table {index}: {len(g)} rows, reference has {len(r)}')
        for row, (gr, rr) in enumerate(zip(g, r), 1):
            if len(gr) != len(rr):
                out.append(f'table {index} row {row}: {len(gr)} cells, reference has {len(rr)}')
            elif gr != rr:
                cells = [c for c, (x, y) in enumerate(zip(gr, rr), 1) if x != y]
                out.append(f'table {index} row {row}: cell(s) {cells} differ')
    return out


def compare_documents(generated, reference):
    """{'items': [{title, status, missing_text, extra_text, order, tables, uploads_missing,
    uploads_extra, inserts_missing, inserts_extra, format_differences}], 'order', 'summary'}."""
    gen_items, ref_items = split_items(generated), split_items(reference)
    gen_titles = [t for t, _ in gen_items]
    ref_titles = [t for t, _ in ref_items]
    by_title = collections.defaultdict(list)
    for title, elements in gen_items:
        by_title[title].append(elements)
    report = []
    for title, elements in ref_items:
        if title == 'Cover':
            by_title.pop('Cover', None)
            continue   # the cover is the layout template filled with proposal values: checked by rendering
        candidates = by_title.get(title)
        if not candidates:
            report.append({'title': title, 'status': 'missing item'})
            continue
        ref, gen = _item_facts(elements), _item_facts(candidates.pop(0))
        missing, extra = _multiset_diff(ref['lines'], gen['lines'])
        uploads_missing, uploads_extra = _multiset_diff(ref['uploads'], gen['uploads'])
        inserts_missing, inserts_extra = _multiset_diff(ref['inserts'], gen['inserts'])
        tables = _table_diff(gen['tables'], ref['tables'])
        order = not missing and not extra and ref['lines'] != gen['lines']
        pool, format_differences = collections.Counter(ref['formats']), []
        for text, fmt in gen['formats']:
            if pool[(text, fmt)] > 0:
                pool[(text, fmt)] -= 1
            else:
                format_differences.append(text[:80])
        entry = {'title': title, 'missing_text': missing, 'extra_text': extra, 'order_differs': order,
                 'tables': tables, 'uploads_missing': uploads_missing, 'uploads_extra': uploads_extra,
                 'inserts_missing': inserts_missing, 'inserts_extra': inserts_extra,
                 'format_differences': format_differences[:50], 'format_difference_count': len(format_differences),
                 'uploads': len(gen['uploads']), 'inserts': len(gen['inserts'])}
        entry['status'] = 'match' if not any(entry[k] for k in (
            'missing_text', 'extra_text', 'order_differs', 'tables', 'uploads_missing', 'uploads_extra',
            'inserts_missing', 'inserts_extra', 'format_differences')) else 'differs'
        report.append(entry)
    extra_items = [t for t, rest in by_title.items() for _ in rest]
    for title in extra_items:
        report.append({'title': title, 'status': 'extra item'})
    all_gen = [u for _, e in gen_items for u in _item_facts(e)['uploads']]
    all_ref = [u for _, e in ref_items for u in _item_facts(e)['uploads']]
    all_gen_ins = [i for _, e in gen_items for i in _item_facts(e)['inserts']]
    all_ref_ins = [i for _, e in ref_items for i in _item_facts(e)['inserts']]
    summary = {
        'items': len(ref_items) - 1, 'matching': sum(1 for e in report if e['status'] == 'match'),
        'order_matches': [t for t in gen_titles if t in ref_titles] == [t for t in ref_titles if t in gen_titles],
        'distinct_uploads': len(set(all_gen)), 'reference_distinct_uploads': len(set(all_ref)),
        'ceo_signatures': all_gen_ins.count('[Insert CEO signature]'),
        'reference_ceo_signatures': all_ref_ins.count('[Insert CEO signature]'),
        'insert_fields': len(all_gen_ins), 'reference_insert_fields': len(all_ref_ins),
    }
    return {'items': report, 'summary': summary}


# --- rendered pages -------------------------------------------------------------------------

def _page_signature(page):
    """The page's body text: running header, footer and page numbers left out, so pages pair by
    their content even when one document has an extra page before them."""
    height = page.rect.height
    body = [''.join(span['text'] for span in line['spans'])
            for block in page.get_text('dict')['blocks'] for line in block.get('lines', [])
            if height * 0.1 < line['bbox'][1] and line['bbox'][3] < height * 0.9]
    return ' '.join(' '.join(body).split())


def pair_pages(generated, reference):
    """[(generated page index or None, reference page index or None)] aligned by page text."""
    a = [_page_signature(p)[:400] for p in generated]
    b = [_page_signature(p)[:400] for p in reference]
    pairs = []
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal' or (tag == 'replace' and i2 - i1 == j2 - j1):
            pairs.extend(zip(range(i1, i2), range(j1, j2)))
        else:
            gi, rj = list(range(i1, i2)), list(range(j1, j2))
            for k in range(max(len(gi), len(rj))):
                pairs.append((gi[k] if k < len(gi) else None, rj[k] if k < len(rj) else None))
    return pairs


def _lines(page):
    out = []
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            text = ''.join(span['text'] for span in line['spans']).strip()
            if text:
                out.append((line['bbox'], text, {span['font'] for span in line['spans']}))
    return out


def _overlaps(lines):
    hits = []
    for i, (a, ta, _) in enumerate(lines):
        for b, tb, _ in lines[i + 1:]:
            x = min(a[2], b[2]) - max(a[0], b[0])
            y = min(a[3], b[3]) - max(a[1], b[1])
            if x > 2 and y > 2 and min(a[3] - a[1], b[3] - b[1]) > 0 and y / min(a[3] - a[1], b[3] - b[1]) > 0.5:
                hits.append(f'"{ta[:30]}" / "{tb[:30]}"')
    return hits


def check_page(page, number, reference_page=None, quote_ref='', header_text='Technical Proposal',
               footer_text='Page', cover=False):
    """Defects of one generated page."""
    defects = []
    rect = page.rect
    lines = _lines(page)
    text = page.get_text()
    if not cover:
        top = ' '.join(t for b, t, _ in lines if b[3] < rect.height * 0.12)
        bottom = ' '.join(t for b, t, _ in lines if b[1] > rect.height * 0.88)
        if header_text not in top or (quote_ref and quote_ref not in top):
            defects.append('header missing')
        if not re.search(rf'{re.escape(footer_text)}\s*{number}\b', bottom):
            defects.append('footer or page number missing')
    for bbox, line, _ in lines:
        if bbox[0] < -1 or bbox[1] < -1 or bbox[2] > rect.width + 1 or bbox[3] > rect.height + 1:
            defects.append(f'text outside the page: "{line[:40]}"')
    overlaps = _overlaps(lines)
    if overlaps:
        defects.append(f'overlapping lines: {", ".join(overlaps[:3])}')
    if reference_page is not None:
        fonts = {f for _, _, fs in lines for f in fs}
        ref_fonts = {f for _, _, fs in _lines(reference_page) for f in fs}
        strange = sorted(f for f in fonts - ref_fonts if not any(_font_family(f) == _font_family(r) for r in ref_fonts))
        if strange:
            defects.append(f'fonts not on the reference page: {strange}')
    area = sum((i['bbox'][2] - i['bbox'][0]) * (i['bbox'][3] - i['bbox'][1]) for i in page.get_image_info())
    words = len(text.split())
    if not cover and area > 0.4 * rect.width * rect.height and words < 60:
        defects.append('page is mostly a picture (screenshot or scan)')
    return defects


def _font_family(name):
    name = name.split('+')[-1]
    return re.split(r'[-,]', name)[0].replace('MT', '').replace('PS', '').casefold()


def compare_renders(generated_pdf, reference_pdf, out_dir, quote_ref='', dpi=40, allowed_pictures=()):
    """Side-by-side sheets of every page pair and the page checks. `allowed_pictures` lists
    generated page numbers whose pictures are uploaded scans (not screenshots)."""
    import pymupdf

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    report = []
    with pymupdf.open(str(generated_pdf)) as gen, pymupdf.open(str(reference_pdf)) as ref:
        pairs = pair_pages(gen, ref)
        for gi, ri in pairs:
            entry = {'generated': gi + 1 if gi is not None else None, 'reference': ri + 1 if ri is not None else None}
            if gi is not None:
                is_cover = gi == 0
                defects = check_page(gen[gi], gi + 1, ref[ri] if ri is not None else None, quote_ref, cover=is_cover)
                if gi + 1 in allowed_pictures:
                    defects = [d for d in defects if not d.startswith('page is mostly a picture')]
                entry['defects'] = defects
            if gi is not None and ri is not None:
                a = gen[gi].get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
                b = ref[ri].get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
                if (a.width, a.height) == (b.width, b.height):
                    sa, sb = a.samples, b.samples
                    changed = sum(1 for x, y in zip(sa, sb) if abs(x - y) > 48)
                    entry['pixel_difference'] = round(100 * changed / len(sa), 2)
                entry['text_equal'] = _page_signature(gen[gi]) == _page_signature(ref[ri])
            sheet = _sheet(gen[gi] if gi is not None else None, ref[ri] if ri is not None else None, dpi)
            sheet.save(str(out / f"pair_{entry['generated'] or 0:03d}_{entry['reference'] or 0:03d}.png"))
            report.append(entry)
        counts = {'generated_pages': len(gen), 'reference_pages': len(ref)}
    return {'pages': report, **counts}


def _sheet(left, right, dpi):
    import pymupdf

    def pix(page):
        return page.get_pixmap(dpi=dpi) if page is not None else None

    a, b = pix(left), pix(right)
    width = (a.width if a else b.width) + (b.width if b else a.width) + 8
    height = max(a.height if a else 0, b.height if b else 0)
    sheet = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
    sheet.clear_with(180)
    if a:
        a.set_origin(0, 0)
        sheet.copy(a, a.irect)
    if b:
        b.set_origin((a.width if a else b.width) + 8, 0)
        sheet.copy(b, b.irect)
    return sheet

