"""Render an authored technical proposal (DEC-TP-001) into one PDF deliverable and a Word master.

Framework-independent: input is the proposal content (sections with cited blocks) plus facts; the
company standard comes from `config/rejlers_technical_proposal.yaml` and the curated templates.
"""
from __future__ import annotations

import re
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import yaml
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Pt, RGBColor

from .docxkit import clear_body, fill_tokens, open_template, repeat_header_row_at, replace_text
from .table_layout import SHORT_ROW, content_widths, row_height, share_widths, valid_layout

DEFAULT_AUTHORED_CONFIG = Path(__file__).parent / 'config' / 'rejlers_technical_proposal.yaml'
TEMPLATE_KEYS = ('body', 'divider', 'cover', 'standard_content')


def load_authored_config(path=None):
    path = Path(path or DEFAULT_AUTHORED_CONFIG)
    with open(path, encoding='utf-8') as handle:
        config = yaml.safe_load(handle)
    for key in TEMPLATE_KEYS:
        config['templates'][key] = str((path.parent / config['templates'][key]).resolve())
    for key in ('letter', 'org_chart', 'hse_questionnaire', 'submission_layout'):
        if config['templates'].get(key):
            config['templates'][key] = str((path.parent / config['templates'][key]).resolve())
    config['templates']['stamp']['image'] = str((path.parent / config['templates']['stamp']['image']).resolve())
    keys = [section['key'] for section in config['sections']]
    if len(keys) != len(set(keys)):
        raise ValueError(f'{path}: duplicate section keys')
    config['_path'] = str(path)
    return config


def section_label(section):
    number = section.get('number')
    title = section['title'] if section.get('rft') else section['title'].upper()
    return f'{number} {title}' if number else title


def review_units(config):
    """Sections a reviewer approves, in document order: everything except the TOC and pure dividers."""
    excluded = ('toc',) if config.get('rft_driven') else ('toc', 'divider')
    return [(section['key'], section_label(section)) for section in config['sections']
            if section['kind'] not in excluded]


# --- section documents ----------------------------------------------------------------------

# Rejlers house style (company template): Arial, justified body text with
# 6 pt spacing, round bullets on a hanging indent, blue bold uppercase headings, compact tables.
BODY_SPACING = Pt(6)
# RADAI_LAYOUT_GUIDE.md: one clear 12 pt gap between body paragraphs and list items (about 25 pt from one
# bullet to the next). Word adds a paragraph's space after to the next one's space before, LibreOffice
# (the PDF) keeps the larger: 12 pt after and none before gives the same gap in both; text that follows a
# heading or a table keeps 6 pt before.
BODY_AFTER = Pt(12)
# RADAI_LAYOUT_GUIDE.md, from the 57 pt page margin: a bullet at 25 pt with its text at 43 pt (82 / 100 pt
# on the page), level 2 at 36 / 54 pt; a numbered list's number at 18 pt with its text at 36 pt.
BULLET_INDENT, BULLET_HANG = Pt(43), Pt(18)
NUMBER_INDENT = Pt(36)
TABLE_HEADER_FILL = 'DCE6F1'
TABLE_FONT = Pt(10)
MIN_COLUMN_WIDTH = Emu(int(0.45 * 914400))   # about 0.45 inch
LIST_STEP = Pt(11)
ALIGNMENT = {'left': WD_ALIGN_PARAGRAPH.LEFT, 'center': WD_ALIGN_PARAGRAPH.CENTER,
             'right': WD_ALIGN_PARAGRAPH.RIGHT, 'justify': WD_ALIGN_PARAGRAPH.JUSTIFY}
LIST_MARKS = ('\u2022', 'o', '\u25aa')   # \u2022 round bullet, o open circle (guide), \u25aa third level
GENERATED_KINDS = ('cover', 'letter', 'compliance')
SPLIT_SOURCES = ('generated', 'ai', 'client_form')   # written text: its line breaks are paragraph ends


# --- reviewer formatting ----------------------------------------------------------------------
# Blocks keep their plain `text` (traceability, search, validation). Optional formatting set by a
# reviewer in the canvas editor: `runs` (character formatting), `align`, `indent` {left, first} in
# points; bullets: `markers` ('bullet'|'number'), `levels` (0-2), `item_runs`; tables: `header`,
# `column_runs`, `cell_runs` {"row:column": runs}.

def _shade_run(run, fill):
    properties = run._r.get_or_add_rPr()
    shading = OxmlElement('w:shd')
    shading.set(qn('w:val'), 'clear')
    shading.set(qn('w:color'), 'auto')
    shading.set(qn('w:fill'), fill.lstrip('#'))
    properties.append(shading)


def _write_runs(paragraph, text, runs=None, *, upper=False, bold=None, size=None, color=None):
    for item in runs or [{'text': text}]:
        run = paragraph.add_run(item['text'].upper() if upper else item['text'])
        if bold or item.get('bold'):
            run.bold = True
        if item.get('italic'):
            run.italic = True
        if item.get('underline'):
            run.underline = True
        if item.get('strike'):
            run.font.strike = True
        if item.get('font'):
            run.font.name = item['font']
            run._r.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'), item['font'])
        if item.get('size') or size:
            run.font.size = Pt(item.get('size') or size.pt)
        if item.get('color'):
            run.font.color.rgb = RGBColor.from_string(item['color'].lstrip('#'))
        elif color is not None:
            run.font.color.rgb = color
        if item.get('highlight'):
            _shade_run(run, item['highlight'])
    return paragraph


def _format(paragraph, block):
    if block and block.get('align') in ALIGNMENT:
        paragraph.alignment = ALIGNMENT[block['align']]
    for key in ('space_before', 'space_after'):   # points; template layouts (signature block) or the reviewer
        if block and isinstance(block.get(key), (int, float)):
            setattr(paragraph.paragraph_format, key, Pt(block[key]))
    if block and isinstance(block.get('line_spacing'), (int, float)):   # a multiple, as Word's 1.0 / 1.15 / 1.5
        paragraph.paragraph_format.line_spacing = float(block['line_spacing'])
    indent = (block or {}).get('indent') or {}
    if indent:
        paragraph.paragraph_format.left_indent = Pt(indent.get('left') or 0)
        paragraph.paragraph_format.first_line_indent = Pt(indent.get('first') or 0)
    return paragraph


def _arial_numbering(document):
    """Heading numbers inherit the theme font (a serif) unless the numbering level names one."""
    try:
        numbering = document.part.numbering_part.element
    except (KeyError, NotImplementedError):
        return
    for level in numbering.iter(qn('w:lvl')):
        if (level.find(qn('w:numFmt')) is not None
                and level.find(qn('w:numFmt')).get(qn('w:val')) == 'bullet'):
            continue
        rpr = level.find(qn('w:rPr'))
        if rpr is None:
            rpr = OxmlElement('w:rPr')
            level.append(rpr)
        fonts = rpr.find(qn('w:rFonts'))
        if fonts is None:
            fonts = OxmlElement('w:rFonts')
            rpr.insert(0, fonts)
        for attribute in ('w:asciiTheme', 'w:hAnsiTheme', 'w:cstheme', 'w:eastAsiaTheme'):
            fonts.attrib.pop(qn(attribute), None)  # theme fonts override the named font
        for attribute in ('w:ascii', 'w:hAnsi', 'w:cs'):
            fonts.set(qn(attribute), 'Arial')
        for size in ('w:sz', 'w:szCs'):  # the number takes the heading's own size
            for element in rpr.findall(qn(size)):
                rpr.remove(element)


def _body_document(config, quote_ref):
    document = open_template(config['templates']['body'])
    clear_body(document)
    replace_text(document, config['templates']['quote_token'], quote_ref)
    _arial_numbering(document)
    return document


def _style(document, *names):
    available = {style.name for style in document.styles}
    return next((name for name in names if name in available), None)


def _heading_color(document):
    try:
        color = document.styles['Heading 1'].font.color
        return color.rgb if color is not None and color.type is not None else None
    except KeyError:
        return None


def _spacing(paragraph, before=BODY_SPACING, after=BODY_SPACING):
    paragraph.paragraph_format.space_before = before
    paragraph.paragraph_format.space_after = after
    return paragraph


def _body(document, text, block=None, before=BODY_SPACING, after=BODY_SPACING):
    paragraph = _spacing(document.add_paragraph(), before, after)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    _write_runs(paragraph, text, (block or {}).get('runs'))
    return _format(paragraph, block)


def _plain_heading(document, text, size=12, block=None):
    paragraph = _spacing(document.add_paragraph(), Pt(12), BODY_SPACING)
    color = _heading_color(document) or RGBColor(0x00, 0x00, 0xFF)
    _write_runs(paragraph, text, (block or {}).get('runs'), upper=True, bold=True, size=Pt(size), color=color)
    paragraph.paragraph_format.keep_with_next = True
    return _format(paragraph, block)


def _heading(document, text, level, numbered, block=None):
    style = _style(document, f'Heading {level}') if numbered else None
    if style:
        paragraph = document.add_paragraph(style=style)
        _write_runs(paragraph, text, (block or {}).get('runs'), upper=True)
        paragraph.paragraph_format.keep_with_next = True
        if level >= 3:  # the template indents Heading 3; the baseline starts it at the margin
            paragraph.paragraph_format.left_indent = Pt(0)
            paragraph.paragraph_format.first_line_indent = Pt(0)
        return _format(paragraph, block)
    return _plain_heading(document, text, 13 if level == 1 else 11, block)


def _bullets(document, items, block=None, before=BODY_SPACING):
    block = block or {}
    markers, levels, item_runs = block.get('markers') or [], block.get('levels') or [], block.get('item_runs') or []
    counters = [0, 0, 0]
    for index, item in enumerate(items):
        level = levels[index] if index < len(levels) else 0
        numbered = (markers[index] if index < len(markers) else 'bullet') == 'number'
        counters[level] += 1
        for deeper in range(level + 1, len(counters)):
            counters[deeper] = 0
        mark = f'{counters[level]}.' if numbered else LIST_MARKS[level]
        paragraph = document.add_paragraph()
        paragraph.alignment = ALIGNMENT.get(block.get('align'), WD_ALIGN_PARAGRAPH.JUSTIFY)
        layout = paragraph.paragraph_format
        indent = (NUMBER_INDENT if numbered else BULLET_INDENT) + LIST_STEP * level
        layout.left_indent, layout.first_line_indent = indent, -BULLET_HANG
        layout.tab_stops.add_tab_stop(indent)
        _spacing(paragraph, before if index == 0 else Pt(0), BODY_AFTER)   # the guide's gap, as between paragraphs
        paragraph.add_run(mark + '\t')
        _write_runs(paragraph, item, item_runs[index] if index < len(item_runs) else None)


def _anchor_to_page_bottom(document, paragraph):
    """Place the paragraph in a frame at the foot of the text area (a form's fixed signature
    area). Consecutive paragraphs with the same frame properties form one frame."""
    properties = paragraph._p.get_or_add_pPr()
    frame = OxmlElement('w:framePr')
    frame.set(qn('w:w'), str(int(_usable_width(document)) // 635))   # EMU -> twips
    frame.set(qn('w:wrap'), 'around')
    frame.set(qn('w:hAnchor'), 'margin')
    frame.set(qn('w:vAnchor'), 'margin')
    frame.set(qn('w:xAlign'), 'left')
    frame.set(qn('w:yAlign'), 'bottom')
    # Schema order: pStyle, keepNext, keepLines, pageBreakBefore, framePr, ...
    leading = [child for child in properties if child.tag in
               {qn('w:pStyle'), qn('w:keepNext'), qn('w:keepLines'), qn('w:pageBreakBefore')}]
    properties.insert(properties.index(leading[-1]) + 1 if leading else 0, frame)
    return paragraph


def _usable_width(document):
    section = document.sections[-1]
    try:
        return section.page_width - section.left_margin - section.right_margin
    except TypeError:
        return Emu(int(6.3 * 914400))


def _column_widths(document, columns, rows, width):
    """Widths from the content (table_layout: whole words, short index columns); at least MIN_COLUMN_WIDTH."""
    texts = [[str(value) for value in list(row)[:width] + [''] * (width - len(row))] for row in rows]
    titles = [str(value) for value in list(columns) + [''] * (width - len(columns))] if columns else []
    floor = min(int(MIN_COLUMN_WIDTH) // 635 + 1, int(_usable_width(document)) // 635 // width)
    return [Emu(value * 635) for value in content_widths(titles, texts, int(_usable_width(document)) // 635, floor)]


def _form_table(document, block):
    """A client form's table with its own merged cells and shading (rich_blocks prints both layouts)."""
    from .rich_blocks import block_elements, merged_table, table_element, w

    element = table_element(merged_table(block, int(_usable_width(document)) // 635)['rich'], block_elements)
    style = _style(document, 'Table Grid')
    if style is not None:
        element.find(f'{w("tblPr")}/{w("tblStyle")}').set(w('val'), style.style_id)
    for run in element.iter(w('r')):
        properties = run.find(w('rPr'))
        if properties is None:
            properties = OxmlElement('w:rPr')
            run.insert(0, properties)
        size = OxmlElement('w:sz')
        size.set(qn('w:val'), str(int(TABLE_FONT.pt * 2)))
        properties.append(size)
    document.element.body.sectPr.addprevious(element)
    _spacing(document.add_paragraph(), Pt(0), Pt(4))


def _fix_widths(table, widths, merged_rows=0):
    """Fixed layout with grid and cell widths: LibreOffice and Word both honour the grid.
    The first `merged_rows` rows are one cell spanning the full width."""
    properties = table._tbl.tblPr
    layout = properties.find(qn('w:tblLayout'))
    if layout is None:
        layout = OxmlElement('w:tblLayout')
        properties.append(layout)
    layout.set(qn('w:type'), 'fixed')
    for column, width in zip(table.columns, widths):
        column.width = width
    for index, row in enumerate(table.rows):
        if index < merged_rows:
            row.cells[0].width = Emu(sum(int(width) for width in widths))
            continue
        for cell, width in zip(row.cells, widths):
            cell.width = width


def _shade(cell, fill):
    properties = cell._tc.get_or_add_tcPr()
    shading = OxmlElement('w:shd')
    shading.set(qn('w:val'), 'clear')
    shading.set(qn('w:color'), 'auto')
    shading.set(qn('w:fill'), fill)
    properties.append(shading)


def _cell_text(cell, text, bold=False, runs=None, *, definition=False, first=False):
    cell.text = ''
    paragraph = cell.paragraphs[0]
    gap = Pt(6) if definition else Pt(2)
    _spacing(paragraph, Pt(0) if definition and first else gap, gap)
    _write_runs(paragraph, str(text), runs, bold=bold or None, size=Pt(11) if definition else TABLE_FONT)


def _definition_table(table):
    properties = table._tbl.tblPr
    indent = OxmlElement('w:tblInd')
    indent.set(qn('w:type'), 'dxa')
    indent.set(qn('w:w'), '380')  # start the terms 19 pt in from the body margin
    properties.append(indent)
    margins = OxmlElement('w:tblCellMar')
    for side in ('top', 'left', 'bottom', 'right'):
        margin = OxmlElement(f'w:{side}')
        margin.set(qn('w:type'), 'dxa')
        margin.set(qn('w:w'), '0')
        margins.append(margin)
    properties.append(margins)


def _table(document, columns, rows, block=None):
    """`banner` ([[label, value]…]) adds full-width rows above the header (the qualification
    tables' RFT No / RFT Title); `widths` are column shares in percent; `header_shade: False`
    keeps the header row white and centred, as the company form does."""
    block = block or {}
    if valid_layout(block.get('cell_layout'), rows):
        return _form_table(document, block)
    header = block.get('header', True) is not False and bool(columns)   # no titles: no (blank) header row
    banner = [line for line in block.get('banner') or [] if isinstance(line, (list, tuple)) and len(line) == 2]
    column_runs, cell_runs = block.get('column_runs') or [], block.get('cell_runs') or {}
    width = max([len(columns)] + [len(row) for row in rows]) or 1
    definition = block.get('table_layout') == 'definitions' and width == 3 and not header
    # Full-width rows above the column header (e.g. "RFT No: ..." / "RFT Title: ..."), as in the
    # approved qualification statement layout.
    captions = [str(text) for text in block.get('caption_rows') or [] if str(text).strip()]
    table = document.add_table(rows=len(captions) + (1 if header else 0), cols=width)
    style = _style(document, 'Normal Table' if definition else 'Table Grid')
    if style:
        table.style = style
    table.alignment = WD_TABLE_ALIGNMENT.LEFT if definition else WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    shares = block.get('column_shares') or []   # fixed proportions (company forms), else by content
    if definition:
        widths = [Pt(117), Pt(18), _usable_width(document) - Pt(154)]
        _definition_table(table)
    elif len(shares) == width and all(isinstance(value, (int, float)) and value > 0 for value in shares):
        total = _usable_width(document)
        widths = [Emu(int(total * value / sum(shares))) for value in shares]
        if block.get('source') == 'client_form':   # wide enough for the words of each column
            widths = [Emu(value * 635) for value in share_widths(shares, rows, int(total) // 635)]
    else:
        widths = _column_widths(document, columns if header else [], rows, width)
    fill = block.get('header_fill', TABLE_HEADER_FILL)   # a falsy value: unshaded header (company forms)
    if header:
        for index, (cell, text) in enumerate(zip(table.rows[len(captions)].cells, columns + [''] * (width - len(columns)))):
            _cell_text(cell, text, bold=True, runs=column_runs[index] if index < len(column_runs) else None)
            if fill:
                _shade(cell, fill)
            if block.get('header_align') in ALIGNMENT:
                cell.paragraphs[0].alignment = ALIGNMENT[block['header_align']]
    for row_index in range(len(captions) + (1 if header else 0)):   # repeated on every page
        repeat_header_row_at(table, row_index)
    for row_index, row in enumerate(rows):
        cells = table.add_row().cells
        for column, (cell, text) in enumerate(zip(cells, list(row) + [''] * (width - len(row)))):
            _cell_text(cell, text, runs=cell_runs.get(f'{row_index}:{column}'), definition=definition, first=not row_index)
    if not definition:   # a row stays whole unless it is so tall that a large blank would be left
        sizes = [int(value) // 635 for value in widths]
        for row, texts in zip(table.rows[len(captions) + (1 if header else 0):], rows):
            if row_height([str(value) for value in texts], sizes) <= SHORT_ROW:
                row._tr.get_or_add_trPr().append(OxmlElement('w:cantSplit'))
    _fix_widths(table, widths)
    for index, caption in enumerate(captions):   # merged after the widths are set: spans add up
        cells = table.rows[index].cells
        merged = cells[0].merge(cells[-1]) if width > 1 else cells[0]
        _cell_text(merged, caption, bold=True)
    if not definition:
        _spacing(document.add_paragraph(), Pt(0), Pt(4))
    return table


def write_blocks(document, blocks, *, numbered):
    flowing = False   # the last block printed body text: the next needs no space before (BODY_AFTER)
    page_before = False   # the last block was one of the client's own form pages
    for block in blocks:
        kind = block.get('type')
        before = Pt(0) if flowing else BODY_SPACING
        # Older saved qualification workspaces anchored the complete signatory block to the
        # page bottom. Render that legacy metadata in normal flow: the prompt follows the table,
        # and the writable signing space belongs between the prompt and printed signatory.
        if kind == 'paragraph' and block.get('anchor') == 'page_bottom':
            block = {key: value for key, value in block.items() if key != 'anchor'}
            block.setdefault('space_before', 12 if str(block.get('text') or '').strip() == 'Signed by:' else 48)
        intro = {key: block[key] for key in ('runs', 'align', 'indent') if key in block}
        if kind == 'part' and block.get('hidden'):
            continue   # the part carries its own title (e.g. the Qualification Statement)
        if kind == 'part':
            _heading(document, block['text'], 1, numbered, block if block.get('runs') or block.get('align') else None)
        elif kind == 'heading':
            _heading(document, block['text'], int(block.get('level') or 2), numbered, block)
        elif kind == 'paragraph' and block.get('text') == '\f':
            document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)   # the tailored writer's page break
        elif kind == 'paragraph' and block.get('text') and block.get('source') in SPLIT_SOURCES:
            # Generated text and client forms: each printed line is a paragraph of its own (a line break
            # inside a justified paragraph stretches the line, and the lines lose the guide's spacing).
            for index, line in enumerate(line for line in block['text'].split('\n') if line.strip()):
                _body(document, line, block, before if index == 0 else Pt(0), BODY_AFTER)
        elif kind == 'paragraph' and block.get('text'):
            _body(document, block['text'], block, before, BODY_AFTER)   # a reviewer's own "\n" is a line break
        elif kind == 'paragraph':
            _format(_spacing(document.add_paragraph()), block)   # a blank line the reviewer added
        elif kind == 'bullets' and block.get('items'):
            if block.get('text'):
                _body(document, block['text'], intro, before, BODY_AFTER)
            _bullets(document, block['items'], block, Pt(0) if block.get('text') else before)
        elif kind == 'table' and block.get('rows'):
            if block.get('text'):
                _body(document, block['text'], intro, before, BODY_AFTER)
            _table(document, list(block.get('columns') or []), block['rows'], block)
        elif kind == 'figure':
            _figure(document, block, follows=page_before)
        elif kind == 'placeholder':
            paragraph = _spacing(document.add_paragraph())
            run = paragraph.add_run(block['text'])
            run.italic = True
        page_before = kind == 'figure' and bool(block.get('form_page'))
        flowing = ((kind == 'paragraph' and str(block.get('text') or '').strip() not in ('', '\f')
                    and not block.get('anchor')) or (kind == 'bullets' and bool(block.get('items'))))


def _figure(document, block, follows=False):
    """A tender figure as issued (DEC-TP-001): picture, caption and its tender source.

    `image_path` is attached at render time from the tender file; without it the caption and
    source are kept with a note, so the reviewer sees what is missing.
    """
    section = document.sections[-1]
    width = section.page_width - section.left_margin - section.right_margin
    image = block.get('image_path')
    if block.get('form_page') and image and Path(image).exists():   # the client's own form page: no caption
        from PIL import Image

        with Image.open(image) as picture:
            ratio = picture.height / max(1, picture.width)
        room = (section.page_height - section.top_margin - section.bottom_margin) * (0.95 if follows else 0.8)
        paragraph = _spacing(document.add_paragraph(), Pt(0), Pt(0))
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.page_break_before = follows
        paragraph.add_run().add_picture(str(image), width=Emu(int(min(width, room / ratio))))
        return
    if image and Path(image).exists():
        from PIL import Image

        with Image.open(image) as picture:
            ratio = picture.height / max(1, picture.width)
        height_limit = (section.page_height - section.top_margin - section.bottom_margin) * 0.7
        shown = min(width, int(height_limit / ratio)) if ratio else width
        paragraph = _spacing(document.add_paragraph(), Pt(6), Pt(2))
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.keep_with_next = True
        paragraph.add_run().add_picture(str(image), width=Emu(int(shown)))
    else:
        paragraph = _spacing(document.add_paragraph(), Pt(6), Pt(2))
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        note = paragraph.add_run('[Insert the tender figure]')
        note.italic = True
    # The caption only: file names and source references are never printed (RADAI_PROPOSAL_RULES §8);
    # the figure's source stays on the block for the review screen.
    caption = _spacing(document.add_paragraph(), Pt(2), Pt(8))
    caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
    caption.add_run(str(block.get('text') or '')).bold = True


def contents_entries(blocks):
    """(number, title, level) for each part and heading, numbered as the heading styles number them."""
    counters, entries = [0, 0, 0], []
    for block in blocks or []:
        if block.get('type') == 'part':
            level = 1
        elif block.get('type') == 'heading':
            level = max(1, min(3, int(block.get('level') or 2)))
        else:
            continue
        counters[level - 1] += 1
        for deeper in range(level, 3):
            counters[deeper] = 0
        title = ' '.join(str(block.get('text') or '').split()).upper()
        if title:
            entries.append(('.'.join(str(value) for value in counters[:level]), title, level))
    return entries


CONTENTS_CHAPTER_BEFORE = Pt(8)   # space above a chapter line (1, 2, 3 ...)
CONTENTS_LINE_AFTER = Pt(4)       # space below every line, so the list stays readable


def _contents(document, title, entries, pages):
    """A section's own table of contents (as in the baseline method statement), then a page break.
    Lines are spaced for reading; a long list continues on the next page (never squeezed onto one)."""
    for index, text in enumerate((title, 'TABLE OF CONTENTS')):
        paragraph = _spacing(document.add_paragraph(), Pt(0 if not index else 14), Pt(0 if not index else 13))
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
        run = paragraph.add_run(text)
        run.bold, run.font.size = True, Pt(14)
        run.font.color.rgb = _heading_color(document) or RGBColor(0x00, 0x00, 0xFF)
    width = _usable_width(document)
    for index, (number, text, level) in enumerate(entries):
        paragraph = _spacing(document.add_paragraph(), CONTENTS_CHAPTER_BEFORE if level == 1 and index else Pt(0),
                             CONTENTS_LINE_AFTER)
        layout = paragraph.paragraph_format
        layout.left_indent = Pt(12 * (level - 1))
        layout.tab_stops.add_tab_stop(Pt(12 * (level - 1) + 36))
        layout.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
        page = (pages or {}).get(index)
        run = paragraph.add_run(f'{number}\t{text}\t{page or ""}')
        run.font.size = Pt(9 if level > 1 else 10)
        run.bold = level == 1
    document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


def _has_contents(section, content):
    return bool(section.get('contents_title') and section.get('numbered_headings')
                and len(contents_entries((content or {}).get('blocks'))) >= 3)


def section_document(config, section, content, quote_ref, path, pages=None):
    # The section title is carried by its divider page (PDF) and section heading (Word master).
    document = _body_document(config, quote_ref)
    # The RFT applicability is stated in the section's own text (with its basis), not as a drafting label.
    if _has_contents(section, content):
        _contents(document, section['contents_title'], contents_entries(content.get('blocks')), pages)
    write_blocks(document, content.get('blocks') or [], numbered=bool(section.get('numbered_headings')))
    document.save(str(path))
    return path


def heading_pages(pdf, entries):
    """{entry index: page number} where each contents entry's heading starts (first match after
    the contents pages, in order). Text is compared without spaces or punctuation, so wrapped
    headings and heading numbers do not matter."""
    import pymupdf

    def key(text):
        return re.sub(r'[^A-Z0-9]', '', text.upper())

    with pymupdf.open(str(pdf)) as document:
        texts = [key(page.get_text()) for page in document]
    if not entries:
        return {}
    last = key(entries[-1][1])[:40]
    start = next((index + 1 for index, text in enumerate(texts) if last and last in text), 0)
    pages, cursor = {}, start
    for index, (_, title, _) in enumerate(entries):
        wanted = key(title)[:40]
        found = next((page for page in range(cursor, len(texts)) if wanted and wanted in texts[page]), None)
        if found is not None:
            pages[index] = found + 1
            cursor = found
    return pages


def _paged_section_document(config, section, content, quote_ref, path, converter):
    """Write the section; when it has its own contents, render once to find the heading pages."""
    path = section_document(config, section, content, quote_ref, path)
    if not _has_contents(section, content):
        return path
    entries = contents_entries(content.get('blocks'))
    try:
        # A long contents list continues on the next page; the numbers are found after it.
        pages = heading_pages(converter.to_pdf(path), entries)
    except Exception:   # a converter problem must not stop the build; the contents keep no numbers
        return path
    return section_document(config, section, content, quote_ref, path, pages=pages)


def cover_document(config, facts, path):
    result = fill_tokens(config['templates']['cover'], path, {
        'quote_ref': facts['quote_ref'], 'tender_title': facts['tender_title'].upper(),
        'rft_number': facts.get('rft_number') or 'TO BE CONFIRMED', 'revision_line': facts['revision_line'],
        'client': facts['client'].upper(),
    })
    if facts.get('archive_draft'):
        from docx import Document

        document = Document(path)
        cover = document.sections[0]
        header = cover.first_page_header if cover.different_first_page_header_footer else cover.header
        header.add_paragraph('CONTROLLED INTERNAL DRAFT')
        document.save(path)
    cover_logos(config, facts, path)
    return result


class TemplateChanged(ValueError):
    """A Rejlers template file differs from the approved one: the build stops."""


def verify_template(config):
    """The Rejlers template is constant for every client; the tender changes only content, order,
    titles and the file split. A template file that differs from its approved digest fails the build."""
    import hashlib

    approved = config['templates'].get('approved_sha256') or {}
    changed = []
    for key, digest in approved.items():
        path = config['templates'].get(key)
        if path and hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
            changed.append(f'{key} ({Path(path).name})')
    if changed:
        raise TemplateChanged(f"Rejlers template changed: {', '.join(changed)}; the build stops until the "
                              f"approved template is restored or the change is approved.")


def uae_tender(facts, config=None):
    """The ICV (UAE In-Country Value) logo belongs to UAE tenders only: the client's country (its
    settings, else the CRM record) is the UAE. An unknown country keeps the template as it is."""
    country = str(client_profile(facts, config).get('country') or facts.get('client_country') or '').strip()
    return not country or bool(
        re.fullmatch(r'(?:the\s+)?(?:UAE|U\.A\.E\.?|United\s+Arab\s+Emirates)', country, re.I))


def cover_logos(config, facts, path):
    """Remove the template's ICV logo from the cover of a non-UAE tender; the rest of the Rejlers
    cover design is unchanged."""
    name = config['templates'].get('cover_icv_picture')
    if not name or uae_tender(facts, config):
        return
    from docx import Document

    document = Document(path)
    removed = False
    for drawing in list(document.element.body.iter(qn('w:drawing'))):
        if any(pr.get('name') == name for pr in drawing.iter(qn('wp:docPr'))):
            drawing.getparent().remove(drawing)
            removed = True
    if removed:
        document.save(path)


def _validity_sentence(facts):
    """The offer validity the tender states; a tailored proposal without one gets an open field for a
    person to fill in (RADAI_PROPOSAL_RULES §7), never a vague sentence."""
    validity = facts.get('validity_days')
    if validity:
        return f'Our offer is valid for {validity} days from the Technical Bid Submission date.'
    if facts.get('_tailored'):
        return 'Our offer is valid for [Insert offer validity period] from the Technical Bid Submission date.'
    return 'Our offer is valid for the period required by the tender.'


TALL_HEADING_LINES = 7   # addressee + subject lines from which the letter page has one line less
_ADDRESS_CHARS, _SUBJECT_CHARS = 60, 50   # characters per line of the template's "To:" and "Subject:" cells


def tall_heading(facts):
    """True when the letter heading (the addressee under "To:" and the subject in capitals) takes so
    many lines that the full letter body and signature no longer fit on the letter page."""
    address = str(facts.get('addressee') or '')
    if not address or address.startswith('['):   # no named addressee: the template's contact fields
        address = '\n'.join(str(facts.get(key) or '') for key in ('contact_person', 'contact_details', 'contact_email'))
    lines = sum(max(1, -(-len(line) // _ADDRESS_CHARS)) for line in address.split('\n') if line.strip())
    lines += max(1, -(-len(str(facts.get('tender_title') or '')) // _SUBJECT_CHARS))
    return lines >= TALL_HEADING_LINES


def _letter_texts(config, facts):
    """The letter's paragraphs: the compact form (one line shorter tender paragraph) under a tall heading."""
    letter = config['letter']
    if facts.get('_tailored') and letter.get('compact_paragraphs') and tall_heading(facts):
        return letter['compact_paragraphs']
    return letter['paragraphs']


def _letter_paragraphs(config, facts):
    validity_sentence = _validity_sentence(facts)
    return [text.format(tender_title=facts['tender_title'], validity_sentence=validity_sentence)
            for text in _letter_texts(config, facts)]


def _keep_signature_together(document):
    """The closing, signatory name and titles stay on one page (Rev 26 left one title on page 3)."""
    paragraphs = document.paragraphs
    start = next((index for index, paragraph in enumerate(paragraphs)
                  if re.match(r'\s*(?:yours (?:sincerely|faithfully)|sincerely yours)\b', paragraph.text, re.I)), None)
    if start is None:
        return
    # The last body paragraph (and the empty line under it) goes with the closing: the signature is
    # never printed on a page of its own.
    body = next((index for index in range(start - 1, -1, -1) if paragraphs[index].text.strip()), start)
    block = paragraphs[body:]
    last = max((index for index, paragraph in enumerate(block) if paragraph.text.strip()), default=0)
    for paragraph in block[:last + 1]:
        paragraph.paragraph_format.keep_together = True
        paragraph.paragraph_format.keep_with_next = paragraph is not block[last]


def _set_greeting(document, greeting):
    """The template's generic greeting ("Dear Sir/Madam,") becomes the addressee's greeting, when one
    is known; the paragraph keeps its own runs and formatting."""
    from .template_edits import _GENERIC_GREETING

    if not greeting:
        return
    for paragraph in document.paragraphs:
        if _GENERIC_GREETING.fullmatch(' '.join(paragraph.text.split())):
            runs = [run for run in paragraph.runs if run.text]
            if runs:
                runs[0].text = greeting
                for run in runs[1:]:
                    run.text = ''
            return


def _letter_line_breaks(document):
    """A filled value with several lines (the addressee) prints them as line breaks."""
    from copy import deepcopy

    for node in list(document.element.body.iter(qn('w:t'))):
        if '\n' not in (node.text or ''):
            continue
        run = node.getparent()
        lines = node.text.split('\n')
        node.text = lines[0]
        anchor = run
        for line in lines[1:]:
            new = deepcopy(run)
            for child in list(new):
                if child.tag != qn('w:rPr'):
                    new.remove(child)
            new.append(new.makeelement(qn('w:br'), {}))
            text = new.makeelement(qn('w:t'), {'{http://www.w3.org/XML/1998/namespace}space': 'preserve'})
            text.text = line
            new.append(text)
            anchor.addnext(new)
            anchor = new


def _trailing_breaks(document):
    """Line breaks left at the end of a header table cell by template fields filled with nothing
    (the addressee's own lines replace "Details" and "Email") print no empty lines."""
    for paragraph in (p for table in document.tables for row in table.rows for cell in row.cells
                      for p in cell.paragraphs):
        nodes = [node for node in paragraph._p.iter() if node.tag in (qn('w:t'), qn('w:br'))]
        while nodes and (nodes[-1].tag == qn('w:br') or not (nodes[-1].text or '').strip()):
            node = nodes.pop()
            if node.tag == qn('w:br'):
                node.getparent().remove(node)
            elif node.text:
                break   # spaces only: kept as written


def _signing_fields(document, config, pictures=False):
    """The covering letter's signing gap (between "Yours sincerely," and the signatory's name) holds
    the signature and company stamp fields, as the Rejlers letters do. With `pictures` the build
    puts a fixed signing box there (the stored picture when switched ON, empty when OFF), which
    fills the gap itself (no empty lines around it), so the signatory block stays on the page."""
    settings = config.get('submission_fields') or {}
    fields = '   '.join(value for value in (settings.get('signature'), settings.get('stamp')) if value)
    name = str(config['company'].get('signatory') or '').strip()
    if not fields or not name:
        return
    for paragraph in document.paragraphs:
        text = paragraph.text
        if not re.match(r'\s*yours\s+(?:sincerely|faithfully)', text, re.I) or name not in text:
            continue
        node = next((t for t in paragraph._p.iter(qn('w:t')) if name in (t.text or '')), None)
        if node is None:
            return
        gap, lead, inside = [], [], False
        for element in paragraph._p.iter():   # the empty lines between the closing and the name
            if element is node:
                break
            if element.tag == qn('w:t') and re.match(r'\s*yours', element.text or '', re.I):
                inside = True
            elif element.tag == qn('w:br'):
                (gap if inside else lead).append(element)
        for item in gap + (lead if pictures else []):   # with pictures: the empty paragraph above is the gap
            item.getparent().remove(item)
        text = node.makeelement(qn('w:t'), {'{http://www.w3.org/XML/1998/namespace}space': 'preserve'})
        text.text = fields
        # in the name's own run (its formatting): empty line(s), the fields, then the name
        for element in [node.makeelement(qn('w:br'), {}) for _ in range(1 if pictures else 2 if gap else 1)] + [
                text, node.makeelement(qn('w:br'), {})]:
            node.addprevious(element)
        return


PICTURE_MARK = '{}'   # a picture field's place in printed text (private-use characters)


def fill_plain_blocks(blocks, texts, pictures):
    """Copies of drafted blocks with the fields the build fills itself: `texts` (field → value) and
    picture fields (signature, stamp) marked for `place_field_pictures`. Stored blocks keep their
    fields. Returns (blocks, {marker: field})."""
    marks = {PICTURE_MARK.format(index): field for index, field in enumerate(pictures)}
    if not texts and not marks:
        return blocks, marks

    def fix(value):
        if not isinstance(value, str):
            return value
        for field, filled in texts.items():
            value = value.replace(field, filled)
        for mark, field in marks.items():
            value = value.replace(field, mark)
        return value

    out = []
    for block in blocks or []:
        block = dict(block)
        if 'text' in block:
            block['text'] = fix(block['text'])
        if block.get('items'):
            block['items'] = [fix(item) for item in block['items']]
        if block.get('rows'):
            block['rows'] = [[fix(cell) for cell in row] for row in block['rows']]
        if block.get('columns'):
            block['columns'] = [fix(cell) for cell in block['columns']]
        if block.get('runs'):
            block['runs'] = [{**run, 'text': fix(run.get('text'))} for run in block['runs']]
        if block.get('cell_runs'):
            block['cell_runs'] = {key: [{**run, 'text': fix(run.get('text'))} for run in runs]
                                  for key, runs in block['cell_runs'].items()}
        out.append(block)
    return out, marks


def place_field_pictures(path, pictures, marks=None, texts=None):
    """A generated Word file with its picture fields (the field text or its marker) replaced by the
    stored picture ({field: (image path, width cm)}) and text fields by their values."""
    from docx import Document
    from PIL import Image

    keys = {field: field for field in pictures}
    keys.update({mark: field for mark, field in (marks or {}).items() if field in pictures})
    texts = texts or {}
    if not keys and not texts:
        return
    document = Document(str(path))
    changed = False
    split = re.compile('(' + '|'.join(re.escape(key) for key in keys) + ')') if keys else None
    for node in list(document.element.body.iter(qn('w:t'))):
        text = node.text or ''
        for field, value in texts.items():
            if field in text:
                text, changed = text.replace(field, value), True
        node.text = text
        if not split or not split.search(text):
            continue
        changed = True
        anchor = node
        for index, piece in enumerate(split.split(text)):
            if piece in keys:
                image, width_cm = pictures[keys[piece]]
                with Image.open(image) as picture:
                    ratio = picture.height / picture.width
                width = int(float(width_cm) * 360000)
                element = node.makeelement(qn('w:drawing'), {})
                element.append(document.part.new_pic_inline(str(image), width, int(width * ratio)))
            elif piece:
                element = node.makeelement(qn('w:t'), {'{http://www.w3.org/XML/1998/namespace}space': 'preserve'})
                element.text = piece
            else:
                continue
            anchor.addnext(element)
            anchor = element
        node.getparent().remove(node)
    if changed:
        document.save(str(path))


def _single_blank_lines(document, pictures=False):
    """Body lines left empty (a shorter letter body) never stack up: one empty line between paragraphs.
    With stored signing `pictures` an empty paragraph also drops its line breaks (one line each), so
    the signed letter keeps to one page."""
    previous_blank = False
    for paragraph in list(document.paragraphs):
        blank = not paragraph.text.strip() and not list(paragraph._p.iter(qn('w:drawing')))
        if blank and previous_blank:
            paragraph._p.getparent().remove(paragraph._p)
            continue
        if blank and pictures:
            for item in list(paragraph._p.iter(qn('w:br'))):
                item.getparent().remove(item)
        previous_blank = blank


def template_letter_blocks(config, facts):
    """The covering letter filled into the Rejlers letter template, as rich blocks that keep the
    template's own layout (borderless From/To table, bold labels, underlined subject), for renderers
    that print blocks. None when the configuration has no letter template."""
    if not (config.get('rft_driven') and config['templates'].get('letter')):
        return None
    import tempfile

    from docx import Document

    from .rich_blocks import RichBlockError, element_blocks

    with tempfile.TemporaryDirectory() as folder:
        path = letter_document(config, facts, str(Path(folder) / 'letter.docx'))
        document = Document(path)
        try:
            blocks = element_blocks([element for element in document.element.body if element.tag != qn('w:sectPr')])
        except RichBlockError:
            return None
    _style_spacing(document, blocks)
    _drop_foreign_styles(blocks, config['templates'].get('letter'), config['templates'].get('body'))
    while blocks and blocks[-1]['type'] == 'paragraph' and not blocks[-1]['text'].strip():
        blocks.pop()
    return blocks


PPR_AFTER = {'spacing': ['ind', 'contextualSpacing', 'mirrorIndents', 'suppressOverlap', 'jc', 'textDirection',
                         'textAlignment', 'textboxTightWrap', 'outlineLvl', 'divId', 'cnfStyle', 'rPr'],
             'ind': ['contextualSpacing', 'mirrorIndents', 'suppressOverlap', 'jc', 'textDirection',
                     'textAlignment', 'textboxTightWrap', 'outlineLvl', 'divId', 'cnfStyle', 'rPr']}


def _style_spacing(document, blocks):
    """Paragraph spacing and indents that come from the source document's styles are written into
    each block, so the text keeps its layout when printed in a document whose styles differ."""
    from lxml import etree

    from .rich_blocks import W_NS, _parse_props

    styles = document.styles.element
    by_id = {style.get(qn('w:styleId')): style for style in styles.findall(qn('w:style'))}
    defaults = styles.find(f"{qn('w:docDefaults')}/{qn('w:pPrDefault')}/{qn('w:pPr')}")
    default_id = next((key for key, style in by_id.items() if style.get(qn('w:type')) == 'paragraph'
                       and style.get(qn('w:default')) in ('1', 'true')), 'Normal')

    def resolved(style_id):
        chain = []
        while style_id in by_id and by_id[style_id] not in chain:
            chain.append(by_id[style_id])
            based = by_id[style_id].find(qn('w:basedOn'))
            style_id = based.get(qn('w:val')) if based is not None else None
        values = {}
        for ppr in [defaults] + [style.find(qn('w:pPr')) for style in reversed(chain)]:
            for tag in ('spacing', 'ind'):
                node = ppr.find(qn(f'w:{tag}')) if ppr is not None else None
                if node is not None:
                    values.setdefault(tag, {}).update(node.attrib)
        return values

    def fix(items):
        for block in items:
            if block['type'] == 'table':
                for row in block['rich']['rows']:
                    for cell in row['cells']:
                        fix(cell['blocks'])
                continue
            rich = block['rich']
            ppr = (_parse_props(rich['ppr'], 'ppr') if rich.get('ppr')
                   else etree.Element(qn('w:pPr'), nsmap={'w': W_NS}))
            style = ppr.find(qn('w:pStyle'))
            values = resolved(style.get(qn('w:val')) if style is not None else default_id)
            for tag, attributes in values.items():
                node = ppr.find(qn(f'w:{tag}'))
                if node is None:
                    node = etree.Element(qn(f'w:{tag}'))
                    anchor = next((child for child in ppr if etree.QName(child).localname in PPR_AFTER[tag]), None)
                    if anchor is not None:
                        anchor.addprevious(node)
                    else:
                        ppr.append(node)
                for name, value in attributes.items():
                    if node.get(name) is None:
                        node.set(name, value)
            rich['ppr'] = re.sub(r'\s+xmlns:\w+="[^"]+"', '', etree.tostring(ppr, encoding='unicode'))

    fix(blocks)


@lru_cache(maxsize=8)
def _style_chains(path):
    """{style id: the formatting of the style and every style it is based on}, as text."""
    from docx import Document
    from lxml import etree

    by_id = {style.get(qn('w:styleId')): style for style in Document(path).styles.element.findall(qn('w:style'))}

    def chain(style_id):
        out, seen = [], set()
        while style_id in by_id and style_id not in seen:
            seen.add(style_id)
            style = by_id[style_id]
            out += [re.sub(r'\s+xmlns:\w+="[^"]+"', '', etree.tostring(node, encoding='unicode'))
                    for node in (style.find(qn('w:pPr')), style.find(qn('w:rPr'))) if node is not None]
            based = style.find(qn('w:basedOn'))
            style_id = based.get(qn('w:val')) if based is not None else None
        return '|'.join(out)

    return {style_id: chain(style_id) for style_id in by_id}


def _drop_foreign_styles(blocks, letter_template, body_template):
    """A letter paragraph style that means something else in the proposal document is not referenced
    once its spacing and indents are written into the paragraph (_style_spacing). The letter's
    "Normal Indent" is based on the letter's own "Normal"; in the proposal it took the body
    template's "Normal", which loosened those lines and pushed the signature off the letter page."""
    if not (letter_template and body_template and Path(letter_template).exists() and Path(body_template).exists()):
        return
    letter, body = _style_chains(str(letter_template)), _style_chains(str(body_template))

    def fix(items):
        for block in items:
            if block['type'] == 'table':
                for row in block['rich']['rows']:
                    for cell in row['cells']:
                        fix(cell['blocks'])
                continue
            ppr = block['rich'].get('ppr') or ''
            match = re.search(r'<w:pStyle w:val="([^"]+)"\s*/>', ppr)
            if match and letter.get(match[1]) != body.get(match[1]):
                block['rich']['ppr'] = ppr.replace(match[0], '')

    fix(blocks)


def client_profile(facts, config=None):
    """The settings of the client the tender (or the CRM) names, from the configuration's
    `clients` list; {} for a client without settings. Client differences are settings, never code."""
    profiles = (config or {}).get('clients')
    if profiles is None:
        profiles = load_authored_config().get('clients') or []
    named = f"{facts.get('company_name') or ''} {facts.get('client') or ''}"
    return next((profile for profile in profiles if re.search(profile['match'], named, re.I)), {})


def other_client_names(facts, config=None):
    """A pattern for the names of every configured client other than this tender's (wrong-client text)."""
    profiles = (config or {}).get('clients')
    if profiles is None:
        profiles = load_authored_config().get('clients') or []
    own = client_profile(facts, {'clients': profiles}).get('name')
    others = [profile['match'] for profile in profiles if profile.get('name') != own]
    return re.compile('|'.join(f'(?:{pattern})' for pattern in others), re.I) if others else None


def letter_document(config, facts, path):
    company = config['company']
    if config.get('rft_driven') and config['templates'].get('letter'):
        titles = company['signatory_title']
        paragraphs = _letter_paragraphs(config, facts)
        tailored = bool(facts.get('_tailored'))
        greeting = facts.get('salutation')
        if tailored and paragraphs and not paragraphs[0].startswith('Dear Sir'):
            greeting = paragraphs[0]   # the tender's named contact
        if tailored and len(paragraphs) > 1:
            # the template carries its own greeting and closing lines; the body starts on the
            # template's first body line (no empty line under the greeting)
            paragraphs = paragraphs[1:-1]
        elif config.get('letter', {}).get('layout') == 'recipient_block_v2':
            # the template carries its own greeting and closing lines
            paragraphs[0] = paragraphs[-1] = ''
        fields = {**facts, **{key: company.get(key, '') for key in ('name', 'signatory', 'contact_email', 'telephone', 'fax')},
                  'company': company['name'], 'tender_title': facts['tender_title'].upper(),
                  'rft_number': facts.get('rft_number') or '',
                  'submission_due_date': facts.get('submission_due_date') or '',
                  'signatory_title_1': titles[0] if titles else '', 'signatory_title_2': ' '.join(titles[1:]),
                  # The tender names no addressee ("For the attention of: …"): a reviewer field, never blank.
                  'Contact Person': facts.get('contact_person') or '[Insert addressee name and title]',
                  'Details': facts.get('contact_details') or '',
                  'Emai': facts.get('contact_email') or '',
                  'adnoc_uid': facts.get('adnoc_unified_code') or '',
                  # a shorter body leaves the template's remaining body lines empty
                  **{f'letter_line_{index}': '' for index in range(12)},
                  **{f'letter_line_{index}': text for index, text in enumerate(paragraphs)}}
        if tailored and facts.get('addressee') and not facts['addressee'].startswith('['):
            # The tender's named addressee (contact, client's legal name, address) under "To:";
            # none named: the template's reviewer field and the client, as before.
            fields.update({'Contact Person': facts['addressee'], 'Details': '', 'Emai': ''})
        fill_tokens(config['templates']['letter'], path, fields)
        from docx import Document

        document = Document(path)
        _set_greeting(document, greeting)
        if tailored:
            _letter_line_breaks(document)
            _trailing_breaks(document)
            # The signing places print as fixed boxes, filled (switch ON) or empty (OFF): one layout.
            pictures = 'signature_image' in facts or 'stamp_image' in facts
            _single_blank_lines(document, pictures)
            _signing_fields(document, config, pictures)
            if len(fields['tender_title']) > 50:
                # A subject over one line fills the row's spare height: the template's gap above
                # "TECHNICAL PROPOSAL" is kept as space before it.
                for paragraph in (p for table in document.tables for row in table.rows for cell in row.cells
                                  for p in cell.paragraphs if p.text.strip() == 'TECHNICAL PROPOSAL'):
                    paragraph.paragraph_format.space_before = Pt(12)
            if facts.get('rft_kind') and facts['rft_kind'] != 'RFT':   # an RFQ / RFP names its own reference
                from .docxkit import replace_text

                replace_text(document, 'RFT Number:', f"{facts['rft_kind']} Number:")
        if (config.get('submission_form') or tailored) and not client_profile(facts, config).get('supplier_code'):
            # The template's supplier code row is kept only for a client whose settings ask for it.
            for table in document.tables:
                for row in list(table.rows):
                    if ' '.join(row.cells[0].text.split()).casefold().startswith('our adnoc unified'):
                        row._tr.getparent().remove(row._tr)
        if not fields['submission_due_date']:
            row = next((row for table in document.tables for row in table.rows
                        if row.cells[0].text.strip() == 'Scheduled submission:'), None)
            if row is not None:
                row._tr.getparent().remove(row._tr)
        _keep_signature_together(document)
        document.save(path)
        return path
    document = _body_document(config, facts['quote_ref'])
    rows = [('From:', f"{company['signatory']}, {company['name']}"), ('Email:', company['contact_email']),
            ('Telephone:', company['telephone']), ('To:', facts.get('addressee') or facts['client']),
            ('Your Ref.:', facts.get('rft_number') or 'To be confirmed'),
            ('Our Ref.:', f"{facts['quote_ref']} Rev. {facts['revision']} Technical Proposal"),
            ('Date:', facts['date']), ('Subject:', f"{facts['tender_title'].upper()} – TECHNICAL PROPOSAL")]
    table = document.add_table(rows=0, cols=2)
    table.autofit = False
    label_width = Emu(int(1.3 * 914400))
    for label, value in rows:
        cells = table.add_row().cells
        for cell, text, bold in ((cells[0], label, True), (cells[1], value, False)):
            cell.text = ''
            run = _spacing(cell.paragraphs[0], Pt(1), Pt(1)).add_run(text)
            run.bold = bold
    _fix_widths(table, [label_width, _usable_width(document) - label_width])
    _spacing(document.add_paragraph(), Pt(0), Pt(6))
    for text in _letter_paragraphs(config, facts):
        _body(document, text)
    # Room for the signature above the signatory block.
    _spacing(document.add_paragraph(), Pt(0), Pt(36))
    for index, line in enumerate([company['signatory']] + list(company['signatory_title'])):
        run = _spacing(document.add_paragraph(), Pt(0), Pt(0)).add_run(line)
        run.bold = index == 0
    document.save(str(path))
    return path


# The printed Compliance Matrix stays within 3-4 pages: one summary row per tender document and
# the most specific open requirements for COMPANY to confirm. The full requirement-by-requirement
# matrix stays in the version content and the internal review summary.
MAX_SUMMARY_ROWS = 28
MAX_CONFIRM_ROWS = 24
CONFIRM_TEXT_CHARS = 230
_PROJECT_CODE = re.compile(r'\b[A-Z]\d{4,6}[A-Z]?\b')
_SPECIFIC = re.compile(r'\b(?:submit|provide|within|days?|weeks?|months?|minimum|maximum|number|site visit|'
                       r'survey|drawings?|datasheets?|report|workshop|HAZOP|HAZID|deliverables?)\b|\d', re.I)


def _document_label(requirement):
    """'Project No.: P14460B' for a package document, else the file name without extension."""
    name = Path(requirement.get('source_file') or '').name
    code = _PROJECT_CODE.search(name) or _PROJECT_CODE.search(str(requirement.get('source_path') or ''))
    from .tender_fit import display_name
    return f'Project No.: {code.group(0)}' if code else display_name(name)[:70]


def _authority(requirement):
    authority = requirement.get('authority') or ''
    if requirement.get('amended_by_authority'):
        authority += f" (amended by {', '.join(requirement['amended_by_authority'])})"
    return authority or '-'


def _shorten(text, limit=CONFIRM_TEXT_CHARS):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit].rsplit(' ', 1)[0].rstrip(',;:') + ' …'


def _specificity(requirement):
    text = ' '.join(str(requirement.get('requirement_text') or '').split())
    words = len(text.split())
    complete = text.endswith(('.', ')')) and not re.search(r'\b(?:in|of|the|with|and|or|to|a|an)\.?$', text, re.I)
    return ((10 if complete else 0) + min(len(_SPECIFIC.findall(text)), 5)
            - (3 if words > 60 else 0) - (2 if words < 10 else 0))


def _section_number(label):
    match = re.match(r'\s*(\d+(?:\.\d+)*)\.?\s', str(label))
    return match.group(1) if match else str(label)


def compliance_content(requirements, traceability, labels):
    """Client-facing Compliance Matrix: a summary per tender document, then the specific
    requirements to be confirmed with COMPANY (at most MAX_CONFIRM_ROWS)."""
    intelligence = any('candidate_outcome' in row for row in requirements)
    documents = {}
    for requirement in requirements:
        key = (_document_label(requirement), _authority(requirement))
        entry = documents.setdefault(key, {'total': 0, 'addressed': 0, 'sections': set(), 'open': []})
        links = traceability.get(requirement['id']) or []
        entry['total'] += 1
        if links:
            entry['addressed'] += 1
            entry['sections'].update(_section_number(labels.get(link, link)) for link in links)
        else:
            entry['open'].append(requirement)
    ordered = sorted(documents.items(), key=lambda pair: (-pair[1]['total'], pair[0][0]))
    if len(ordered) > MAX_SUMMARY_ROWS:   # the smallest documents share one row
        head, tail = ordered[:MAX_SUMMARY_ROWS - 1], ordered[MAX_SUMMARY_ROWS - 1:]
        merged = {'total': sum(e['total'] for _, e in tail), 'addressed': sum(e['addressed'] for _, e in tail),
                  'sections': set().union(*(e['sections'] for _, e in tail)), 'open': []}
        ordered = head + [((f'Other tender documents ({len(tail)})', '-'), merged)]
    summary = []
    for index, ((label, authority), entry) in enumerate(ordered, 1):
        open_count = entry['total'] - entry['addressed']
        status = ('Review required' if intelligence else 'Complied' if not open_count else
                  f"Complied; {open_count} to be confirmed" if entry['addressed'] else 'To be confirmed')
        sections = sorted(entry['sections'], key=lambda value: [int(part) if part.isdigit() else 0
                                                                 for part in value.split('.')])
        summary.append([str(index), label, authority, str(entry['total']),
                        ('Section ' + ', '.join(sections)) if sections else '-', status])

    # Round-robin across documents, most specific first, so the list covers every package;
    # near-duplicates (the same requirement restated in another document) are listed once.
    queues = [sorted(entry['open'], key=_specificity, reverse=True) for _, entry in ordered if entry['open']]
    picked, seen = [], set()
    while queues and len(picked) < MAX_CONFIRM_ROWS:
        for queue in list(queues):
            while queue and len(picked) < MAX_CONFIRM_ROWS:
                candidate = queue.pop(0)
                key = re.sub(r'[^a-z0-9]', '', str(candidate.get('requirement_text') or '').casefold())[:50]
                if key not in seen:
                    seen.add(key)
                    picked.append(candidate)
                    break
            if not queue:
                queues.remove(queue)
    confirm = []
    for index, requirement in enumerate(picked, 1):
        reference = _document_label(requirement)
        if requirement.get('page'):
            reference += f", p. {requirement['page']}"
        confirm.append([str(index), reference, _shorten(requirement.get('requirement_text')),
                        'To be confirmed with COMPANY'])
    total = len(requirements)
    open_total = sum(entry['total'] - entry['addressed'] for _, entry in ordered)
    blocks = [
        {'type': 'paragraph', 'text': (
            f'Table 7.1 indexes the {total} tender requirements, including those of the Tender Bulletins, '
            f'against the proposal sections that address them.' if intelligence else
            f'The Bidder has reviewed the {total} requirements identified in the tender documents, including the '
            f'Tender Bulletins, and confirms compliance subject to the Qualification Statement (Section 1). '
            f'Table 7.1 summarises compliance per tender document.')},
        {'type': 'paragraph', 'text': 'Table 7.1 - Compliance summary per tender document',
         'runs': [{'text': 'Table 7.1 - Compliance summary per tender document', 'bold': True}]},
        {'type': 'table', 'columns': ['No.', 'Tender document', 'Authority', 'Items',
                                      'Referenced in' if intelligence else 'Addressed in', 'Status'],
         'rows': summary, 'column_shares': [6, 31, 17, 9, 17, 20]},
    ]
    if confirm and not intelligence:
        blocks += [
            {'type': 'paragraph', 'text': (
                f'{open_total} requirement(s) are not yet answered explicitly in this proposal. The most specific of '
                f'them are listed in Table 7.2; the Bidder requests COMPANY to confirm these items at clarification '
                f'stage or project kick-off. No change to scope, schedule or price is assumed until confirmed.')},
            {'type': 'paragraph', 'text': 'Table 7.2 - Requirements to be confirmed with COMPANY',
             'runs': [{'text': 'Table 7.2 - Requirements to be confirmed with COMPANY', 'bold': True}]},
            {'type': 'table', 'columns': ['No.', 'Ref. No.', 'Tender requirement', 'Status'],
             'rows': confirm, 'column_shares': [6, 24, 52, 18]},
        ]
    return {'blocks': blocks}


def letter_file_blocks(path):
    """The text of a covering letter document (DOCX) as editable blocks, in document order."""
    from docx import Document

    from .template_edits import letter_slots

    return [block for block, _ in letter_slots(Document(str(path)))]


def fill_placeholders(edited, own):
    from .template_edits import fill_placeholders as fill

    return fill(edited, own)


def edited_letter_document(config, facts, blocks, path, issued=None):
    """The covering letter with a reviewer's edits written into its own layout: the issued letter
    (`issued` DOCX) or the template letter is rendered first, then only the edited text changes.
    Returns (path, the unedited letter's blocks)."""
    import shutil

    from docx import Document

    from .template_edits import apply_edits, letter_slots

    if issued:
        shutil.copyfile(str(issued), str(path))
    else:
        letter_document(config, facts, path)
    document = Document(str(path))
    slots = letter_slots(document)
    apply_edits(slots, blocks)
    _keep_signature_together(document)
    document.save(str(path))
    return path, [block for block, _ in slots]


def edited_cover_document(config, facts, blocks, path):
    """The designed cover with a reviewer's edited lines written into its text box; None when the
    cover template has no text box holding the cover lines."""
    from docx import Document

    from .template_edits import apply_edits, textbox_slots

    cover_document(config, facts, path)
    document = Document(str(path))
    groups = textbox_slots(document, cover_blocks(facts))
    if not groups:
        return None
    for slots in groups:   # the DrawingML text box and its VML fallback
        apply_edits(slots, blocks)
    document.save(str(path))
    return path


def cover_blocks(facts):
    """The cover's text as editable blocks (used when a reviewer replaces the designed cover)."""
    def line(text, size):
        return {'type': 'paragraph', 'text': text, 'align': 'center', 'runs': [{'text': text, 'size': size, 'bold': True}]}
    return [line('PROPOSAL', 14), line(facts['quote_ref'], 20), line(facts['tender_title'].upper(), 16),
            line(f"REFERENCE NUMBER {facts.get('rft_number') or 'TO BE CONFIRMED'}", 12),
            line('TECHNICAL PROPOSAL', 14), line(facts['revision_line'] + (
                ' | CONTROLLED INTERNAL DRAFT' if facts.get('archive_draft') else ''), 12),
            line(f"SUBMITTED TO {facts['client'].upper()}", 12)]


def letter_blocks(config, facts):
    """The covering letter as editable blocks, matching `letter_document`."""
    company = config['company']
    validity_sentence = _validity_sentence(facts)
    rows = [['From:', f"{company['signatory']}, {company['name']}"], ['Email:', company['contact_email']],
            # A tailored build names the addressee from the tender (contact, client name, address).
            ['Telephone:', company['telephone']], ['To:', facts.get('addressee') or facts['client']],
            ['Your Ref.:', facts.get('rft_number') or 'To be confirmed'],
            ['Our Ref.:', f"{facts['quote_ref']} Rev. {facts['revision']} Technical Proposal"],
            ['Date:', facts['date']], ['Subject:', f"{facts['tender_title'].upper()} – TECHNICAL PROPOSAL"]]
    blocks = [{'type': 'table', 'text': '', 'header': False, 'columns': ['', ''], 'rows': rows,
               'cell_runs': {f'{index}:0': [{'text': row[0], 'bold': True}] for index, row in enumerate(rows)}}]
    blocks += [{'type': 'paragraph', 'text': text.format(tender_title=facts['tender_title'],
                                                         validity_sentence=validity_sentence)}
               for text in _letter_texts(config, facts)]
    signatory = [company['signatory']] + list(company['signatory_title'])
    blocks += [{'type': 'paragraph', 'text': line, 'align': 'left',
                **({'runs': [{'text': line, 'bold': True}]} if index == 0 else {})} for index, line in enumerate(signatory)]
    return blocks


def _part_lines(document, header):
    """Header or footer paragraphs of the first section (tables included), in order."""
    part = document.sections[0].header if header else document.sections[0].footer
    return list(part._element.iter(qn('w:p')))


def _paragraph_text(element):
    return ''.join(node.text or '' for node in element.iter(qn('w:t')))


def template_layout(config):
    """Editable header and footer lines of the body template (the quote reference stays automatic)."""
    document = open_template(config['templates']['body'])
    token = config['templates']['quote_token']
    header = []
    for element in _part_lines(document, True):
        text = _paragraph_text(element).strip()
        if text and token not in text and text not in header:
            header.append(text)
    footer = [text for text in (_paragraph_text(e).strip() for e in _part_lines(document, False)) if text]
    return {'header_lines': header, 'footer_lines': footer}


def _replace_lines(path, pairs, target):
    """Copy a template with whole header/footer lines replaced (exact paragraph matches only)."""
    document = open_template(path)
    for package_part in document.part.package.iter_parts():
        if not re.search(r'/word/(header|footer)\d*\.xml$', str(package_part.partname)) or not hasattr(package_part, 'element'):
            continue
        for element in package_part.element.iter(qn('w:p')):
            text = _paragraph_text(element).strip()
            nodes = list(element.iter(qn('w:t')))
            if text not in pairs or not nodes:
                continue
            nodes[0].text = pairs[text]
            nodes[0].set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
            for node in nodes[1:]:
                node.text = ''
    document.save(str(target))
    return str(target)


def apply_layout(config, layout, workdir):
    """Point the config at body/divider templates carrying the reviewer's header/footer lines."""
    defaults = template_layout(config)
    effective = {name: list(values) for name, values in defaults.items()}
    pairs = {}
    for name in ('header_lines', 'footer_lines'):
        for index, new in enumerate((layout or {}).get(name) or []):
            if index < len(defaults[name]) and isinstance(new, str) and new != defaults[name][index]:
                pairs[defaults[name][index]] = new
                effective[name][index] = new
    if pairs:
        for key in ('body', 'divider'):
            config['templates'][key] = _replace_lines(config['templates'][key], pairs, Path(workdir) / f'{key}_layout.docx')
    return effective


# --- assembly -------------------------------------------------------------------------------

def _row(path, key):
    path = Path(path)
    return {'path': str(path), 'rel': f'generated/{key}/{path.name}', 'name': path.name,
            'ext': path.suffix.lower().lstrip('.') or 'docx',
            'sha256': '', 'duplicate_of': None, 'variant': False, 'twin_of': None, 'supported': True,
            'components': [key], 'reference_only': None, 'foreign_refs': []}


def build_plan(config, files, notes=None):
    """Binder plan (see proposal_engine.binder) over generated section documents. `notes`: key →
    a short answer printed on the section's divider (the section has no page of its own)."""
    sections = config['sections']
    by_key = {section['key']: section for section in sections}
    included = (set(files) | set(notes or {})) & by_key.keys()
    for key in list(included):
        while parent := by_key[key].get('parent'):
            if parent not in by_key or parent in included:
                break
            included.add(parent)
            key = parent
    plan = []
    for section in sections:
        kind = section['kind']
        if config.get('rft_driven') and section['key'] not in included and kind != 'toc':
            continue
        parent = section.get('parent')
        numbered = bool(section.get('number'))
        paths = files.get(section['key'])
        paths = paths if isinstance(paths, (list, tuple)) else [paths] if paths else []
        component = [] if not paths else [{
            'key': section['key'], 'files': [_row(path, section['key']) for path in paths], 'pages': None,
            'role': 'submitted' if kind in ('cover', 'letter') else 'authored'}]
        plan.append({
            'key': section['key'], 'title': section['title'], 'number': section.get('number'),
            'label': section_label(section), 'depth': section.get('depth', 2 if parent else 1), 'parent': parent,
            'exact_title': bool(section.get('rft')),
            # The Rejlers divider precedes every item, "Upload the …" pages and client forms included.
            'divider': numbered and kind not in ('cover', 'letter', 'toc'), 'subdivider': False,
            'required': False, 'generated': 'toc' if kind == 'toc' else None,
            # Submission-order tenders list the tender items only; sub-items keep their dividers.
            'toc': numbered and not (config.get('submission_form') and parent),
            'not_applicable': kind == 'not_applicable', 'components': component,
            'divider_note': (notes or {}).get(section['key']),
        })
    return plan


def render(config, facts, sections, requirements, traceability, converter, workdir, attachments=None, layout=None,
           letter=None, evidence_manifest=None, tender_forms=None):
    """Write every section document, compile the PDF binder and the Word master.

    `sections` maps section key → {'blocks': [...]} for authored/evidence/not-applicable sections;
    an entry may carry a reviewer `title`, and for cover/letter/compliance `override: True` replaces
    the generated page with its blocks. `attachments` maps an evidence section key → local files
    enclosed as that section. `layout` holds reviewer header/footer lines. `letter` ({'pdf', 'docx'}
    local paths) is the issued covering letter (the latest EOI from the Correspondence folder); when
    given it is the letter page instead of the template letter, unless a reviewer override applies.
    Returns {'pdf', 'docx', 'section_pages', 'findings', 'generated', 'layout'}.
    """
    verify_template(config)
    from .binder import bind_authored_master, build_binder
    from .client_content import filter_evidence, is_experience_evidence, printable_blocks, validate_outputs
    from .master import build_master

    workdir = Path(workdir)
    (workdir / 'sections').mkdir(parents=True, exist_ok=True)
    config = deepcopy(config)
    for section in config['sections']:
        title = (sections.get(section['key']) or {}).get('title')
        if isinstance(title, str) and title.strip():
            section['title'] = title.strip()
    effective_layout = apply_layout(config, layout, workdir)
    findings, files = [], {}
    controlled = bool(config.get('rft_driven'))
    excluded_evidence = {}
    if controlled:
        attachments, evidence_manifest, excluded_evidence = filter_evidence(
            config, facts, attachments, evidence_manifest, workdir, findings, converter=converter)
        facts = {**facts, 'archive_draft': False}
        letter = None
    if config.get('submission_form'):
        # Submission-order tender: one Word document in the Rejlers submission layout, the PDF
        # converted from it (proposal_engine.submission_document).
        from .submission_document import render_submission

        return render_submission(config, facts, sections, converter, workdir, attachments, evidence_manifest,
                                 tender_forms, findings=findings)
    labels = dict(review_units(config))
    generated_blocks, generated, filled_blocks, divider_notes = {}, [], {}, {}
    # A tailored proposal fills dates and places the stored signature and stamp itself, as the
    # submission layout does (submission_document.build_fills).
    fill_texts, fill_pictures, picture_marks = {}, {}, {}
    if facts.get('_tailored'):
        from .submission_document import build_fills, field_settings, signing_findings, signing_places

        fill_texts, _, fill_pictures = build_fills(config, facts)
        settings = field_settings(config)
        # the generated letter's signing gap (_signing_fields) holds one signature and one stamp place
        letter_places = ' '.join(value for value in (settings['signature'], settings['stamp']) if value) if (
            config['company'].get('signatory')) else ''
        extra = {s['key']: letter_places for s in config['sections']
                 if s['kind'] == 'letter' and not (sections.get(s['key']) or {}).get('override')}
        findings.extend(signing_findings(config, facts, signing_places(config, sections, extra=extra)))
    outstanding = []
    for section in config['sections']:
        key, kind = section['key'], section['kind']
        path = workdir / 'sections' / f'{len(files) + 1:02d}-{key}.docx'
        current_attachments = list((attachments or {}).get(key) or [])
        content = dict(sections.get(key) or {})
        if facts.get('_tailored') and kind == 'evidence':
            from .rich_blocks import UPLOAD, upload_titles
            from .submission_document import matching_request

            blocks = content.get('blocks') or []
            titles = upload_titles(blocks)
            resolved = {matching_request(titles, record['name'])
                        for record in ((evidence_manifest or {}).get(key) or [])[:len(current_attachments)]
                        if not record.get('library')}
            printable = []
            for block in blocks:
                match = UPLOAD.fullmatch(block.get('text') or '') if block.get('source') == 'generated' else None
                if not match:
                    printable.append(block)
                elif match[1] not in resolved:
                    printable.append({**block, 'text': f'Upload Document: {match[1]}'})
                    outstanding.append({'key': key, 'number': section.get('number') or '', 'title': match[1],
                                        'reason': 'Upload Document', 'evidence': [match[1]], 'enclosed': [],
                                        'blocking': 'Mandatory evidence is missing.'})
            content['blocks'] = printable
        if kind in ('letter', 'cover') and content.get('override'):
            # A system value the reviewer's saved page still holds from an earlier build (a
            # "[placeholder]", the generic greeting, an older revision or issue date) takes the value
            # the page now has from its source; the reviewer's own wording stays.
            issued = (letter or {}).get('docx') if kind == 'letter' else None
            own = (cover_blocks(facts) if kind == 'cover' else
                   letter_file_blocks(issued if issued else letter_document(config, facts, path)))
            content['blocks'], count = fill_placeholders(content.get('blocks') or [], own)
            if count:
                filled_blocks[key] = content['blocks']
                findings.append(('INFO', 'LETTER_PLACEHOLDER_FILLED',
                                 f"{section['title']}: {count} field(s) of the edited page were brought up to date "
                                 f"from their source (addressee and greeting from the EOI letter or CRM contact, "
                                 f"current revision and date)."))
        if fill_texts or fill_pictures:
            content['blocks'], marks = fill_plain_blocks(content.get('blocks') or [], fill_texts, fill_pictures)
            picture_marks.update(marks)
        if controlled:
            content['blocks'] = printable_blocks(content.get('blocks') or [], section['title'], facts, findings)
        pending = [entry for entry in (evidence_manifest or {}).get(key, []) if entry.get('reuse_status') == 'pending_approval']
        if kind in GENERATED_KINDS:
            generated_blocks[key] = (cover_blocks(facts) if kind == 'cover' else compliance_content(
                requirements, traceability, labels)['blocks'] if kind == 'compliance' else
                letter_file_blocks(letter['docx']) if letter and letter.get('docx') else letter_blocks(config, facts))
        if kind == 'letter' and letter and not (sections.get(key) or {}).get('override'):
            # The issued letter keeps its own look: its PDF in the binder, its DOCX in the Word file.
            files[key] = [letter.get('pdf') or letter['docx']]
            continue
        override = kind in GENERATED_KINDS and (sections.get(key) or {}).get('override')
        if override and kind == 'letter':
            # A reviewer's edit keeps the letter's own layout (template table, spacing, signature).
            files[key], own_blocks = edited_letter_document(config, facts, content.get('blocks') or [], path,
                                                            issued=(letter or {}).get('docx'))
            if controlled:
                generated_blocks[key] = own_blocks
        elif override and kind == 'cover' and edited_cover_document(config, facts, content.get('blocks') or [], path):
            cover_logos(config, facts, path)
            files[key] = path   # the designed cover with the edited lines
        elif override:
            files[key] = section_document(config, section, content, facts['quote_ref'], path)
        elif kind == 'cover':
            files[key] = cover_document(config, facts, path)
        elif kind == 'letter':
            files[key] = letter_document(config, facts, path)
            if controlled:
                generated_blocks[key] = letter_file_blocks(path)
        elif kind == 'compliance':
            files[key] = section_document(config, section, compliance_content(requirements, traceability, labels),
                                          facts['quote_ref'], path)
        elif kind == 'evidence' and current_attachments and not content.get('blocks'):
            files[key] = current_attachments
        elif kind == 'authored' and (attachments or {}).get(key) and section.get('evidence_mode') == 'replace':
            files[key] = list(attachments[key])     # e.g. the signed qualification statement
        elif kind == 'authored' and (attachments or {}).get(key):
            # Drafted text first, then the documents the reviewer enclosed.
            files[key] = [_paged_section_document(config, section, content, facts['quote_ref'], path,
                                                  converter), *attachments[key]]
        elif kind == 'evidence' and current_attachments:
            files[key] = [_paged_section_document(config, section, content, facts['quote_ref'], path, converter),
                          *current_attachments]
        elif kind in ('authored', 'evidence', 'not_applicable') or (kind == 'divider' and
                (section.get('rft') or {}).get('instructions', '') not in ('', 'To include the following:')):
            if kind == 'divider':
                if controlled:
                    continue  # the RFT instruction stays in review; this is the parent's divider
                content = {'blocks': [{'type': 'paragraph', 'text': section['rft']['instructions']}]}
            if controlled and not content.get('blocks'):
                continue  # the divider still represents the section when supporting material is pending
            if facts.get('_tailored') and kind == 'authored' \
                    and (section.get('number') or (section.get('rft') or {}).get('number')) \
                    and not section.get('parent') and not current_attachments:
                from .submission_document import _short_answer

                if short := _short_answer(content['blocks']):
                    divider_notes[key] = short   # a one-line answer sits on its divider, not alone on a page
                    continue
            files[key] = _paged_section_document(config, section, content, facts['quote_ref'], path, converter)
        if path.exists():
            generated.append(path)
            if fill_texts or fill_pictures:
                place_field_pictures(path, fill_pictures, picture_marks, fill_texts)
        if kind == 'letter' and current_attachments:
            files[key] = [files[key], *current_attachments]
        if pending:
            pending_names = {entry['name'] for entry in pending}
            history_path = path.with_name(path.stem + '-archive-notice.docx')
            table = {'type': 'table', 'columns': ['Document', 'Source', 'Source pages'], 'rows': [
                [entry['name'], entry['origin'], entry['source_pages']] for entry in pending]}
            section_document(config, section, {'blocks': [{'type': 'heading', 'level': 1,
                'text': 'Controlled internal draft — historical evidence'}, {'type': 'paragraph',
                'text': 'Current-bid applicability and reuse approval are pending for the following documents.'}, table]},
                facts['quote_ref'], history_path)
            section_files = files[key] if isinstance(files[key], list) else [files[key]]
            first_archive = next((i for i, item in enumerate(current_attachments)
                                  if Path(item).name.split('-', 1)[-1] in pending_names), 0)
            insert_at = len(section_files) - len(current_attachments) + first_archive
            section_files.insert(max(0, insert_at), history_path)
            files[key] = section_files
    placeholders = place_missing_documents(config, files, tender_forms, facts['quote_ref'], workdir / 'sections')
    print_shared_sections(config, files)
    shared_attachments = {**(attachments or {}), **{
        section['key']: [path for owner in section['shared_from'] for path in (attachments or {}).get(owner) or []]
        for section in config['sections'] if section.get('shared_from')}}
    missing = missing_sections(config, files, shared_attachments, findings, placeholders) + outstanding
    for entry in missing:
        findings.append(('ERROR', 'REQUIRED_SECTION_MISSING',
                         f"{entry['number']} {entry['title']}: required by the tender, {entry['reason']}"
                         f"{' (' + ', '.join(entry['evidence']) + ')' if entry['evidence'] else ''}; "
                         f"blocks publication."))
    config['_title'] = f"{facts['quote_ref']} Technical Proposal Rev {facts['revision']}"
    config['_controlled_evidence_draft'] = facts.get('archive_draft', False)
    config.setdefault('_build_identity', facts.get('_build_identity'))
    plan = build_plan(config, files, divider_notes)
    pdf = workdir / 'proposal.pdf'
    docx = workdir / 'proposal.docx'
    if controlled:
        exhibits = {str(path): record for key, paths in (attachments or {}).items()
                    for path, record in zip(paths, evidence_manifest[key])}
        for entry in plan:
            for component in entry['components']:
                for row in component['files']:
                    if record := exhibits.get(row['path']):
                        row['attachment_name'] = record['name']
                        row['experience_evidence'] = is_experience_evidence(record, entry['key'])
        page_map = bind_authored_master(plan, config, converter, docx, pdf, findings)
        validate_outputs(pdf, docx, page_map, config, facts, findings)
    else:
        page_map = build_binder(plan, config, converter, workdir, pdf, findings)
    if letter and letter.get('pdf') and letter.get('docx'):
        for entry in plan:
            for component in entry['components']:
                if any(row['path'] == str(Path(letter['pdf'])) for row in component['files']):
                    component['files'] = [_row(Path(letter['docx']), entry['key'])]
    if not controlled:
        build_master(plan, config, {'facts': {'quote_ref': {'value': facts['quote_ref']}}}, {}, [], docx, findings,
                     annex_index=False)
    section_pages = {}
    for item in page_map:
        section_pages.setdefault(item['section'], [item['page'], item['page']])
        section_pages[item['section']][1] = item['page']
    evidence_pages = {}
    for key, entries in (evidence_manifest or {}).items():
        for entry, path in zip(entries, (attachments or {}).get(key, [])):
            matched = [row['page'] for row in page_map
                       if row['section'] == key and Path(row['source']).name == Path(path).name]
            if matched:
                evidence_pages[entry['id']] = [matched[0], matched[-1]]
    findings.extend(_reference_leaks(generated, facts['quote_ref']))
    return {'pdf': pdf, 'docx': docx, 'section_pages': section_pages, 'findings': findings,
            'generated': generated_blocks, 'layout': effective_layout, 'evidence_pages': evidence_pages,
            'excluded_evidence': excluded_evidence, 'filled': filled_blocks, 'missing': missing}


NOT_REQUIRED_KINDS = ('toc', 'divider', 'cover', 'letter', 'compliance', 'not_applicable')


def missing_sections(config, files, attachments=None, findings=None, placeholders=None):
    """The tender's required sections that are incomplete. A submission-order tender (QAPCO
    "Tenderer Data Requirement") makes every row mandatory: a section without content prints the
    client's blank form or an "Upload the …" page (`placeholders`) and is reported as missing; a
    section that must enclose documents is missing until one is enclosed; an item printed from
    another (shared) is missing while that one is. The one exception: interview results
    (resumes, histograms), where the reviewer's own statement (e.g. "available for QAPCO
    interview") is accepted and flagged. ADNOC outlines keep their current behaviour."""
    if not config.get('submission_form'):
        return []
    missing = []
    placeholders = placeholders or {}
    for section in config['sections']:
        if section['kind'] in NOT_REQUIRED_KINDS or (section.get('rft') or {}).get('applicability'):
            continue
        key = section['key']
        enclosed = bool((attachments or {}).get(key))
        if key not in files:
            reason = 'no content'
        elif placeholders.get(key) == 'form':
            reason = "the client's blank form is printed; upload the completed and signed form"
        elif placeholders.get(key) == 'upload':
            reason = 'an "Upload the …" page is printed in its place'
        elif section.get('shared_from'):
            continue   # judged with its owners below
        elif section.get('unsigned') and not enclosed:
            reason = 'printed unsigned; upload the signed copy'
        elif section.get('evidence') and not enclosed and section.get('interview'):
            if findings is not None:
                findings.append(('WARN', 'INTERVIEW_STATEMENT_ACCEPTED',
                                 f"{section.get('number')} {section['title']}: the reviewer's statement is printed in "
                                 f"place of the interview results; the reviewer who edited this section accepts it."))
            continue
        elif section.get('evidence') and not enclosed:
            reason = 'required documents not enclosed'
        elif section.get('checklist'):
            # One enclosed document never completes a multi-document requirement (item 20, HSE folders).
            reason = 'enclosed documents still to be checked against every listed requirement'
        else:
            continue
        missing.append({'key': key, 'number': str(section.get('number') or ''), 'title': section['title'],
                        'reason': reason, 'evidence': list(section.get('checklist') or section.get('evidence') or []),
                        'enclosed': [Path(str(path)).name for path in (attachments or {}).get(key) or []],
                        'interview': bool(section.get('interview')),
                        'blocking': section.get('blocking') or 'Mandatory tender submission (all items are mandatory).'})
    open_keys = {entry['key'] for entry in missing}
    numbers = {section['key']: str(section.get('number') or '') for section in config['sections']}
    for section in config['sections']:
        owners = section.get('shared_from') or []
        open_owners = [owner for owner in owners if owner in open_keys or owner not in files]
        if not owners or section['key'] in open_keys or not _required(section) or not open_owners:
            continue
        missing.append({'key': section['key'], 'number': str(section.get('number') or ''), 'title': section['title'],
                        'reason': f"printed from item(s) {', '.join(numbers.get(o, o) for o in open_owners)}, "
                                  f"which are not complete", 'evidence': [], 'enclosed': [],
                        'interview': bool(section.get('interview')), 'blocking': 'Completes with the shared item(s).'})
    return missing


def _required(section):
    return section['kind'] not in NOT_REQUIRED_KINDS and not (section.get('rft') or {}).get('applicability')


def place_missing_documents(config, files, tender_forms, quote_ref, directory):
    """Submission-order tenders never stop a draft for a missing document: a required section with
    nothing to print gets the client's own blank form from the tender (`tender_forms`), else one
    page with its heading and "Upload the <item>". An upload replaces it everywhere (the section,
    its HSE folder and the items that share it). Returns {section key: 'form' | 'upload'}."""
    if not config.get('submission_form'):
        return {}
    placeholders = {}
    directory.mkdir(parents=True, exist_ok=True)

    def upload_page(section):
        path = directory / f"upload-{section['key']}.docx"
        number = f"{section.get('number')} " if section.get('number') else ''
        section_document(config, section, {'blocks': [
            {'type': 'part', 'text': f"{number}{section['title']}".upper()},
            {'type': 'paragraph', 'text': f"Upload the {section['title']}"}]}, quote_ref, path)
        return path

    for section in config['sections']:
        key = section['key']
        if not _required(section) or key in files or section.get('shared_from'):
            continue
        if (tender_forms or {}).get(key):
            files[key], placeholders[key] = list(tender_forms[key]), 'form'
        else:
            files[key], placeholders[key] = upload_page(section), 'upload'
    for section in config['sections']:
        owners = section.get('shared_from') or []
        if owners and _required(section) and all(placeholders.get(owner) == 'upload' or owner not in files
                                                 for owner in owners):
            files[section['key']], placeholders[section['key']] = upload_page(section), 'upload'
    config['_upload_pages'] = sorted(key for key, kind in placeholders.items() if kind == 'upload')
    return placeholders


def print_shared_sections(config, files):
    """A submission the tender asks for twice is drafted or enclosed once, at its owning item, and
    printed in full in both places (QAPCO 17.c/28, 17.d/27, 17.e/19, 17.f/18)."""
    for section in config['sections']:
        if section['key'] in (config.get('_upload_pages') or ()):
            continue   # every owner is still an upload page: this item has its own
        owners = [owner for owner in section.get('shared_from') or [] if owner in files]
        if owners:
            files[section['key']] = [path for owner in owners
                                     for path in (files[owner] if isinstance(files[owner], list) else [files[owner]])]


def _reference_leaks(paths, quote_ref):
    """Other bids' quote references must never appear in a generated proposal."""
    from .readers import docx_parts

    own = re.sub(r'\D', '', quote_ref)
    leaks = set()
    for path in paths:
        for part in docx_parts(path).values():
            for value in re.findall(r'\bQ-?(\d{6})\b', part['text'] + part['hidden']):
                if value != own:
                    leaks.add(f'Q-{value}')
    return [('ERROR', 'LEGACY_REFERENCE', f'Generated text refers to another bid {ref}') for ref in sorted(leaks)]
