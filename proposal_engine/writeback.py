"""Drafted proposal sections written back into the Technical Proposal folder documents
(DEC-TP-001, Thomas specification: "review, edit and complete the actual documents").

Each configured target names the drafted part (from the proposal version), the company documents
that may hold it, and the anchor heading inside them. The text between the anchor and the end of
its chapter is replaced by the drafted blocks, written in the document's own styles: its heading
levels, the body and list paragraphs found under the anchor (paragraph and run properties
cloned) and its table style. Nothing is written elsewhere: when no document has the anchor, the
target is reported as TEMPLATE_ANCHOR_MISSING.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Emu

XML_SPACE = '{http://www.w3.org/XML/1998/namespace}space'


# --- drafted content ----------------------------------------------------------------------

def part_blocks(sections, heading, subheading=None):
    """Blocks of one drafted part (between its 'part' block and the next), optionally only the
    blocks under one of its sub-headings. None when the part was not drafted."""
    for section in sections or []:
        blocks, inside, found = [], False, False
        for block in section.get('blocks') or []:
            if block.get('type') == 'part':
                if inside:
                    break
                inside = str(block.get('text') or '').strip().upper() == heading.strip().upper()
                found = found or inside
                continue
            if inside:
                blocks.append(block)
        if found:
            if subheading:
                return _under_heading(blocks, subheading)
            return blocks
    return None


def _under_heading(blocks, pattern):
    out, level = None, None
    for block in blocks:
        if block.get('type') == 'heading':
            if out is not None and (block.get('level') or 2) <= level:
                break
            if out is None and re.search(pattern, str(block.get('text') or ''), re.I):
                out, level = [], block.get('level') or 2
                continue
        if out is not None:
            out.append(block)
    return out


# --- template inspection --------------------------------------------------------------------

def _text(element):
    return ''.join(node.text or '' for node in element.iter(qn('w:t'))).strip()


def _style_id(paragraph):
    style = paragraph.find(qn('w:pPr') + '/' + qn('w:pStyle'))
    return style.get(qn('w:val')) if style is not None else ''


def _heading_levels(document):
    """style id -> heading level, from the document's own styles (built-in or outline level)."""
    levels = {}
    for style in document.styles:
        try:
            element = style.element
        except AttributeError:
            continue
        name = (style.name or '').casefold()
        match = re.match(r'heading\s*(\d)', name)
        outline = element.find(qn('w:pPr') + '/' + qn('w:outlineLvl'))
        if match:
            levels[style.style_id] = int(match.group(1))
        elif outline is not None and int(outline.get(qn('w:val'))) < 9:
            levels[style.style_id] = int(outline.get(qn('w:val'))) + 1
    return levels


def _level(paragraph, levels):
    if paragraph.tag != qn('w:p'):
        return None
    outline = paragraph.find(qn('w:pPr') + '/' + qn('w:outlineLvl'))
    if outline is not None and int(outline.get(qn('w:val'))) < 9:
        return int(outline.get(qn('w:val'))) + 1
    return levels.get(_style_id(paragraph))


def _style_for_level(levels, level):
    return next((style for style, value in sorted(levels.items()) if value == level), None)


def find_anchor(document, pattern, until=None):
    """(anchor paragraph, level, [elements of its chapter]) or None."""
    levels = _heading_levels(document)
    body = document.element.body
    children = [child for child in body.iterchildren() if child.tag in (qn('w:p'), qn('w:tbl'))]
    for index, element in enumerate(children):
        level = _level(element, levels)
        if not level or not re.search(pattern, _text(element), re.I):
            continue
        chapter = []
        for following in children[index + 1:]:
            next_level = _level(following, levels)
            if until and next_level and re.search(until, _text(following), re.I):
                break
            if not until and next_level and next_level <= level:
                break
            chapter.append(following)
        return element, level, chapter
    return None


def _samples(chapter, document):
    """Body paragraph, list paragraph and table to copy formatting from (chapter first, then document)."""
    levels = _heading_levels(document)
    everything = list(document.element.body.iterchildren())
    list_styles = {style.style_id for style in document.styles
                   if 'list' in (getattr(style, 'name', '') or '').casefold()
                   or getattr(style, 'element', None) is not None
                   and style.element.find(qn('w:pPr') + '/' + qn('w:numPr')) is not None}

    def first(predicate):
        found = next((e for e in chapter if predicate(e)), None)
        return found if found is not None else next((e for e in everything if predicate(e)), None)

    def is_list(element):
        return element.find('.//' + qn('w:numPr')) is not None or _style_id(element) in list_styles

    def body(element):
        return (element.tag == qn('w:p') and not _level(element, levels) and bool(_text(element))
                and not is_list(element) and element.find('.//' + qn('w:drawing')) is None)

    def listed(element):
        return element.tag == qn('w:p') and not _level(element, levels) and is_list(element)

    return first(body), first(listed), first(lambda element: element.tag == qn('w:tbl'))


# --- writing ----------------------------------------------------------------------------------

def _paragraph_like(sample, text, *, bold=None, runs=None):
    """A new paragraph with the sample's paragraph and first-run properties."""
    paragraph = sample.makeelement(qn('w:p'), {})
    properties = sample.find(qn('w:pPr'))
    if properties is not None:
        properties = copy.deepcopy(properties)
        for child in properties.findall(qn('w:sectPr')):
            properties.remove(child)
        paragraph.append(properties)
    first_run = sample.find(qn('w:r'))
    run_properties = first_run.find(qn('w:rPr')) if first_run is not None else None
    for piece in runs or [{'text': text, 'bold': bold}]:
        run = paragraph.makeelement(qn('w:r'), {})
        rpr = copy.deepcopy(run_properties) if run_properties is not None else run.makeelement(qn('w:rPr'), {})
        for flag, tag in (('bold', 'w:b'), ('italic', 'w:i')):
            if piece.get(flag) is not None:
                for existing in rpr.findall(qn(tag)):
                    rpr.remove(existing)
                if piece.get(flag):
                    rpr.append(rpr.makeelement(qn(tag), {}))
        if len(rpr):
            run.append(rpr)
        node = run.makeelement(qn('w:t'), {})
        node.text = str(piece.get('text') or '')
        node.set(XML_SPACE, 'preserve')
        run.append(node)
        paragraph.append(run)
    return paragraph


def _heading_paragraph(anchor, style_id, text):
    paragraph = _paragraph_like(anchor, text)
    properties = paragraph.find(qn('w:pPr'))
    if properties is None:
        properties = paragraph.makeelement(qn('w:pPr'), {})
        paragraph.insert(0, properties)
    for child in properties.findall(qn('w:pStyle')) + properties.findall(qn('w:outlineLvl')):
        properties.remove(child)
    if style_id:
        style = properties.makeelement(qn('w:pStyle'), {qn('w:val'): style_id})
        properties.insert(0, style)
    return paragraph


def _table(document, sample, columns, rows):
    width = max([len(columns)] + [len(row) for row in rows] + [1])
    table = document.add_table(rows=0, cols=width)
    element = table._tbl
    element.getparent().remove(element)
    if sample is not None:
        properties = sample.find(qn('w:tblPr'))
        if properties is not None:
            element.remove(element.find(qn('w:tblPr')))
            element.insert(0, copy.deepcopy(properties))
    header_fill = None
    if sample is not None:
        shading = sample.find('.//' + qn('w:tc') + '/' + qn('w:tcPr') + '/' + qn('w:shd'))
        header_fill = shading.get(qn('w:fill')) if shading is not None else None
    for index, values in enumerate(([columns] if any(columns) else []) + list(rows)):
        cells = table.add_row().cells
        for cell, value in zip(cells, list(values) + [''] * (width - len(values))):
            cell.text = str(value or '')
            if index == 0 and any(columns):
                for run in cell.paragraphs[0].runs:
                    run.bold = True
                if header_fill:
                    shd = cell._tc.get_or_add_tcPr().makeelement(qn('w:shd'), {
                        qn('w:val'): 'clear', qn('w:color'): 'auto', qn('w:fill'): header_fill})
                    cell._tc.get_or_add_tcPr().append(shd)
    return element


def _figure(document, block, body_sample):
    elements = []
    image = block.get('image_path')
    if image and Path(image).exists():
        section = document.sections[-1]
        usable = section.page_width - section.left_margin - section.right_margin
        picture = document.add_paragraph()
        picture.alignment = 1
        picture.add_run().add_picture(str(image), width=Emu(int(usable * 0.9)))
        element = picture._p
        element.getparent().remove(element)
        elements.append(element)
    caption = _paragraph_like(body_sample, str(block.get('text') or ''), bold=True)
    page = f", page {block['page']}" if block.get('page') else ''
    source = _paragraph_like(body_sample, f"Source: {Path(str(block.get('source') or 'tender')).name}{page}")
    return elements + [caption, source]


def render(document, blocks, anchor, base_level, samples):
    """Elements for the drafted blocks, in the document's styles."""
    body_sample, list_sample, table_sample = samples
    levels = _heading_levels(document)
    body_sample = body_sample if body_sample is not None else anchor
    out = []
    for block in blocks:
        kind = block.get('type')
        if kind == 'heading':
            level = min(9, base_level + max(0, int(block.get('level') or 2) - 2))
            out.append(_heading_paragraph(anchor, _style_for_level(levels, level), str(block.get('text') or '')))
        elif kind == 'paragraph' and block.get('text'):
            out.append(_paragraph_like(body_sample, block['text'], runs=block.get('runs')))
        elif kind == 'bullets' and block.get('items'):
            if block.get('text'):
                out.append(_paragraph_like(body_sample, block['text']))
            item_sample = list_sample if list_sample is not None else body_sample
            prefix = '' if list_sample is not None else '• '
            out += [_paragraph_like(item_sample, prefix + str(item)) for item in block['items']]
        elif kind == 'table' and block.get('rows'):
            if block.get('text'):
                out.append(_paragraph_like(body_sample, block['text']))
            out.append(_table(document, table_sample, list(block.get('columns') or []), block['rows']))
            out.append(_paragraph_like(body_sample, ''))
        elif kind == 'figure':
            out += _figure(document, block, body_sample)
    return out


def write_section(path, target, blocks):
    """Replace one anchored chapter of a Word document with drafted blocks; returns a change or None."""
    document = Document(str(path))
    # A chapter written back earlier carries the part's own heading: it is the anchor next time.
    anchor_pattern = f"(?:{target['anchor']})|^{re.escape(target['part'])}$"
    found = find_anchor(document, anchor_pattern, target.get('until'))
    if not found:
        return None
    anchor, level, chapter = found
    samples = _samples(chapter, document)
    replace_anchor = bool(target.get('replace_anchor'))
    base = level + 1
    if replace_anchor:
        # The anchor sub-chapter is replaced: the drafted part takes its place under its own heading
        # at the anchor's level, with its sub-headings one level below.
        title = _heading_paragraph(anchor, _style_for_level(_heading_levels(document), level), target['part'])
        elements = [title] + render(document, blocks, anchor, base, samples)
    else:
        elements = render(document, blocks, anchor, base, samples)
    body = anchor.getparent()
    # Section breaks inside the chapter stay (page layout); everything else is the old text.
    keep = [e for e in chapter if e.find('.//' + qn('w:sectPr')) is not None]
    for element in chapter:
        if element not in keep:
            body.remove(element)
    position = body.index(anchor) + 1
    if replace_anchor:
        position -= 1
        body.remove(anchor)
    for offset, element in enumerate(elements):
        body.insert(position + offset, element)
    # Headings changed: Word refreshes the table of contents and page numbers when it opens the file.
    settings = document.settings.element
    if settings.find(qn('w:updateFields')) is None:
        settings.append(settings.makeelement(qn('w:updateFields'), {qn('w:val'): 'true'}))
    document.save(str(path))
    return {'location': f"chapter '{_text(anchor)[:60]}'", 'field': target['target'],
            'old': f'{len(chapter) - len(keep)} template element(s)', 'new': f'{len(blocks)} drafted block(s)'}


def write_back(results, out_root, sections, targets, variant_markers=()):
    """Write every configured target into the updated folder. Returns findings.

    results: inplace FileResult list (statuses and outputs are updated here).
    sections: the proposal version's sections (with 'blocks'; figure blocks may carry image_path).
    """
    findings, stale_seen = [], {}
    variant = re.compile('|'.join(variant_markers), re.I) if variant_markers else None
    for target in targets:
        files = [r for r in results if r.status in ('updated', 'retained') and r.output.casefold().endswith('.docx')
                 and re.search(target['file'], r.path, re.I)]
        stale = [r for r in files if variant and variant.search(Path(r.path).stem)]
        files = [r for r in files if r not in stale]
        blocks = part_blocks(sections, target['part'], target.get('subheading'))
        label = target['target']
        if blocks is None or not blocks:
            findings.append(('WARN', 'SOURCE_CONTENT_MISSING',
                             f"{label}: the proposal has no drafted '{target['part']}' content; the template wording "
                             f"was kept and must be reviewed"))
            continue
        written = []
        for result in files:   # every copy that has the anchor (e.g. an org chart filed twice)
            change = write_section(out_root / result.output, target, blocks)
            if change:
                result.status = 'updated'
                result.changes.append(change)
                written.append(result.path)
        if not written:
            where = ', '.join(r.path for r in files) or 'no matching document'
            findings.append(('ERROR', 'TEMPLATE_ANCHOR_MISSING',
                             f"{label}: no heading matching /{target['anchor']}/ in {where}; the drafted "
                             f"'{target['part']}' was not written back"))
            continue
        findings.append(('INFO', 'SECTION_WRITTEN_BACK',
                         f"{label}: '{target['part']}' written into {', '.join(written)}"))
        for result in stale:
            stale_seen.setdefault(result.path, written[0])
    for path, original in stale_seen.items():
        findings.append(('WARN', 'TEMPLATE_VARIANT_STALE',
                         f"{path}: a variant copy of {original}; it was not updated, remove it from the submission folder"))
    return findings
