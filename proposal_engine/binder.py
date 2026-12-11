"""Client PDF binder: generated TOC/dividers + rendered components in standard order."""
from __future__ import annotations

from pathlib import Path
import re

from .build_info import pdf_keywords
from .docxkit import build_frontmatter


def bind_authored_master(plan, config, converter, master_path, out_pdf, findings):
    """Render the editable Word master and replace its annex locator pages with evidence."""
    import pymupdf

    from .master import SEGMENT_TAG, authored_segments, build_authored_master

    segments = list(authored_segments(plan))
    external = {index: converter.to_pdf(row['path']) for index, (_, _, row) in enumerate(segments)
                if row and row['ext'] != 'docx'}
    lengths = {}
    for index, path in external.items():
        with pymupdf.open(str(path)) as source:
            lengths[index] = len(source)

    wanted = {}
    for attempt in range(3):
        stage_findings = []
        build_authored_master(plan, config, master_path, stage_findings, toc_pages=wanted)
        with pymupdf.open(str(converter.to_pdf(master_path))) as source:
            anchors = _master_anchors(source, SEGMENT_TAG, len(segments))
            starts = {}
            for index, (entry, _, _) in enumerate(segments):
                starts.setdefault(entry['key'], 1 + anchors[index][0] + sum(
                    length - 1 for annex, length in lengths.items() if annex < index))
            actual = {entry['number']: starts[entry['key']] for entry in plan if entry['toc']}
            if wanted != actual:
                wanted = actual
                continue
            page_map = _assemble_master_pdf(source, anchors, segments, external, plan, starts, config, out_pdf)
            _clear_master_anchors(master_path, SEGMENT_TAG)
            findings.extend(stage_findings)
            _validate_master_toc(out_pdf, page_map, plan, wanted, findings)
            return page_map
    raise ValueError('The Word master pagination did not settle after recalculating the final contents pages.')


def _clear_master_anchors(path, tag):
    from docx import Document

    master = Document(path)
    for paragraph in master.paragraphs:
        if re.fullmatch(tag + r'\d{5}', paragraph.text):
            paragraph.runs[0].text = ''  # retain the line height used for pagination
    master.save(path)


def _master_anchors(pdf, tag, count):
    anchors = {}
    for index, page in enumerate(pdf):
        for word in page.get_text('words'):
            match = re.fullmatch(tag + r'(\d{5})', word[4])
            if match:
                key = int(match[1])
                if key in anchors:
                    raise ValueError('The Word master contains a duplicate assembly anchor.')
                anchors[key] = index, word[:4]
    if (set(anchors) != set(range(count)) or anchors[0][0] != 0
            or any(anchors[i][0] >= anchors[i + 1][0] for i in range(count - 1))):
        raise ValueError(f'The Word master must start each section on its own page ({len(anchors)}/{count} anchors found).')
    return anchors


def _assemble_master_pdf(source, anchors, segments, external, plan, starts, config, out_pdf):
    import pymupdf

    pages = []
    with pymupdf.open() as binder:
        for index, (entry, component, row) in enumerate(segments):
            first, rect = anchors[index]
            stop = anchors[index + 1][0] if index + 1 < len(segments) else len(source)
            if index in external:
                if stop - first != 1:
                    raise ValueError(f"The annex locator for {row['name']} must occupy one page.")
                with pymupdf.open(str(external[index])) as annex:
                    binder.insert_pdf(annex)
                    count = len(annex)
            else:
                page = source[first]
                page.add_redact_annot(pymupdf.Rect(rect), fill=False, cross_out=False)
                page.apply_redactions(images=0, graphics=0, text=0)
                binder.insert_pdf(source, from_page=first, to_page=stop - 1)
                count = stop - first
            start = len(pages)
            pages.extend({'page': start + offset + 1, 'section': entry['key'], 'component': component,
                          'source': row['rel'] if row else 'generated', 'source_page': offset + 1,
                          'experience_evidence': bool(row and row.get('experience_evidence')),
                          'editable': index not in external} for offset in range(count))
        outline, previous = [], 0
        for entry in plan:
            if entry['key'] in starts:
                level = min(entry['depth'], previous + 1)
                outline.append([level, entry['label'], starts[entry['key']]])
                previous = level
        binder.set_toc(outline)
        binder.set_metadata({'title': config['_title'], 'creator': 'proposal_engine', 'producer': 'proposal_engine',
                             'keywords': pdf_keywords(config.get('_build_identity'))})
        binder.save(str(out_pdf), garbage=4, deflate=True)
    return pages


def _validate_master_toc(pdf_path, page_map, plan, page_refs, findings):
    import pymupdf

    with pymupdf.open(str(pdf_path)) as pdf:
        contents = ' '.join(' '.join(pdf[item['page'] - 1].get_text().split())
                            for item in page_map if item['component'] == 'generated:toc')
        for entry in plan:
            if not entry['toc']:
                continue
            number, title = entry['number'], ' '.join(entry['title'].split())
            expected = page_refs[number]
            pattern = rf'(?<![\d.]){re.escape(number)}\s*{re.escape(title)}[\s.]+{expected}(?!\d)'
            if not re.search(pattern, contents, re.I):
                findings.append(('ERROR', 'TOC_PAGE_REFERENCE_UNVERIFIED',
                                 f'{entry["label"]}: expected a contents reference to page {expected}.'))


def _slice(count, spec):
    if not spec:
        return list(range(count))
    start, _, stop = str(spec).partition(':')
    return list(range(count))[slice(int(start) if start else None, int(stop) if stop else None)]


def build_binder(plan, config, converter, work_dir, out_pdf, findings, *, archived_frontmatter=False):
    import pymupdf

    work_dir = Path(work_dir)
    toc_entries = [(entry['number'], entry['title'] if entry.get('exact_title') else entry['title'].upper())
                   for entry in plan if entry['toc'] and not entry['subdivider'] and entry['number']
                   and (entry.get('exact_title') or entry['depth'] <= 2)]
    divider_entries = [entry for entry in plan if entry['divider'] or entry['subdivider']]
    labels = [entry['label'] for entry in divider_entries]
    exact_titles = any(entry.get('exact_title') for entry in plan)
    front_pdf = None
    if not archived_frontmatter:
        front_docx = build_frontmatter(config['templates']['divider'], toc_entries, labels,
                                       work_dir / 'frontmatter.docx', exact_case=exact_titles)
        front_pdf = pymupdf.open(str(converter.to_pdf(front_docx, update_fields=True)))
        if front_pdf.page_count != 1 + len(labels) and not exact_titles:
            findings.append(('ERROR', 'FRONTMATTER_LAYOUT',
                             f'Generated TOC/dividers rendered {front_pdf.page_count} pages; expected {1 + len(labels)} '
                             '(each divider must be exactly one page)'))
    toc_count = max(1, front_pdf.page_count - len(labels)) if front_pdf is not None else 0
    divider_page = {entry['key']: index + toc_count for index, entry in enumerate(divider_entries)}
    if front_pdf is not None and exact_titles:
        for entry in divider_entries:
            index = divider_page[entry['key']]
            if (index >= front_pdf.page_count or ' '.join(entry['label'].split()).casefold()
                    not in ' '.join(front_pdf[index].get_text().split()).casefold()):
                findings.append(('ERROR', 'FRONTMATTER_LAYOUT', f"Could not verify the divider for {entry['label']}"))

    binder = pymupdf.open()
    page_map, outline = [], []

    def add(document, pages, section, component, source, source_pages=None):
        start = binder.page_count
        for page in pages:
            binder.insert_pdf(document, from_page=page, to_page=page)
        for offset, page in enumerate(pages):
            page_map.append({'page': start + offset + 1, 'section': section, 'component': component,
                             'source': source, 'source_page': (source_pages or pages)[offset] + 1})
        return start + 1

    for entry in plan:
        level = min(entry['depth'], 3)
        first_page = None
        if front_pdf is not None and entry['generated'] == 'toc':
            first_page = add(front_pdf, list(range(toc_count)), entry['key'], 'generated:toc', 'generated')
        if front_pdf is not None and entry['key'] in divider_page:
            page = divider_page[entry['key']]
            if page < front_pdf.page_count:
                first_page = add(front_pdf, [page], entry['key'], 'generated:divider', 'generated')
        for component in entry['components']:
            for row in component['files']:
                try:
                    rendered = converter.to_pdf(row['path'])
                    document = pymupdf.open(str(rendered))
                except Exception as error:
                    findings.append(('ERROR', 'RENDER_FAILED', f"{row['rel']}: {error}"))
                    continue
                pages = _slice(document.page_count, component['pages'])
                if row['ext'] != 'pdf' and not component['pages']:
                    dropped = _trailing_blank_pages(document)
                    if dropped:
                        pages = pages[:len(pages) - dropped]
                        findings.append(('INFO', 'BLANK_PAGE_DROPPED',
                                         f"{row['rel']}: {dropped} trailing page(s) with letterhead only removed"))
                if not pages:
                    document.close()
                    severity = 'ERROR' if component.get('reference_pages') else 'WARN'
                    findings.append((severity, 'EMPTY_SLICE', f"{row['rel']}: page range {component['pages']} selects no pages"))
                    continue
                start = add(document, pages, entry['key'], component['key'], row['rel'])
                document.close()
                first_page = first_page or start
                expected = component.get('reference_pages')
                if expected is not None and [start, start + len(pages) - 1] != expected:
                    findings.append(('ERROR', 'REFERENCE_RANGE_MISMATCH',
                                     f"{entry['label']} / {component['key']}: expected binder pages {expected}"))
                component.setdefault('binder_pages', []).append((start, start + len(pages) - 1, row['rel']))
        if first_page:
            outline.append([level, entry['label'], first_page])
    # Bookmark levels must not skip (e.g. a level-3 entry directly after level 1).
    previous = 0
    for item in outline:
        item[0] = min(item[0], previous + 1)
        previous = item[0]
    if front_pdf is not None:
        front_pdf.close()
    controlled_draft = config.get('_controlled_evidence_draft')
    if controlled_draft and binder.page_count:
        # Mark the generated cover once. Never overprint the immutable annex pages.
        cover = binder[0]
        if 'CONTROLLED INTERNAL DRAFT' not in ' '.join(cover.get_text().split()).upper():
            cover.insert_text((32, 26), 'CONTROLLED INTERNAL DRAFT', fontsize=11, fontname='hebo',
                              color=(0.54, 0.10, 0.11), overlay=True)
    stamped = None if archived_frontmatter or controlled_draft else apply_stamp(
        binder, page_map, plan, config.get('templates', {}).get('stamp'))
    if stamped is not None:
        findings.append(('INFO', 'COMPANY_STAMP', f'Company stamp applied to {stamped} pages'))
    binder.set_toc(outline)
    binder.set_metadata({'title': config.get('_title', 'Technical Proposal'), 'creator': 'proposal_engine',
                         'producer': 'proposal_engine', 'keywords': pdf_keywords(config.get('_build_identity'))})
    # garbage=4 merges identical streams: LibreOffice repeats slide images per page (327 MB → 20 MB, lossless).
    binder.save(str(out_pdf), garbage=4, deflate=True)
    return page_map


def _trailing_blank_pages(document):
    """Count trailing pages that hold only letterhead (boilerplate text, page number, and no
    more images than the document's least-illustrated page) — Word reflow artefacts."""
    import re

    from .compare import BOILERPLATE

    if document.page_count < 2:
        return 0
    from collections import Counter

    texts = [[l.strip() for l in page.get_text().splitlines() if l.strip()] for page in document]
    # Running headers/footers: lines present on at least 80% of the document's pages.
    seen = Counter(line for lines in texts for line in set(lines))
    running = {line for line, hits in seen.items() if hits >= 0.8 * document.page_count}
    baseline_images = min(len(page.get_images()) for page in document)
    count = 0
    for index in range(document.page_count - 1, 0, -1):
        page = document[index]
        body = [l for l in texts[index] if l not in running and not BOILERPLATE.search(l)
                and not re.fullmatch(r'(page\s*)?\d+\s*(\(\d+\)|of\s*\d+)?', l, re.I)]
        if body or len(page.get_images()) > baseline_images or len(page.get_drawings()) > 20:
            break
        count += 1
    return count


def apply_stamp(binder, page_map, plan, stamp):
    """Overlay the company stamp on every page except excluded sections and pages that already
    carry the same stamp image."""
    import pymupdf

    if not stamp or not Path(stamp['image']).exists():
        return None
    data = Path(stamp['image']).read_bytes()
    pixmap = pymupdf.Pixmap(data)
    digest = pixmap.digest
    ratio = pixmap.height / pixmap.width
    excluded = set(stamp.get('exclude_sections') or [])
    parents = {entry['key']: entry['parent'] for entry in plan}
    xref, count = 0, 0
    for item in page_map:
        key = item['section']
        chain = {key}
        while parents.get(key):
            key = parents[key]
            chain.add(key)
        if chain & excluded and not item['component'].startswith('generated:'):
            continue
        page = binder[item['page'] - 1]
        if any(info.get('digest') == digest for info in page.get_image_info(hashes=True)):
            continue
        if item['component'].startswith('generated:'):
            spot = stamp['generated']
            rect = pymupdf.Rect(spot['x'], spot['y'], spot['x'] + spot['width'], spot['y'] + spot['width'] * ratio)
        else:
            spot = stamp['components']
            width, margin = spot['width'], spot.get('margin', 0)
            box = page.rect
            rect = pymupdf.Rect(box.x1 - margin - width, box.y1 - margin - width * ratio, box.x1 - margin, box.y1 - margin)
            # Map through page rotation so the stamp lands bottom-right as displayed.
            rect = rect * page.derotation_matrix if page.rotation else rect
        xref = page.insert_image(rect, stream=data if not xref else None, xref=xref, overlay=True)
        count += 1
    return count
