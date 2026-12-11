"""Tender figures for the execution methodology (DEC-TP-001, Thomas specification gap 4).

Finds the images, diagrams, plot plans, layouts and drawing sheets the COMPANY supplied in the
tender PDFs, so the methodology can show them as they were issued (never recreated or
modified). A figure is kept only when the tender itself labels it (a caption or drawing title
such as "Figure 3", "Plot Plan", "P&ID", "Location Map") or when the file is a drawing sheet;
logos, page decorations and unlabelled pictures are skipped. Nothing is generated.

Figures are identified by (page, image hash) so a later render re-extracts exactly the same
image from the same tender file; no image is stored with the proposal version.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

CAPTION = re.compile(
    r'\b(?:fig(?:ure)?\.?\s*\d+[a-z]?|plot\s*plan|(?:general\s+)?layout|location\s*(?:map|plan)|site\s+(?:map|plan|location)|'
    r'key\s*plan|p\s*&\s*id|pfd|process\s+flow(?:\s+diagram)?|block\s+(?:flow\s+)?diagram|flow\s+diagram|'
    r'schematic|sketch|single\s+line(?:\s+diagram)?|general\s+arrangement|isometric|photo(?:graph)?|'
    r'tie[\s-]*in|piping\s+plan|architecture)\b', re.I)
DRAWING_FILE = re.compile(r'(?:\bdrg|\bdwg|drawing|layout|plot\s*plan|location|\bp&id|\bpfd|sketch|schematic|'
                          r'\bga\b|isometric|\bmap\b)', re.I)
MIN_PIXELS = (300, 200)
MIN_PAGE_SHARE = 0.08        # an image must cover 8% of the page; smaller ones are logos/icons
MAX_REPEAT_PAGES = 2         # an image on more pages than this is a header/footer decoration
MAX_PAGES = 120
MAX_CAPTION = 160
MAX_DRAWING_PAGES = 2
CAPTION_DISTANCE = 90        # points between an image and its caption text


def _caption_near(page, rect):
    """The caption text next to an image: the nearest text block below, else above."""
    below, above = [], []
    for x0, y0, x1, y1, text, *_ in page.get_text('blocks'):
        text = ' '.join(str(text).split())
        if not text or x1 < rect.x0 - 40 or x0 > rect.x1 + 40:
            continue
        if 0 <= y0 - rect.y1 <= CAPTION_DISTANCE:
            below.append((y0 - rect.y1, text))
        elif 0 <= rect.y0 - y1 <= CAPTION_DISTANCE:
            above.append((rect.y0 - y1, text))
    for candidates in (sorted(below), sorted(above)):
        for _, text in candidates:
            if _is_caption(text):
                return text
    return ''


def _is_caption(text):
    """A label, not body text: starts with a figure/drawing label and is short."""
    match = CAPTION.search(text)
    return bool(match and match.start() <= 40 and len(text) <= MAX_CAPTION and text[:1].isalnum()
                and not text[:1].islower())


def _drawing_title(page, rel):
    """Title of a drawing sheet: a labelled text line, else the file name."""
    for line in page.get_text('text').splitlines():
        line = ' '.join(line.split())
        if 6 <= len(line) <= MAX_CAPTION and _is_caption(line):
            return line
    return re.sub(r'[_]+', ' ', Path(rel).stem)[:MAX_CAPTION]


def extract_figures(path, rel=None, *, limit=8, images=True):
    """Figures of one tender PDF: [{'id', 'kind', 'page', 'xref', 'sha', 'caption', 'source', 'width', 'height'}].

    kind 'image' is an embedded picture; kind 'page' is a whole drawing sheet (a file whose
    name says it is a drawing, layout, plot plan, P&ID, ...). `images=False` skips embedded
    pictures (for reference standards, whose figures illustrate the standard, not the project).
    """
    import pymupdf as fitz

    rel = rel or Path(path).name
    figures, seen = [], set()
    with fitz.open(str(path)) as document:
        if document.is_encrypted:
            return []
        pages = min(document.page_count, MAX_PAGES)
        usage = {}
        for number in range(pages if images else 0):
            for info in document[number].get_images(full=True):
                usage.setdefault(info[0], set()).add(number)
        for number in range(pages if images else 0):
            page = document[number]
            area = max(1.0, page.rect.width * page.rect.height)
            for info in page.get_images(full=True):
                xref, width, height = info[0], info[2], info[3]
                if width < MIN_PIXELS[0] or height < MIN_PIXELS[1] or len(usage.get(xref, ())) > MAX_REPEAT_PAGES:
                    continue
                rects = page.get_image_rects(xref)
                if not rects or (rects[0].width * rects[0].height) / area < MIN_PAGE_SHARE:
                    continue
                caption = _caption_near(page, rects[0])
                if not caption:
                    continue   # unlabelled pictures are not assumed to be technical figures
                data = document.extract_image(xref).get('image') or b''
                sha = hashlib.sha256(data).hexdigest()[:16]
                if sha in seen:
                    continue
                seen.add(sha)
                figures.append({'kind': 'image', 'page': number + 1, 'xref': xref, 'sha': sha, 'caption': caption,
                                'width': width, 'height': height})
        if DRAWING_FILE.search(Path(rel).name):
            for number in range(min(pages, MAX_DRAWING_PAGES)):
                page = document[number]
                if len(page.get_text('words')) > 400:
                    continue   # a text page, not a drawing sheet
                sha = hashlib.sha256(f'{rel}|page|{number}|{page.rect}'.encode()).hexdigest()[:16]
                figures.append({'kind': 'page', 'page': number + 1, 'xref': 0, 'sha': sha,
                                'caption': _drawing_title(page, rel), 'width': int(page.rect.width),
                                'height': int(page.rect.height)})
    for figure in figures:
        figure['source'] = rel
        figure['id'] = 'FIG-' + hashlib.sha256(f"{rel}|{figure['kind']}|{figure['page']}|{figure['sha']}".encode()
                                               ).hexdigest()[:12].upper()
    return figures[:limit]


def select_figures(candidates, *, authority=None, limit=12, per_package=3):
    """Choose the figures for the proposal from all tender files' candidates.

    The same picture issued twice (an RFT and a bulletin copy) is kept once, from the document
    with the highest authority (`authority(figure) -> sort key`, smaller first). Captioned
    figures of the scope documents come before drawing sheets; each package keeps at most
    `per_package` figures.
    """
    authority = authority or (lambda figure: 0)
    best = {}
    for figure in candidates:
        key = (figure['sha'], figure['kind']) if figure['kind'] == 'image' else (figure['source'], figure['page'])
        caption_key = ' '.join(figure['caption'].casefold().split()) if figure['kind'] == 'image' else None
        same = best.get(key) or next((f for f in best.values() if caption_key and f['kind'] == 'image'
                                      and ' '.join(f['caption'].casefold().split()) == caption_key
                                      and package_code(f['source']) == package_code(figure['source'])), None)
        if same is None or authority(figure) < authority(same):
            if same is not None:
                best = {k: v for k, v in best.items() if v is not same}
            best[key] = figure
    ordered = sorted(best.values(), key=lambda f: (f['kind'] != 'image', authority(f), f['source'], f['page']))
    chosen, per = [], {}
    for figure in ordered:
        package = package_code(figure['source'])
        if per.get(package, 0) >= per_package:
            continue
        per[package] = per.get(package, 0) + 1
        chosen.append(figure)
        if len(chosen) >= limit:
            break
    return chosen


def render_figure(path, figure, target, *, dpi=150):
    """Write the figure as PNG exactly as issued; returns the path or None if it changed."""
    import pymupdf as fitz

    with fitz.open(str(path)) as document:
        if figure['page'] > document.page_count:
            return None
        if figure['kind'] == 'image':
            data = document.extract_image(figure['xref']).get('image') or b''
            if hashlib.sha256(data).hexdigest()[:16] != figure['sha']:
                return None   # the tender file is not the one the figure was taken from
            pixmap = fitz.Pixmap(document, figure['xref'])
            if pixmap.n - pixmap.alpha >= 4:   # CMYK
                pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
            if pixmap.alpha:
                pixmap = fitz.Pixmap(pixmap, 0)
        else:
            pixmap = document[figure['page'] - 1].get_pixmap(dpi=dpi)
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        pixmap.save(str(target))
    return Path(target)


SOW_CODE = re.compile(r'(?:^|/)\d{1,2}\s*\.\s*SOW\s*[-–]\s*(P\d{4,6}[A-Z]?)\s*/', re.I)
# ADNOC project documents are numbered from the project code ("P14460B-30-99-93-0601-...").
FILE_CODE = re.compile(r'^(P\d{5})[A-Z]?[-_ ]', re.I)
PRIMARY_NAME = re.compile(r'request for tender|\brft\b|scope of work|\bsow\b|terms of reference|\btor\b|'
                          r'bulletin|addend|-0601\b', re.I)


def package_code(source):
    """The scope package (project code) a tender file belongs to, or ''."""
    source = str(source or '').replace('\\', '/')
    match = SOW_CODE.search(source)
    if match:
        return match.group(1).upper()
    match = FILE_CODE.match(source.rsplit('/', 1)[-1])
    return match.group(1).upper() if match else ''


def scan_images(source):
    """Whether embedded pictures of a tender file are project figures.

    The RFT, SOW/TOR and bulletin documents, and the main files of a SOW folder, illustrate
    the project; attachments such as company standards illustrate the standard.
    """
    source = str(source or '').replace('\\', '/')
    name = source.rsplit('/', 1)[-1]
    in_package = bool(SOW_CODE.search(source)) and 'attachment' not in source.casefold().split(name)[0]
    return bool(PRIMARY_NAME.search(name) or in_package)


def place_figures(blocks, figures, packages, *, scope_heading='SCOPE OF SERVICES',
                  fallback_heading='ENGINEERING EXECUTION'):
    """Insert figure blocks into a drafted section and number them in document order.

    A figure from a scope package's SOW folder goes at the end of that package's text in the
    scope part; other figures go at the end of the engineering execution part. Returns
    (blocks, placed figures).
    """
    # Figures are keyed to the package itself (its code, or the file it came from for a stand-alone
    # TOR), and each "SCOPE n: TITLE" heading is matched back to its package by title, so a package
    # left out of the list cannot shift every later figure into the wrong scope.
    def _name(path):
        return str(path or '').replace('\\', '/').rsplit('/', 1)[-1].casefold()

    by_code, by_file, by_title = {}, {}, {}
    for number, package in enumerate(packages, 1):
        key = str(package.get('key') or '').upper() or f'#{number}'
        by_code.setdefault(key, key)
        by_title.setdefault(' '.join(str(package.get('title') or '').upper().split()), key)
        for item in package.get('items') or []:
            by_file.setdefault(_name(item.get('source_path') or item.get('source')), key)
    order = [str(package.get('key') or '').upper() or f'#{number}' for number, package in enumerate(packages, 1)]
    headings = sum(1 for block in blocks if block.get('type') == 'heading'
                   and re.match(r'^SCOPE\s+\d+\s*:', str(block.get('text') or '')))
    if headings != len(order):
        order = []   # positions only identify packages when every package has its heading

    def _heading_package(text, number):
        title = ' '.join(text.upper().split())
        if title in by_title:
            return by_title[title]
        named = [key for key in by_code if re.search(rf'\b{re.escape(key)}\b', title)]
        if len(named) == 1:
            return named[0]
        return order[number - 1] if 0 < number <= len(order) else None
    targets = {}
    for figure in figures:
        key = by_code.get(package_code(figure['source'])) or by_file.get(_name(figure['source']))
        targets.setdefault(key, []).append(figure)
    out, part, package, placed = [], '', None, []

    def flush(key):
        for figure in targets.pop(key, []):
            block = {'type': 'figure', 'figure_id': figure['id'], 'caption': figure['caption'],
                     'source': figure['source'], 'page': figure['page'], 'figure_kind': figure['kind'],
                     'citations': [figure['id']]}
            if figure.get('file_id'):
                block['file_id'] = figure['file_id']   # the stored PNG (rendered as issued)
            out.append(block)
            placed.append(figure)

    for block in blocks:
        kind, text = block.get('type'), str(block.get('text') or '')
        starts_package = kind == 'heading' and part.startswith(scope_heading) and re.match(r'^SCOPE\s+(\d+)\s*:', text)
        if kind == 'part' or starts_package:
            if part.startswith(scope_heading) and package is not None:
                flush(package)
            if kind == 'part' and part.startswith(fallback_heading):
                flush(None)
        if kind == 'part':
            part, package = text.upper(), None
        elif starts_package:
            package = _heading_package(text[starts_package.end():], int(starts_package.group(1)))
        out.append(block)
    if part.startswith(scope_heading) and package is not None:
        flush(package)
    if part.startswith(fallback_heading) or None in targets:
        flush(None)
    for leftover in list(targets):
        flush(leftover)
    number = 0
    for block in out:
        if block.get('type') == 'figure':
            number += 1
            # The tender's own number goes ("Figure 5.4:", "Fig 1.2.1", "Figure 1-1:"); the proposal numbers its figures.
            caption = re.sub(r'^\s*fig(?:ure)?\.?\s*\d+(?:[.\-]\d+)*[a-z]?\s*[:.\-–]?\s*', '', block['caption'], flags=re.I)
            block['number'] = number
            block['text'] = f'Figure {number}: {caption}'
    return out, placed
