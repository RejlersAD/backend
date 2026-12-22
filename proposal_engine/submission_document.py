"""Submission layout: the whole technical proposal as one editable Word document, and its PDF
converted from that same Word document.

Used for submission-order tenders (`config['submission_form']`, e.g. a client's "Tenderer Data
Requirement" list). ADNOC outlines keep the binder in `binder.py`.

Three inputs stay separate:
  * the Rejlers layout (`templates.submission_layout`): styles, page setup, header and footer, the
    cover, the contents frame, the item divider and the "Upload the …" page, as prototypes marked
    `{{prototype:name}}`, with `{{token}}` fields for proposal values. The same for every client;
    a build stops when the file differs from its approved digest;
  * tender data: the sections, their order, numbers and titles (the reviewed RFT reading);
  * approved text: each section's blocks (`rich_blocks`), stored on the proposal version and
    edited by reviewers.

The contents page numbers are the pages where each item starts in the converted PDF: the document
is composed with invisible page anchors, converted, measured and composed again until the numbers
settle, then composed without anchors and converted once more; that PDF is the deliverable.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn
from lxml import etree

from .rich_blocks import (FIGURE, LANDSCAPE_WIDTH, TABLE_GAP, W_NS, _space_before, block_elements, element_blocks,
                          fill_blocks, is_rich, paragraph_element, plain_to_rich, upload_titles as _upload_titles, w)

ANCHOR = 'RADAIPG'
TOKEN = re.compile(r'\{\{(\w+)\}\}')
PROTOTYPE = re.compile(r'\{\{prototype:(\w+)\}\}')
INSERT_FIELD = re.compile(r'\[Insert[^\]]*\]')
PROTOTYPES = ('contents', 'divider', 'upload')
EMU_PER_TWIP = 635
IMAGE_DPI = 150
# Characters per contents line (the title column, from the title tab to the page-number column);
# lines one contents frame holds.
TOC_CHARS, TOC_LINES = 68, 32
TOC_TRAIL = re.compile(r'[\s.…]*…[\s.…]*$|\s*\.{2,}\s*$')   # a title's own trailing "…" before the dot leader
ENCLOSED = '__enclosed__'   # an assigned document that names no "Upload the …" page, enclosed after the text
ENCLOSED_INLINE = '__enclosed__inline:'   # tailored: enclosed directly under a heading-only section
SECTION_UPLOAD = '__section__'


def field_settings(config):
    """The fields the build fills itself (config `submission_fields`): the signatory's signature
    (every build, from the stored signature), the company stamp and the signing date (only when
    the proposal is finalized), and the client-form phrases that are open fields too."""
    settings = config.get('submission_fields') or {}
    phrases = [p for p in settings.get('open_phrases') or [] if isinstance(p, str) and p.strip()]
    pattern = re.compile('|'.join([INSERT_FIELD.pattern] + [re.escape(p) for p in phrases]))
    return {'signature': settings.get('signature'), 'stamp': settings.get('stamp'),
            'issue_date': settings.get('issue_date'), 'signature_cm': float(settings.get('signature_cm') or 3.6),
            'stamp_cm': float(settings.get('stamp_cm') or 2.8), 'pattern': pattern}


def build_fills(config, facts):
    """(text fills, picture fields, field pictures) for this build (user, 17 Dec 2026): the signature
    and company stamp stored in RADAI in every build, never another document's; a date field the
    tender leaves open takes the proposal's date: the generation date of a draft, the issue date of
    a finalized version. A field without a stored value stays open."""
    settings = field_settings(config)
    texts, field_pictures = {}, {}
    if 'signature_image' in facts or 'stamp_image' in facts:   # the build's signature and stamp switch
        for name, height in (('signature', SIGNATURE_BOX_HEIGHT), ('stamp', None)):
            if settings[name]:
                width = settings[f'{name}_cm']
                field_pictures[settings[name]] = (signing_box(facts.get(f'{name}_image'), width, height or width),
                                                  width)
    if settings['issue_date'] and facts.get('date'):
        texts[settings['issue_date']] = facts['date']
    return texts, tuple(field_pictures), field_pictures


SIGNATURE_BOX_HEIGHT = 1.6   # cm; the stamp's box is square


def signing_box(image, width_cm, height_cm):
    """A signing place as one fixed box (RADAI_PROPOSAL_RULES section 10): the stored picture fitted
    and centred in it when the switch is ON, a transparent box of the same size when it is OFF or
    nothing is stored. Either way the page keeps the same layout and prints no instruction."""
    import tempfile

    from PIL import Image

    size = (int(width_cm * 100), int(height_cm * 100))   # 1 px per 0.1 mm
    source = Path(image) if image else None
    target = (source.with_name(f'{source.stem}-box-{size[0]}x{size[1]}.png') if source
              else Path(tempfile.gettempdir()) / f'radai-signing-blank-{size[0]}x{size[1]}.png')
    if target.exists():
        return str(target)
    canvas = Image.new('RGBA', size, (255, 255, 255, 0))
    if source:
        with Image.open(source) as picture:
            picture = picture.convert('RGBA')
            picture.thumbnail(size, Image.LANCZOS)
            canvas.paste(picture, ((size[0] - picture.width) // 2, (size[1] - picture.height) // 2), picture)
    canvas.save(target)
    return str(target)


def signing_places(config, sections, generated=None, extra=None):
    """{document title: stored text} of every section, for `signing_findings`."""
    places = {}
    for section in config['sections']:
        key = section['key']
        text = json.dumps([(sections.get(key) or {}).get('blocks'), (generated or {}).get(key)])
        title = f"{section.get('number') or ''} {section['title']}".strip()
        places[title] = places.get(title, '') + text + (extra or {}).get(key, '')
    return places


def signing_findings(config, facts, places):
    """Signature and company stamp findings of one render, for the review screen only. `places`:
    {document title: its stored text}; the text keeps its signing places whatever the switch.
    The documents that want a signature or stamp are always listed. With the switch OFF their
    spaces stay empty; with it ON a signature or stamp not stored in RADAI is flagged (its space
    stays empty, nothing is ever substituted)."""
    settings = field_settings(config)
    wanted = {}
    for title, text in places.items():
        kinds = [label for name, label in (('signature', 'signature'), ('stamp', 'company stamp'))
                 if settings[name] and settings[name] in (text or '')]
        if kinds:
            wanted[title] = kinds
    if not wanted:
        return []
    listed = '; '.join(f"{title} ({' and '.join(kinds)})" for title, kinds in wanted.items())
    findings = [('WARN', 'SIGNING_REQUIRED', f'Documents to be signed or stamped: {listed}.')]
    kinds = {kind for value in wanted.values() for kind in value}
    if facts.get('signing_off'):
        findings.append(('WARN', 'SIGNING_OFF', 'The signature and stamp switch is OFF: the signing spaces are '
                                                'left empty for signing by hand.'))
        return findings
    if 'signature' in kinds and not facts.get('signature_image'):
        findings.append(('ERROR', 'SIGNATURE_NOT_STORED',
                         f"No signature is stored in RADAI for {config['company'].get('signatory') or 'the signatory'}: "
                         f"the signature spaces are empty; store it or switch OFF; blocks publication."))
    if 'company stamp' in kinds and not facts.get('stamp_image'):
        findings.append(('ERROR', 'STAMP_NOT_STORED',
                         'No company stamp is stored in RADAI: the stamp spaces are empty; store it or switch OFF; '
                         'blocks publication.'))
    return findings


class SubmissionLayoutError(ValueError):
    pass


def _text(element):
    return ''.join(t.text or '' for t in element.iter(w('t')))


def _norm(value):
    return ' '.join(str(value or '').casefold().split())


def _is_frame(element):
    """A Rejlers frame (contents or divider): a table holding the two banner pictures."""
    return element.tag == w('tbl') and len(list(element.iter(w('drawing')))) == 2


# --- template derivation (run once, by an administrator, when the layout is approved) --------

def derive_layout_template(reference, out, replacements):
    """Build the layout template from an approved proposal: its styles, page setup, header,
    footer and media, the cover, the first contents frame, the first item divider and the first
    "Upload the …" page as prototypes; every other body element is removed. `replacements`
    [(text, token)] turn the proposal's values into `{{token}}` fields (longest first). Returns the
    template's remaining text, for the administrator to confirm no proposal text is left."""
    document = Document(reference)
    body = document.element.body
    elements = [e for e in body if e.tag != w('sectPr')]
    cover_end = next(i for i, e in enumerate(elements) if e.find(f'{w("pPr")}/{w("sectPr")}') is not None)
    frames = [i for i, e in enumerate(elements) if _is_frame(e) and i > cover_end]
    if len(frames) < 2:
        raise SubmissionLayoutError('The reference needs a contents frame and at least one item divider.')
    upload = next((i for i, e in enumerate(elements) if e.tag == w('p') and _text(e).startswith('Upload the ')), None)
    if upload is None:
        raise SubmissionLayoutError('The reference needs an "Upload the …" page.')

    def marker(name):
        p = etree.SubElement(body, w('p'))
        etree.SubElement(etree.SubElement(p, w('r')), w('t')).text = '{{prototype:%s}}' % name
        return p

    keep = elements[:cover_end + 1]
    contents = [copy.deepcopy(e) for e in elements[frames[0] - 1:frames[0] + 2]]
    divider = [copy.deepcopy(e) for e in elements[frames[1] - 1:frames[1] + 2]]
    upload_page = [copy.deepcopy(elements[upload - 1]), copy.deepcopy(elements[upload])]
    sect = body.find(w('sectPr'))
    for element in list(body):
        if element is not sect and element not in keep:
            body.remove(element)
    for name, group in (('contents', contents), ('divider', divider), ('upload', upload_page)):
        sect.addprevious(marker(name))
        for element in group:
            sect.addprevious(element)
    sect.addprevious(marker('end'))

    # Contents: the title paragraph and one numbered entry (number, title, page) as the row model.
    frame = contents[1]
    cell = frame.findall(w('tr'))[1].find(w('tc'))
    entries = [p for p in cell.findall(w('p')) if p.find(f'{w("pPr")}/{w("tabs")}') is not None]
    model = next(p for p in entries if len(p.findall(w('r'))) >= 3 and _text(p.findall(w('r'))[0]).strip())
    for p in entries:
        if p is not model:
            cell.remove(p)
    texts = model.findall(f'{w("r")}/{w("t")}')
    texts[0].text, texts[1].text, texts[2].text = '{{toc_number}}', '{{toc_title}}', '{{toc_page}}'
    title = next(p for p in divider[1].findall(w('tr'))[1].iter(w('p')) if _text(p).strip())
    _set_single_text(title, '{{divider_title}}')
    heading, line = upload_page
    _set_single_text(heading, '{{upload_heading}}')
    _set_single_text(line, 'Upload the {{upload_document}}')

    parts = [document.element] + [rel.target_part.element for rel in document.part.rels.values()
                                  if rel.reltype in (RT.HEADER, RT.FOOTER)]
    ordered = sorted(replacements, key=lambda pair: -len(pair[0]))
    for root in parts:
        for node in root.iter(w('t')):
            for old, new in ordered:
                if old and node.text and old in node.text:
                    node.text = node.text.replace(old, new)
    core = document.core_properties
    core.title = core.subject = core.keywords = core.comments = core.category = ''
    document.save(out)
    return '\n'.join(_text(root) for root in parts)


def _set_single_text(paragraph, text):
    runs = paragraph.findall(f'.//{w("r")}')
    for run in runs[1:]:
        run.getparent().remove(run)
    for node in runs[0].findall(w('t'))[1:]:
        runs[0].remove(node)
    for node in runs[0]:
        if etree.QName(node).localname in ('tab', 'br', 'lastRenderedPageBreak'):
            runs[0].remove(node)
    node = runs[0].find(w('t'))
    if node is None:
        node = etree.SubElement(runs[0], w('t'))
    node.text = text


# --- composing ------------------------------------------------------------------------------

def _fill(root, values):
    for node in root.iter(w('t')):
        if node.text and '{{' in node.text:
            node.text = TOKEN.sub(lambda m: str(values.get(m[1], m[0])), node.text)


def _prototypes(body):
    found, current = {}, None
    for element in list(body):
        if element.tag == w('p') and (match := PROTOTYPE.fullmatch(_text(element).strip())):
            current = match[1] if match[1] != 'end' else None
            body.remove(element)
            if current:
                found[current] = []
            continue
        if current:
            found[current].append(element)
            body.remove(element)
    missing = set(PROTOTYPES) - set(found)
    if missing:
        raise SubmissionLayoutError(f"The layout template lacks the {', '.join(sorted(missing))} prototype.")
    return found


def _anchor(paragraph, index):
    """An invisible marker at the start of a paragraph: 1 pt white text the PDF reader finds."""
    run = etree.Element(w('r'))
    rpr = etree.SubElement(run, w('rPr'))
    etree.SubElement(rpr, w('color')).set(w('val'), 'FFFFFF')
    etree.SubElement(rpr, w('sz')).set(w('val'), '2')
    etree.SubElement(run, w('t')).text = f'{ANCHOR}{index:05d}'
    ppr = paragraph.find(w('pPr'))
    (ppr.addnext if ppr is not None else lambda r: paragraph.insert(0, r))(run)


def _first_paragraph(elements):
    for element in elements:
        if element.tag == w('p'):
            return element
        found = next(element.iter(w('p')), None)
        if found is not None:
            return found
    return None


class _Images:
    """Uploaded documents as page pictures in the Word file (scans keep their own look)."""

    def __init__(self, document, text_width, text_height, turned_height):
        self.document, self.width, self.height = document, text_width, text_height
        self.turned_height = turned_height   # the text height of a landscape page

    def elements(self, pictures, break_first=False, first_scale=1.0, turned=None):
        """`first_scale` < 1: the first page shares its page with the heading above it (tailored builds)."""
        out = []
        for index, path in enumerate(pictures):
            import pymupdf

            with pymupdf.open(str(path)) as image:
                ratio = image[0].rect.height / image[0].rect.width
            limit = int(self.height * (first_scale if index == 0 else 1.0))
            width = self.width
            if turned is not None and ratio < 0.9:   # a client's landscape page keeps its reading size
                width, limit = LANDSCAPE_WIDTH * EMU_PER_TWIP, int(self.turned_height * (first_scale if index == 0 else 1.0))
            height = int(width * ratio)
            if height > limit:
                height, width = limit, int(limit / ratio)
            inline = self.document.part.new_pic_inline(str(path), width, height)
            p = etree.Element(w('p'))
            ppr = etree.SubElement(p, w('pPr'))
            if index or break_first:
                etree.SubElement(ppr, w('pageBreakBefore'))
            etree.SubElement(ppr, w('spacing')).set(w('after'), '0')
            etree.SubElement(ppr, w('jc')).set(w('val'), 'center')
            run = etree.SubElement(p, w('r'))
            etree.SubElement(run, w('drawing')).append(inline)
            out.append(p)
            if turned is not None and ratio < 0.9:
                turned.append(p)
        return out


def _landscape_section(document, sect):
    """Section properties of a turned page with the template's own margins, header and footer: the
    same content, its right-hand tab moved to the wider page."""
    turned = copy.deepcopy(sect)
    size = turned.find(w('pgSz'))
    width, height = size.get(w('w')), size.get(w('h'))
    size.set(w('w'), height)
    size.set(w('h'), width)
    size.set(w('orient'), 'landscape')
    margin = turned.find(w('pgMar'))
    text = int(width) - int(margin.get(w('left'))) - int(margin.get(w('right')))
    wide = int(height) - int(margin.get(w('left'))) - int(margin.get(w('right')))
    kinds = {w('headerReference'): (RT.HEADER, 'header'), w('footerReference'): (RT.FOOTER, 'footer')}
    for reference in [child for child in turned if child.tag in kinds]:
        relation, name = kinds[reference.tag]
        part = document.part.related_parts[reference.get(qn('r:id'))]
        partname = document.part.package.next_partname(f'/word/{name}%d.xml')
        clone = type(part).load(partname, part.content_type, etree.tostring(part.element), part.package)
        clone.rels.update({key: rel for key, rel in part.rels.items()})
        for tab in clone.element.iter(w('tab')):
            if tab.get(w('pos')) and abs(int(tab.get(w('pos'))) - text) <= 60:
                tab.set(w('pos'), str(wide))
        reference.set(qn('r:id'), document.part.relate_to(clone, relation))
    return turned


def _section_end(properties):
    """An (almost invisible) paragraph that ends a section with these page properties."""
    paragraph = etree.Element(w('p'))
    ppr = etree.SubElement(paragraph, w('pPr'))
    spacing = etree.SubElement(ppr, w('spacing'))
    for key, value in (('before', '0'), ('after', '0'), ('line', '20'), ('lineRule', 'exact')):
        spacing.set(w(key), value)
    ppr.append(copy.deepcopy(properties))
    return paragraph


def _ends_section(element):
    return element.tag == w('p') and element.find(f'{w("pPr")}/{w("sectPr")}') is not None


def _blank(element):
    return (element.tag == w('p') and not _text(element).strip() and not _ends_section(element)
            and element.find(f'.//{w("drawing")}') is None and element.find(f'.//{w("br")}') is None)


def _drop_page_break(element):
    """Without the page break it starts with: the new section already starts a page."""
    if element.tag != w('p'):
        return
    for node in element.findall(f'{w("pPr")}/{w("pageBreakBefore")}'):
        node.getparent().remove(node)
    for run in element.findall(w('r')):
        for node in run:
            if node.tag == w('br') and node.get(w('type')) == 'page':
                run.remove(node)
                return
            if node.tag in (w('t'), w('drawing')):
                return


def _place_wide_tables(content, wide, portrait, landscape):
    """A table too wide for the portrait page prints on a landscape page, with the heading above it;
    the pages before and after it stay portrait."""
    def heading(element):
        style = element.find(f'{w("pPr")}/{w("pStyle")}') if element.tag == w('p') else None
        return style is not None and str(style.get(w('val')) or '').startswith('Heading')

    for table in wide:
        start = content.index(table)
        while start and (heading(content[start - 1]) or _blank(content[start - 1])):
            start -= 1
        if all(element.tag == w('p') and not _ends_section(element) and len(_text(element)) < 200
               for element in content[:start]) and start <= 5:
            start = 0   # a title and a line or two above the table: no page of their own
        while start < content.index(table) and _blank(content[start]):
            del content[start]
        if start and _ends_section(content[start - 1]):
            del content[start - 1]   # right after another wide table: the same landscape section goes on
        else:
            _drop_page_break(content[start])
            content.insert(start, _section_end(portrait))
        content.insert(content.index(table) + 1, _section_end(landscape))
    return content


def _finish_sections(body, sect):
    """No blank page after a landscape section, and page numbers that run on through every section."""
    ends = [element for element in body if _ends_section(element)]
    for element in ends:
        properties = element.find(f'{w("pPr")}/{w("sectPr")}')
        if properties.find(w('pgSz')).get(w('orient')) != 'landscape':
            continue
        after = element.getnext()
        while after is not None and after is not sect and _blank(after) and after.getnext() is sect:
            blank, after = after, after.getnext()
            body.remove(blank)
        if after is sect:   # the last page of the document is this landscape page
            body.remove(element)
            body.replace(sect, copy.deepcopy(properties))
            break
        _drop_page_break(after)
    seen = False
    for properties in body.iter(w('sectPr')):
        number = properties.find(w('pgNumType'))
        if number is None or number.get(w('start')) is None:
            continue
        if seen:
            del number.attrib[w('start')]
        seen = True


def compose(layout_path, values, entries, out, *, anchors=False, pictures=None, field_pictures=None):
    """Write the proposal Word file. `entries` (in order): {'key', 'kind': 'letter' | 'contents' |
    'section', 'divider': title or None, 'blocks': rich blocks, 'rows': [(number, title, page)]
    for the contents}. `pictures` maps a normalised document title → page images of the upload
    that replaces its "Upload the …" line; `field_pictures` maps a field ("[Insert … signature]")
    → (image path, width in cm) for picture runs made by `fill_blocks`. Returns {anchor index: entry key}."""
    document = Document(layout_path)
    body = document.element.body
    protos = _prototypes(body)
    sect = body.find(w('sectPr'))
    page_w = int(sect.find(w('pgSz')).get(w('w')))
    page_h = int(sect.find(w('pgSz')).get(w('h')))
    margin = sect.find(w('pgMar'))
    text_w = (page_w - int(margin.get(w('left'))) - int(margin.get(w('right')))) * EMU_PER_TWIP
    text_h = (page_h - int(margin.get(w('top'))) - int(margin.get(w('bottom'))) - 1700) * EMU_PER_TWIP
    images = _Images(document, text_w, text_h, (
        page_w - int(margin.get(w('top'))) - int(margin.get(w('bottom'))) - 300) * EMU_PER_TWIP)
    pictures = pictures or {}
    anchor_keys, landscape, wide = {}, None, []

    def upload_writer(block):
        found = pictures.get(_norm(block['title']))
        if not found:
            return None
        if block['title'].startswith(FIGURE):   # a client's own form page: its first page under the heading
            return images.elements(found, break_first=bool(block.get('new_page')),
                                   first_scale=1.0 if block.get('new_page') else 0.86, turned=wide)
        if block['title'].startswith(ENCLOSED_INLINE):   # right under its heading, on the same page
            return images.elements(found, first_scale=0.86)
        return images.elements(found, break_first=block['title'].startswith(ENCLOSED))

    def picture_writer(field):
        found = (field_pictures or {}).get(field)
        if not found:
            return None
        from PIL import Image

        path, width_cm = found
        with Image.open(path) as image:
            ratio = image.height / image.width
        width = int(width_cm * 360000)
        drawing = etree.Element(w('drawing'))
        drawing.append(document.part.new_pic_inline(str(path), width, int(width * ratio)))
        return drawing

    for entry in entries:
        group = []
        if entry['kind'] == 'contents':
            # The frame has a fixed height: a long contents list continues in a second frame.
            chunks, current, used = [], [], 0
            for row in entry['rows']:
                lines = max(1, -(-len(str(row[1])) // TOC_CHARS))
                if current and used + lines > TOC_LINES:
                    chunks.append(current)
                    current, used = [], 0
                current.append(row)
                used += lines
            chunks.append(current)
            for chunk in chunks:
                part = [copy.deepcopy(e) for e in protos['contents']]
                cell = part[1].findall(w('tr'))[1].find(w('tc'))
                model = next(p for p in cell.findall(w('p')) if '{{toc_title}}' in _text(p))
                for number, title, page in chunk:
                    row = copy.deepcopy(model)
                    _fill(row, {'toc_number': number, 'toc_title': TOC_TRAIL.sub('', str(title)), 'toc_page': page})
                    if not number:   # an entry without a number (the covering letter) starts at the tab
                        first = row.find(f'{w("r")}/{w("t")}')
                        first.getparent().remove(first)
                    model.addprevious(row)
                cell.remove(model)
                group += part
            target = _first_paragraph([group[1]])
        else:
            if entry.get('divider'):
                group = [copy.deepcopy(e) for e in protos['divider']]
                _fill(group[1], {'divider_title': entry['divider']})
                if entry.get('divider_note'):   # an item answered elsewhere: the pointer sits on its divider
                    title_p = next(p for p in group[1].iter(w('p')) if _text(p).strip())
                    note = copy.deepcopy(title_p)
                    for run in note.findall(w('r'))[1:]:
                        note.remove(run)
                    run = note.find(w('r'))
                    run.find(w('t')).text = entry['divider_note']
                    rpr = run.find(w('rPr'))
                    if rpr is not None:
                        for tag in ('b', 'sz', 'szCs'):
                            for old in rpr.findall(w(tag)):
                                rpr.remove(old)
                        etree.SubElement(rpr, w('sz')).set(w('val'), '22')
                    title_p.addnext(note)
            wide.clear()
            content = block_elements(entry['blocks'], upload_writer, picture_writer, wide)
            if entry.get('divider') and content:   # the text starts on the page after its divider
                first = content[0]
                if first.tag != w('p'):
                    first = etree.Element(w('p'))
                    content.insert(0, first)
                ppr = first.find(w('pPr'))
                if ppr is None:
                    ppr = etree.Element(w('pPr'))
                    first.insert(0, ppr)
                if ppr.find(w('pageBreakBefore')) is None:
                    ppr.insert(1 if ppr.find(w('pStyle')) is not None else 0, etree.Element(w('pageBreakBefore')))
            if wide:
                landscape = landscape if landscape is not None else _landscape_section(document, sect)
                content = _place_wide_tables(content, wide, sect, landscape)
            target = (next(p for p in group[1].iter(w('p')) if _text(p).strip()) if entry.get('divider')
                      else _first_paragraph([e for e in content if not _ends_section(e)]))
            group += content
        if anchors and target is not None:
            index = len(anchor_keys)
            anchor_keys[index] = entry['key']
            _anchor(target, index)
        for element in group:
            sect.addprevious(element)
    if landscape is not None:
        _finish_sections(body, sect)
    for root in [body] + [rel.target_part.element for rel in document.part.rels.values()
                          if rel.reltype in (RT.HEADER, RT.FOOTER)]:
        _fill(root, values)
    document.core_properties.title = values.get('document_title', '')
    document.save(out)
    return anchor_keys


def upload_page(protos_path, heading, document_title):
    """The layout's "Upload the …" page as rich blocks (a heading and the upload line)."""
    layout = Document(protos_path)
    protos = _prototypes(layout.element.body)
    heading_el, line_el = (copy.deepcopy(e) for e in protos['upload'])
    _fill(heading_el, {'upload_heading': heading})
    _fill(line_el, {'upload_document': document_title})
    return element_blocks([heading_el, line_el])


def anchor_pages(pdf_path):
    import pymupdf

    pages = {}
    with pymupdf.open(str(pdf_path)) as pdf:
        for number, page in enumerate(pdf, 1):
            # The marker runs into the paragraph's first word ("RADAIPG00005Confidentiality").
            for match in re.finditer(ANCHOR + r'(\d{5})', page.get_text()):
                pages.setdefault(int(match[1]), number)
        count = len(pdf)
    return pages, count


# --- the build ------------------------------------------------------------------------------

def layout_path(config):
    return Path(config['templates']['submission_layout'])


def verify_layout(config):
    path = layout_path(config)
    expected = (config['templates'].get('approved_sha256') or {}).get('submission_layout')
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if expected != actual:
        from .authored import TemplateChanged

        raise TemplateChanged(f'The Rejlers submission layout ({path.name}) differs from the approved template.')


SHORT_ANSWER = 500


def _short_answer(blocks):
    """The text of a few short paragraphs (no table, upload or picture), else None."""
    blocks = [b for b in blocks or [] if b['type'] not in ('heading', 'part')]   # the divider carries the title
    if not blocks or any(b['type'] != 'paragraph' for b in blocks):
        return None
    if any(b.get('pictures') or '<w:drawing' in str(b.get('rich') or '') for b in blocks):
        return None
    texts = [str(b.get('text') or '').strip() for b in blocks
             if 'Heading' not in str((b.get('rich') or {}).get('ppr'))
             and str(b.get('text') or '').strip() != 'Draft: Engineer Approval Required']   # pointer, not narrative
    if any(str(b.get('text') or '').strip().lower().startswith(('upload the', 'upload document:')) for b in blocks):
        return None   # an upload page stays a page
    text = ' '.join(t for t in texts if t)
    return text if text and len(text) <= SHORT_ANSWER else None


def _block_texts(blocks):
    for block in blocks:
        if block['type'] == 'table':
            for row in block['rich']['rows']:
                for cell in row['cells']:
                    yield from _block_texts(cell['blocks'])
        else:
            yield block.get('text') or ''


def page_pictures(path, converter, directory):
    """Page images of an uploaded document (PDF, Word or picture)."""
    import pymupdf

    path = Path(path)
    if path.suffix.lower() in ('.png', '.jpg', '.jpeg'):
        return [path]
    source = path if path.suffix.lower() == '.pdf' else Path(converter.to_pdf(path))
    directory.mkdir(parents=True, exist_ok=True)
    out = []
    with pymupdf.open(str(source)) as pdf:
        for number, page in enumerate(pdf, 1):
            target = directory / f'{hashlib.sha256(str(path).encode()).hexdigest()[:10]}-{number:03d}.png'
            page.get_pixmap(dpi=IMAGE_DPI).save(str(target))
            out.append(target)
    return out


STOP_WORDS = {'the', 'of', 'and', 'for', 'a', 'an', 'in', 'to', 'or', 'pdf', 'docx', 'copy', 'signed', 'rejlers'}


def _words(value):
    return {word for word in re.findall(r'[a-z0-9]+', str(value).casefold()) if word not in STOP_WORDS}


def _same_document(title, name):
    """An uploaded file named after the document it provides ("Tax Card 2026.pdf" → "Tax Card")."""
    wanted, have = _words(title), _words(Path(str(name)).stem)
    identifiers = {word for word in wanted if word.isdigit()}
    return bool(wanted) and identifiers <= have and len(wanted & have) / len(wanted) >= 0.6


def matching_request(titles, label):
    matches = [title for title in titles if _same_document(title, label)]
    return matches[0] if len(matches) == 1 else None


def _upload_only(blocks):
    """True when a section prints nothing but its heading and one "Upload the …" page."""
    texts = [b.get('text') for b in blocks if b['type'] == 'paragraph' and (b.get('text') or '').strip()]
    return all(b['type'] != 'table' for b in blocks) and len(texts) <= 1


def _already_printed(path, approved_text, converter):
    """True when the approved text already holds this document (its first-page lines appear in it)."""
    import pymupdf

    path = Path(path)
    try:
        source = path if path.suffix.lower() == '.pdf' else Path(converter.to_pdf(path))
        with pymupdf.open(str(source)) as pdf:
            lines = [' '.join(line.split()) for page in list(pdf)[:2] for line in page.get_text().splitlines()]
    except Exception:
        return False
    lines = [line for line in lines if len(line) >= 25][:20]
    if len(lines) < 3:
        return False
    return sum(1 for line in lines if _norm(line) in approved_text) >= max(3, len(lines) // 2)


def tokens(config, facts, status):
    title = facts.get('tender_title') or ''
    date = facts.get('date') or ''
    day = re.match(r'(\d{1,2})\s+(.+)', date)
    if day:
        number = int(day[1])
        suffix = 'th' if 10 <= number % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th')
        cover_date = f'{number}{suffix} {day[2].upper()}'   # as the cover prints it: "15th DECEMBER 2026"
    else:
        cover_date = date.upper()
    return {'quote_ref': facts.get('quote_ref') or '', 'date': date, 'status': status,
            'tender_title_upper': title.upper(), 'tender_reference': facts.get('tender_reference') or
            facts.get('rft_number') or '', 'cover_status': f'{status.upper()}, {cover_date}',
            'client_upper': str(facts.get('client') or '').upper(),
            'document_title': f"{facts.get('quote_ref') or ''} Technical Proposal".strip()}


UPLOAD_LINE = re.compile(r'^Upload the (.+)$')


def _see_owner(block, owner):
    """In a copy of a shared item, an "Upload the …" line points to the owning item instead, so one
    missing document prints one upload request."""
    match = UPLOAD_LINE.match(str(block.get('text') or '')) if block.get('type') == 'paragraph' else None
    if not match:
        return block
    text = f"See item {owner.get('number') or owner['title']} ({match[1]})."
    rich = block.get('rich')
    runs = (rich or {}).get('runs') or []
    return {**block, 'text': text,
            **({'rich': {**rich, 'runs': [{**(runs[0] if runs else {}), 't': text}]}} if isinstance(rich, dict) else {})}


def _unanswered_tables(blocks):
    """Recount current answers after edits. Do not treat merged header padding as a question."""
    for block in blocks:
        if block.get('type') == 'figure' and block.get('form_page'):
            yield 'original page'   # printed as the client issued it: completed on the page itself
            continue
        if block.get('type') != 'table' or block.get('source') != 'client_form':
            continue
        rows = block.get('rows') or []
        if block.get('cell_layout'):
            yield from _unanswered_cells(rows, block['cell_layout'])
            continue
        parents = {str(row[0]).rsplit('.', 1)[0] for row in rows if row and re.fullmatch(r'\d+(?:\.\d+)+', str(row[0]))}
        for row in rows:
            if not row:
                continue
            if any(re.fullmatch(r'(?:\s*☐\s*)+', str(cell)) for cell in row):
                yield 'choice'
            elif block.get('open_cells') and str(row[0]) not in parents:
                columns = block.get('columns') or []
                if len(row) == 1 and not str(row[0]).strip():
                    yield 'blank row'
                elif not str(row[0]).strip():
                    continue
                elif any(re.search(r'\byear\b', str(c), re.I) for c in columns[1:]):
                    if any(not str(c).strip() for c in row[1:]):
                        yield 'incomplete series'
                else:
                    answers = row[2:] if re.fullmatch(r'\d+(?:\.\d+)*', str(row[0])) else row[1:]
                    if answers and not any(str(cell).strip() for cell in answers):
                        yield 'blank row'


def _unanswered_cells(rows, layout):
    """The rows of a client's table whose answer cells are still blank. One entry answers a row of
    choices (Yes / No / N/A); a row of years needs them all."""
    if len(rows) != len(layout):
        return
    series = set()
    for row, cells in zip(rows, layout):
        named = {c for c, value in enumerate(row) if re.search(r'\byear\b', str(value), re.I) and len(str(value)) < 20}
        series = named or series
        if any(re.fullmatch(r'(?:\s*☐\s*)+', str(value)) for value in row):
            yield 'choice'
            continue
        answers = [c for c, cell in enumerate(cells) if cell and cell.get('open') and c < len(row)]
        if not answers:
            continue
        blank = [c for c in answers if not str(row[c]).strip()]
        if len(blank) == len(answers):
            yield 'blank row'
        elif blank and set(answers) <= series:
            yield 'incomplete series'


def render_submission(config, facts, sections, converter, workdir, attachments=None, evidence_manifest=None,
                      tender_forms=None, findings=None):
    """The submission proposal: Word file, PDF from it, page ranges, missing documents and open
    fields. Never stops for a missing document: its "Upload the …" page is printed."""
    from .authored import section_label
    from .client_content import validate_outputs

    verify_layout(config)
    layout = layout_path(config)
    workdir = Path(workdir)
    findings = list(findings or [])
    status = facts.get('status') or 'Draft'
    values = tokens(config, facts, status)
    by_key = {section['key']: section for section in config['sections']}
    generated = {}   # pages drafted from the template here (the letter without approved text)
    fill_texts, fill_pictures, field_pictures = build_fills(config, facts)
    field_pattern = field_settings(config)['pattern']

    tailored = bool(facts.get('_tailored'))

    def shared_note(section):
        """Tailored builds write each subject once: an item the tender asks for again points to it."""
        owners = [by_key[o] for o in section.get('shared_from') or [] if o in by_key]
        if not (tailored and owners):
            return None
        names = '; '.join(f"item {o.get('number') or ''} ({o['title']})" for o in owners)
        return f'This item is answered under {names}.'

    def numbered(section, blocks):
        """Tailored sub-items print without a divider: their first heading carries the item number."""
        if not (tailored and section.get('parent') and section.get('number')):
            return blocks
        label = f"{section['number']} "
        if blocks and blocks[0].get('type') in ('part', 'heading'):
            text = str(blocks[0].get('text') or '')
            return [{**blocks[0], 'text': text if text.startswith(label) else label + text}, *blocks[1:]]
        return [{'type': 'part', 'text': label + section['title'], 'keep_case': True}, *blocks]

    def blocks_of(section):
        content = sections.get(section['key']) or {}
        blocks = content.get('blocks') or []
        if (section['kind'] == 'evidence' and any(b['type'] == 'placeholder' for b in blocks)
                and all(b['type'] in ('part', 'placeholder') for b in blocks)):
            blocks = []  # Older drafts store a generic marker; use the section's actual upload pages.
        if content.get('approved') is not None and not blocks:
            return []   # approved text prints this sub-item inside its parent's text
        if blocks and is_rich(blocks):
            return blocks
        note = shared_note(section)
        if note and not blocks:
            return [] if not section.get('parent') else plain_to_rich(numbered(section, [{'type': 'paragraph', 'text': note}]))
        blocks = numbered(section, blocks) if blocks else blocks
        if section['kind'] == 'letter' and not blocks:
            from .authored import letter_blocks, template_letter_blocks

            # A tailored build fills the Rejlers letter template, keeping its layout.
            rich = template_letter_blocks(config, facts) if facts.get('_tailored') else None
            if rich:
                generated[section['key']] = rich
                return rich
            blocks = generated[section['key']] = letter_blocks(config, facts)
        if blocks:
            return plain_to_rich(blocks)
        if section['kind'] in ('divider', 'toc', 'cover') or (section.get('rft') or {}).get('applicability'):
            return []
        if tailored and section['kind'] == 'evidence' and (attachments or {}).get(section['key']) and any(
                item.get('library') for item in (evidence_manifest or {}).get(section['key'], [])):
            return []
        owners = [o for o in section.get('shared_from') or [] if (sections.get(o) or {}).get('blocks')]
        if owners:   # printed in full at both items; a missing document is asked for once, at its owner
            return [_see_owner(b, by_key[owner]) for owner in owners for b in blocks_of(by_key[owner])]
        documents = section.get('evidence') or [section['title']]
        heading = section_label(section)
        out = []
        for index, document in enumerate(documents):
            page = upload_page(layout, heading, re.sub(r'^(?:[A-Z]\.|Signed copy:|Evidence:)\s*', '', document))
            if tailored:
                for block in page:
                    if block['type'] == 'upload':
                        block['text'] = f"Upload Document: {block['title']}"
                        runs = block['rich']['runs']
                        runs[:] = [{**runs[0], 't': block['text']}]
            out += page if index == 0 else page[1:]
        return out

    entries, printed = [], {}
    for section in config['sections']:
        key, kind = section['key'], section['kind']
        if kind == 'cover':
            from .authored import cover_blocks

            generated[key] = cover_blocks(facts)   # the review screen's record of the designed cover
            continue
        if kind == 'toc':
            entries.append({'key': key, 'kind': 'contents', 'rows': []})
            continue
        blocks = blocks_of(section)
        approved = (sections.get(key) or {}).get('approved') or {}
        divider = approved['divider'] if 'divider' in approved else (
            section_label(section) if section.get('number') and kind != 'letter'
            and not (tailored and section.get('parent')) else None)   # tailored: main items only
        if not blocks and not divider and not (attachments or {}).get(key):
            continue
        blocks = fill_blocks(list(blocks), fill_texts, fill_pictures)   # a copy: stored text keeps its fields
        note = shared_note(section) if divider and not blocks else None
        short = _short_answer(blocks) if tailored and divider and not section.get('parent') \
            and not (attachments or {}).get(key) and kind != 'letter' else None
        if short:
            note, blocks = short, []
        printed[key] = [{'type': 'paragraph', 'text': short}] if short else blocks
        entries.append({'key': key, 'kind': 'letter' if kind == 'letter' else 'section', 'divider': divider,
                        'blocks': blocks, 'divider_note': note})

    # A heading that follows the table of the item before it keeps its distance from that table.
    for before, entry in zip(entries, entries[1:]):
        if not entry.get('divider') and entry.get('blocks') and before.get('blocks') \
                and before['blocks'][-1]['type'] == 'table' and entry['blocks'][0]['type'] == 'paragraph':
            entry['blocks'][0] = _space_before(entry['blocks'][0], TABLE_GAP)

    # Uploads replace their "Upload the …" line wherever the same document is asked for.
    pictures, replaced_sections = {}, set()
    for key in printed:   # a client's own form pages and tender figures, stored as pictures
        for block in (sections.get(key) or {}).get('blocks') or []:
            if block.get('type') == 'figure' and block.get('figure_id'):
                if block.get('image_path') and Path(block['image_path']).is_file():
                    pictures[_norm(f"{FIGURE}{block['figure_id']}")] = [Path(block['image_path'])]
                else:
                    findings.append(('ERROR', 'PROPOSAL_FIGURE_MISSING',
                                     f"{by_key[key]['title']}: a stored page picture is unavailable; blocks publication."))
    for key, files in (attachments or {}).items():
        titles = list(dict.fromkeys(_upload_titles(printed.get(key) or [])))
        records = (evidence_manifest or {}).get(key) or []
        section = by_key.get(key) or {}
        if section.get('evidence_mode') == 'replace' and files and key in printed:
            images = [p for f in files for p in page_pictures(f, converter, workdir / 'uploads')]
            title = f'__section__{key}'
            pictures[title] = images
            printed[key][:] = [{'type': 'upload', 'title': title, 'text': '', 'rich': {'ppr': None, 'runs': []}}]
            replaced_sections.add(key)
            continue
        approved_text = _norm(' '.join(_block_texts(printed.get(key) or [])))
        for index, path in enumerate(files):
            record = records[index] if index < len(records) else {}
            label = record.get('name') or Path(path).name
            library = tailored and record.get('library')
            if not library and _already_printed(path, approved_text, converter):
                findings.append(('INFO', 'EVIDENCE_PRINTED_AS_TEXT',
                                 f"{section.get('number') or ''} {section.get('title', key)}: {label} is already printed "
                                 f"in the approved text; it does not replace an \"Upload the …\" page."))
                continue
            # Library requests were resolved individually before drafting. Remaining uploads are
            # different documents, even if only one request is left in this section.
            open_titles = [] if library else [t for t in titles if _norm(t) not in pictures]
            title = matching_request(titles, label) if open_titles else None
            if title not in open_titles:
                title = None
            if not tailored and title is None and len(titles) == 1 and open_titles and _upload_only(printed.get(key) or []):
                title = open_titles[0]   # the section is one heading and one "Upload the …" page
            if title is None:
                if key not in printed:
                    findings.append(('WARN', 'EVIDENCE_NOT_PLACED',
                                     f"{section.get('number') or ''} {section.get('title', key)}: {label} has no "
                                     f"printed section to go in."))
                    continue
                # Assigned to this section but naming none of its "Upload the …" pages: enclosed
                # after the section's text; the "Upload the …" pages stay until their documents come.
                headings_only = all(not str(b.get('text') or '').strip() or (b.get('rich') or {}).get('ppr') and
                                    'Heading' in str((b.get('rich') or {}).get('ppr')) for b in printed[key]
                                    if b['type'] != 'upload') and not any(b['type'] == 'table' for b in printed[key])
                title = (f'{ENCLOSED_INLINE}{key}:{index}' if tailored and headings_only and not index
                         else f'{ENCLOSED}{key}:{index}')
                printed[key].append({'type': 'upload', 'title': title, 'text': '', 'rich': {'ppr': None, 'runs': []}})
                findings.append(('INFO', 'EVIDENCE_ENCLOSED',
                                 f"{section.get('number') or ''} {section.get('title', key)}: {label} is enclosed "
                                 f"after the text; the \"Upload the …\" pages ({'; '.join(titles) or 'none'}) stay open."))
            pictures.setdefault(_norm(title), []).extend(page_pictures(path, converter, workdir / 'uploads'))

    import pymupdf

    pdf_path, docx_path = workdir / 'proposal.pdf', workdir / 'proposal.docx'
    contents_rows, pages = {}, {}
    work_docx = workdir / 'proposal-paging.docx'
    for correction in range(MAX_CORRECTIONS + 1):
        for attempt in range(4):
            for entry in entries:
                if entry['kind'] == 'contents':
                    entry['rows'] = [(str(by_key[e['key']].get('number') or ''), by_key[e['key']]['title'],
                                      str(contents_rows.get(e['key'], 0)))
                                     for e in entries if e['kind'] == 'letter' or (
                                         e['kind'] == 'section' and by_key[e['key']].get('number')
                                         and not by_key[e['key']].get('parent'))]
            keys = compose(layout, values, entries, work_docx, anchors=True, pictures=pictures,
                           field_pictures=field_pictures)
            found, _ = anchor_pages(converter.to_pdf(work_docx))
            if set(found) != set(keys):
                raise SubmissionLayoutError(f'Page anchors missing in the converted proposal ({len(found)}/{len(keys)}).')
            pages = {keys[index]: found[index] for index in sorted(found)}
            if pages == contents_rows:
                break
            contents_rows = pages
        else:
            raise SubmissionLayoutError('The contents page numbers did not settle.')
        for attempt in range(3):
            compose(layout, values, entries, docx_path, anchors=False, pictures=pictures, field_pictures=field_pictures)
            pdf_path.write_bytes(Path(converter.to_pdf(docx_path)).read_bytes())
            # The invisible anchors can move a page break by a line: the contents numbers are checked
            # against the dividers of the delivered PDF itself and corrected there.
            with pymupdf.open(str(pdf_path)) as pdf:
                texts = [_norm(page.get_text()) for page in pdf]
            moved, cursor = {}, 0
            for entry in entries:
                if not entry.get('divider') or entry['key'] not in pages:
                    continue
                title = _norm(entry['divider'])
                expected = pages[entry['key']] - 1   # near its measured page: the contents list names it too
                # The contents page also names every divider: of the pages near it that carry the title, the
                # divider is the one with the least other text.
                candidates = [n for n in range(max(cursor, expected - 3), min(len(texts), expected + 4)) if title in texts[n]]
                if not candidates:
                    continue
                found = min(candidates, key=lambda n: (len(texts[n]), abs(n - expected)))
                cursor = found + 1
                if found + 1 != pages[entry['key']]:
                    moved[entry['key']] = found + 1
            if not moved:
                break
            pages.update(moved)
            for entry in entries:
                if entry['kind'] == 'contents':
                    entry['rows'] = [(str(by_key[e['key']].get('number') or ''), by_key[e['key']]['title'],
                                      str(pages.get(e['key'], 0)))
                                     for e in entries if e['kind'] == 'letter' or (
                                         e['kind'] == 'section' and by_key[e['key']].get('number')
                                         and not by_key[e['key']].get('parent'))]
        # The delivered pages are looked at: a heading left alone at the foot of a page moves to the next.
        if correction == MAX_CORRECTIONS or not _move_stray_headings(pdf_path, docx_path, entries, pages):
            break

    with pymupdf.open(str(pdf_path)) as pdf:
        count = len(pdf)
        for entry in entries:
            page = pages.get(entry['key'])
            if entry.get('divider') and page and (page > count or
                                                  _norm(entry['divider']) not in _norm(pdf[page - 1].get_text())):
                findings.append(('ERROR', 'TOC_PAGE_REFERENCE_UNVERIFIED',
                                 f"{entry['divider']}: expected its divider on page {page}."))
    ordered = list(pages.items())   # document order
    # A section runs to the page before the next section starts; two sections starting on one page
    # (sub-items under headings) share that page.
    section_pages = {key: [start, max(start, ordered[i + 1][1] - 1) if i + 1 < len(ordered) else count]
                     for i, (key, start) in enumerate(ordered)}
    section_pages['cover'] = [1, 1]
    page_map = [{'page': page, 'section': key, 'component': 'generated:contents' if by_key[key]['kind'] == 'toc'
                 else 'generated', 'source': 'generated', 'source_page': page - start + 1,
                 'experience_evidence': False, 'editable': True}
                for key, (start, end) in section_pages.items() for page in range(start, end + 1)]

    # Missing documents: every "Upload the …" document still printed, counted once.
    missing, seen = [], {}
    for key, blocks in printed.items():
        section = by_key[key]
        for title in _upload_titles(blocks):
            if _norm(title) in pictures or title.startswith((SECTION_UPLOAD, ENCLOSED, FIGURE)):
                continue
            entry = seen.get(_norm(title))
            if entry is None:
                entry = seen[_norm(title)] = {
                    'key': key, 'number': str(section.get('number') or ''), 'title': title,
                    'reason': 'Upload Document' if tailored else 'an "Upload the …" page is printed in its place',
                    'evidence': [title],
                    'enclosed': [], 'interview': bool(section.get('interview')), 'items': [],
                    'blocking': section.get('blocking') or 'Mandatory tender submission (all items are mandatory).'}
                missing.append(entry)
            entry['items'].append(str(section.get('number') or section['title']))
    open_fields = []
    for key, blocks in printed.items():
        if key in replaced_sections:
            continue
        section = by_key[key]
        for text in _block_texts(blocks):
            for field in field_pattern.findall(text):
                open_fields.append({'key': key, 'number': str(section.get('number') or ''),
                                    'section': section['title'], 'field': field})
    for entry in missing:
        findings.append(('ERROR', 'REQUIRED_SECTION_MISSING',
                         f"{entry['title']}: required by the tender (item {', '.join(entry['items'])}); "
                         f"{entry['reason']}; blocks publication."))
    for field in open_fields:
        findings.append(('ERROR', 'UNRESOLVED_PROPOSAL_FIELD',
                         f"{field['number']} {field['section']}: {field['field']} is still open; blocks publication."))
    findings.extend(signing_findings(config, facts, signing_places(config, sections, generated)))
    validate_outputs(pdf_path, docx_path, page_map, config, facts, findings)
    originals = [(f"{by_key[key].get('number') or ''} {by_key[key]['title']}".strip(), Path(path).read_bytes())
                 for key, paths in (tender_forms or {}).items() if key in by_key for path in paths]
    signed, open_forms = sign_original_forms(config, facts, originals)
    for key in printed:
        if key in replaced_sections:
            continue
        unanswered = list(_unanswered_tables((sections.get(key) or {}).get('blocks') or []))
        if unanswered:
            section = by_key[key]
            open_forms.append((f"{section.get('number') or ''} {section['title']}".strip(),
                               f"{len(unanswered)} original form page(s) to complete and sign on the page"
                               if set(unanswered) == {'original page'} else
                               f"{len(unanswered)} unanswered table row(s); complete the entries or choices."))
    for name, reason in open_forms:
        findings.append(('ERROR', 'CLIENT_FORM_OPEN', f'{name}: {reason}; blocks publication.'))
    return {'pdf': pdf_path, 'docx': docx_path, 'section_pages': section_pages, 'findings': findings,
            'generated': generated, 'layout': {}, 'evidence_pages': {}, 'excluded_evidence': {}, 'filled': {},
            'missing': missing, 'open_fields': open_fields, 'original_forms': originals, 'signed_forms': signed,
            'open_forms': [{'form': name, 'reason': reason} for name, reason in open_forms], 'page_count': count}


MAX_CORRECTIONS = 2


def _move_stray_headings(pdf_path, docx_path, entries, pages):
    """Start a new page at each heading the PDF shows alone at the foot of a page (its text follows on
    the next one). Returns how many were moved; the caller builds the document again."""
    from .render_check import _key, headings_of, measure

    stray = measure(pdf_path, headings_of(Document(str(docx_path))))['orphans']
    moved = 0
    for page, text in stray:
        near = [e for e in entries if e.get('blocks') and pages.get(e['key'], 0) <= page]
        for entry in sorted(near, key=lambda e: -pages.get(e['key'], 0)):
            index = next((i for i, b in enumerate(entry['blocks']) if b['type'] == 'paragraph'
                          and 'w:val="Heading' in ((b.get('rich') or {}).get('ppr') or '')
                          and '<w:pageBreakBefore/>' not in b['rich']['ppr'] and _key(b.get('text')) == _key(text)), None)
            if index is None:
                continue
            while index and 'w:val="Heading' in ((entry['blocks'][index - 1].get('rich') or {}).get('ppr') or ''):
                index -= 1   # the headings above it go with it
            block = entry['blocks'][index]
            if index and '<w:pageBreakBefore/>' not in block['rich']['ppr']:
                ppr = re.sub(r'(<w:pStyle\b[^>]*/>)((?:<w:keep(?:Next|Lines)/>)*)', r'\1\2<w:pageBreakBefore/>',
                             block['rich']['ppr'], count=1)
                entry['blocks'][index] = {**block, 'rich': {**block['rich'], 'ppr': ppr}}
                moved += 1
            break
    return moved


def _client_names(facts):
    client = str(facts.get('client') or facts.get('company_name') or '').strip()
    names = [client] + re.findall(r'\(([A-Z][A-Za-z&]{2,})\)', client)
    if '(' in client:
        names.append(client.split('(')[0].strip())
    return [n for n in dict.fromkeys(names) if len(n) >= 3]


def sign_original_forms(config, facts, originals):
    """Signed copies of the client's forms ([(name, bytes)]) and the forms still open [(name, reason)].
    A form without signature lines needs no signature; the client's own lines stay blank."""
    from .form_signing import sign_copy

    company = config.get('company') or {}
    title = company.get('signatory_title') or []
    position = ', '.join(title) if isinstance(title, list) else str(title)
    signed, open_forms = [], []
    for name, data in originals:
        if facts.get('signing_off'):
            continue   # placement OFF: the original forms are signed by hand (SIGNING_REQUIRED flags them)
        if not facts.get('signature_image'):
            # Without the stored signature nothing is placed; a form with a signature line stays open.
            _, report = sign_copy(data, signature=None, clients=_client_names(facts), dry_run=True)
            if report['signed'] or report['unassigned']:
                open_forms.append((name, 'no stored signature to place on the copy'))
            continue
        copy_bytes, report = sign_copy(
            data, signature=facts['signature_image'], clients=_client_names(facts),
            name=company.get('signatory') or '', position=position,
            # the stored stamp and the proposal's date (build_fills) in every build
            stamp=facts.get('stamp_image'), date=facts.get('date'))
        if report['unassigned']:
            open_forms.append((name, f"{report['unassigned']} signature line(s) could not be assigned to a party"))
        if report['signed']:
            signed.append((name, copy_bytes))
    return signed, open_forms
