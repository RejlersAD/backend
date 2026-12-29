"""Bid kick-off meeting presentation (PowerPoint) from the KOM record, in the company KOM template.

Layout comes only from the template (`templates/sales/kom/kom_template.pptx`: the company slide
master and layouts, no content). Text keeps the template's theme fonts; nothing is substituted. A
missing template or layout stops the build with a clear message (RADAI_PROPOSAL_RULES §2). The
deck is internal: sources are listed in the speaker notes. Only included agenda items are shown.
"""
from __future__ import annotations

import io
import math
import re
import textwrap
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import etree
from pptx.enum.dml import MSO_THEME_COLOR as THEME
from pptx.oxml.ns import qn
from rest_framework.exceptions import ValidationError

TEMPLATE = Path(__file__).resolve().parent / 'templates' / 'sales' / 'kom' / 'kom_template.pptx'
LAYOUTS = {'cover': '6_Chapter slide (bridge)', 'text': 'Text slide (light grey)',
           'table': 'Graph/table slide (light grey)', 'end': '23_Chapter slide (bridge)'}
TITLE_IDX, BODY_IDX = 12, 14
TABLE_STYLE = '{93296810-A885-4BE3-A3E7-6D5BEEA58F35}'   # the table style of the approved KOM sample
ZONE = ZoneInfo('Asia/Dubai')

EMU = 914400
LEFT, WIDTH = 0.84, 11.75
# The title sits above the template's accent bar (0.85 in); the body starts under it.
TITLE_TOP, TITLE_HEIGHT = 0.24, 0.56
BODY_TOP, BODY_HEIGHT = 1.1, 5.7
BODY_BOTTOM = 6.85          # body content ends here; the source line sits below, left of the logo
SOURCE_TOP, SOURCE_WIDTH, SOURCE_PT = 6.98, 10.1, 10
BODY_PT, TABLE_PT, TITLE_MAX = 16, 12, 90   # 12 pt tables as in the approved KOM sample
LINE_CHARS = 105            # characters per body line at BODY_PT across the body width
BODY_LINES = 16             # body lines per slide (with paragraph spacing)
TABLE_HEIGHT = 5.55         # inches of table per slide
SIDE_LEFT, SIDE_WIDTH = 7.09, 5.5   # the right-hand table of a two-part slide
# Varied designs: shapes in the template's theme colours (accent 1 navy, accent 6 teal, background 1).
CARD_GAP, BULLET_INDENT = 0.22, 0.16
PARA_GAP, LINE_SPACING = 0.35, 1.22      # space before a paragraph (ems); line height (ems)


class DeckTemplateError(ValidationError):
    pass


def _inches(value):
    return int(value * EMU)


def _text(value):
    return ' '.join(str(value or '').split())


def _clip(text, limit):
    text = _text(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _presentation():
    from pptx import Presentation

    if not TEMPLATE.is_file():
        raise DeckTemplateError({'detail': 'The company KOM presentation template is missing; the presentation '
                                           'was not created. Ask an administrator to restore it.'})
    prs = Presentation(str(TEMPLATE))
    layouts = {layout.name: layout for layout in prs.slide_layouts}
    missing = [name for name in LAYOUTS.values() if name not in layouts]
    if missing:
        raise DeckTemplateError({'detail': 'The company KOM template has no layout named ' + ', '.join(missing)
                                           + '; the presentation was not created.'})
    return prs, {key: layouts[name] for key, name in LAYOUTS.items()}


def _remove(shape):
    shape._element.getparent().remove(shape._element)


def _placeholder(slide, idx):
    return next((shape for shape in slide.placeholders if shape.placeholder_format.idx == idx), None)


def _notes(slide, lines):
    lines = [line for line in lines if line]
    if lines:   # whole: sources are never cut off; continuation slides repeat them
        slide.notes_slide.notes_text_frame.text = '\n'.join(lines)


def _whole(text, limit=320):
    """The text without a cut-off ending: a text longer than `limit` (or already cut with '…') ends at its
    last full sentence or clause inside the limit. Long text with no such end is kept whole (the slide or
    table row continues on the next slide); a cut text with no full sentence keeps its '…' so the cut shows."""
    text = _text(text)
    if len(text) <= limit and not text.endswith('…'):
        return text
    cut = text.endswith('…')
    head = text[:limit].rstrip('…')
    end = max(head.rfind('. '), head.rfind('; '), head.rfind('.)'))
    # Already cut: any full sentence beats a fragment. Merely long: cut only if most of it stays.
    if (cut and end > 0) or end > limit // 3:
        return head[:end + 1].rstrip(';')
    return text


def _source_line(fact):
    source = ', '.join(part for part in (fact.get('source_file'), fact.get('source_page')) if part)
    return f"- {_text(fact.get('text'))} ({source})" if source else ''


COVER_SIZES = (65, 54, 44, 36, 30, 26, 22)   # 65 pt: the cover layout's own title size
COVER_TITLE_ROOM = 3.35                       # inches from the title top down to the details box
COVER_TAB = 1.6                               # inches: where the cover detail values start


def _cover_size(title, width):
    """None when the layout size fits; else the largest step that keeps the title above the details."""
    for size in COVER_SIZES:
        per_line = max(1, int(width * 72 / (0.6 * size)))      # capitals: about 0.6 em each
        lines = max(1, math.ceil(len(title) * 1.15 / per_line))   # +15 % for word wrapping
        if lines * size * 1.05 / 72 <= COVER_TITLE_ROOM:
            return None if size == COVER_SIZES[0] else size
    return COVER_SIZES[-1]


def _chars(widths, size):
    return [max(4, int((width - 0.15) * 72 / (size * 0.5))) for width in widths]   # rendered text: ~0.48 em a character


def _wrapped(cell, per):
    return [line for part in str(cell).split('\n') for line in (textwrap.wrap(part, width=per) or [''])]


def _row_lines(row, chars):
    return max(len(_wrapped(cell, per)) for cell, per in zip(row, chars))


def row_height(row, widths, size=TABLE_PT):
    """Estimated height in inches of a table row at `size` pt."""
    return max(0.26, 0.08 + _row_lines(row, _chars(widths, size)) * size * 1.25 / 72)   # 0.08: cell margins


def _text_lines(text, width, size):
    """Estimated lines of `text` across `width` inches at `size` pt."""
    per = max(10, int(width * 72 / (size * 0.5)))
    return max(1, len(textwrap.wrap(str(text), width=per)))


def _block(paragraphs, width):
    """Estimated height in inches of paragraphs [(text, size, bold, colour, bullet)] across `width`."""
    total = 0
    for index, (text, size, bold, _, bullet) in enumerate(paragraphs):
        per = max(6, int((width - (BULLET_INDENT if bullet else 0)) * 72 / (size * (0.55 if bold else 0.52))))
        lines = max(1, len(textwrap.wrap(str(text), width=per)))
        total += lines * size * LINE_SPACING / 72 + (size * PARA_GAP / 72 if index else 0)
    return total


def _foot_height(foot):
    return _text_lines(foot, WIDTH, 11) * 11 * 1.3 / 72 + 0.14 if foot else 0


GRIDS = {1: [(1, 1)], 2: [(1, 2)], 3: [(1, 3)], 4: [(1, 4), (2, 2)], 5: [(2, 3)], 6: [(2, 3)],
         7: [(2, 4)], 8: [(2, 4)]}


class Deck:
    def __init__(self):
        from pptx.util import Pt

        self.Pt = Pt
        self.prs, self.layouts = _presentation()
        self.seed = ''           # varies the designs per tender (kom_slides.choose)
        self.last_design = None  # the design of the last written slide, so the next one differs

    def _titled(self, layout, title, keep_body=True):
        slide = self.prs.slides.add_slide(self.layouts[layout])
        heading = _placeholder(slide, TITLE_IDX)
        heading.left, heading.top = _inches(LEFT), _inches(TITLE_TOP)
        heading.width, heading.height = _inches(WIDTH), _inches(TITLE_HEIGHT)
        heading.text_frame.text = _clip(title, TITLE_MAX)
        heading.text_frame.word_wrap = True
        for shape in list(slide.placeholders):
            if shape.placeholder_format.idx != TITLE_IDX and not (keep_body and shape.placeholder_format.idx == BODY_IDX):
                _remove(shape)
        return slide

    def cover(self, title, lines):
        slide = self.prs.slides.add_slide(self.layouts['cover'])
        heading = _placeholder(slide, TITLE_IDX)
        title = _clip(title, 160)
        heading.text_frame.text = title
        heading.text_frame.word_wrap = True
        size = _cover_size(title, heading.width / EMU)
        if size:   # a long name: the template's size, stepped down so it stays above the details box
            for paragraph in heading.text_frame.paragraphs:
                for run in paragraph.runs:
                    run.font.size = self.Pt(size)
        from pptx.enum.dml import MSO_THEME_COLOR

        box = slide.shapes.add_textbox(_inches(0.55), _inches(5.9), _inches(11.74), _inches(1.45))
        frame = box.text_frame
        frame.word_wrap = True
        for index, (label, value) in enumerate(lines):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            # One tab stop, so every value starts at the same place whatever the label length.
            tabs = etree.SubElement(paragraph._p.get_or_add_pPr(), qn('a:tabLst'))
            etree.SubElement(tabs, qn('a:tab'), pos=str(_inches(COVER_TAB)), algn='l')
            run = paragraph.add_run()
            run.text = f'{label}:\t{value}'
            run.font.size, run.font.bold = self.Pt(16), True
            # The cover layout's own title colour (theme background 1), readable on its photograph.
            run.font.color.theme_color = MSO_THEME_COLOR.BACKGROUND_1

    def bullets(self, title, entries, notes=()):
        """entries: [(text, level, style)] with style '' | 'bold' | 'italic'; split over slides as needed."""
        # An entry longer than one slide continues on the next slide instead of running off the body.
        split = []
        for text, level, style in entries:
            wrapped = textwrap.wrap(text, width=max(20, LINE_CHARS - 6 * level)) or ['']
            cap = BODY_LINES - (1 if style == 'bold' else 0) - 1
            split += [(' '.join(wrapped[start:start + cap]), level, style) for start in range(0, len(wrapped), cap)]
        pages, page, lines = [], [], 0
        for entry in split:
            needed = max(1, math.ceil(len(entry[0]) / (LINE_CHARS - 6 * entry[1]))) + (1 if entry[2] == 'bold' else 0)
            if page and lines + needed > BODY_LINES:
                pages.append(page)
                page, lines = [], 0
            page.append(entry)
            lines += needed
        pages.append(page)
        # A last page holding only the italic meeting prompt (one or two lines) joins the page before: the
        # line estimate is cautious, and a slide with nothing but the prompt is an empty slide.
        if (len(pages) > 1 and all(style == 'italic' for _, _, style in pages[-1])
                and sum(len(text) for text, _, _ in pages[-1]) <= 2 * LINE_CHARS):
            last = pages.pop()
            pages[-1] = pages[-1] + last
        for number, chunk in enumerate(pages):
            slide = self._titled('text', title if number == 0 else f'{title} (cont.)')
            body = _placeholder(slide, BODY_IDX)
            body.left, body.top = _inches(LEFT), _inches(BODY_TOP)
            body.width, body.height = _inches(WIDTH), _inches(BODY_HEIGHT)
            frame = body.text_frame
            frame.word_wrap = True
            for index, (text, level, style) in enumerate(chunk or [('', 0, '')]):
                paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
                paragraph.level = level
                run = paragraph.add_run()
                run.text = text
                run.font.size = self.Pt(BODY_PT)
                run.font.bold = style == 'bold' or None
                run.font.italic = style == 'italic' or None
            _notes(slide, notes)

    # --- shared parts ------------------------------------------------------------------------------

    def textbox(self, slide, left, top, width, height, paragraphs):
        """A text box; paragraphs: [(text, size, style)] with style '' | 'bold' | 'italic'."""
        box = slide.shapes.add_textbox(_inches(left), _inches(top), _inches(width), _inches(height))
        frame = box.text_frame
        frame.word_wrap = True
        for index, (text, size, style) in enumerate(paragraphs):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            run = paragraph.add_run()
            run.text = text
            run.font.size = self.Pt(size)
            run.font.bold = style == 'bold' or None
            run.font.italic = style == 'italic' or None
        return box

    def source(self, slide, text):
        """The slide's source line (bottom left, beside the template's logo)."""
        if text:
            self.textbox(slide, LEFT, SOURCE_TOP, SOURCE_WIDTH, 0.26, [(text, SOURCE_PT, 'italic')])

    def place_table(self, slide, left, top, columns, widths, rows, size=TABLE_PT):
        """A table in the company table style; returns its estimated height in inches."""
        shape = slide.shapes.add_table(len(rows) + 1, len(columns), _inches(left), _inches(top),
                                       _inches(sum(widths)), _inches(0.3 * (len(rows) + 1)))
        table = shape.table
        style = table._tbl.tblPr.find('{http://schemas.openxmlformats.org/drawingml/2006/main}tableStyleId')
        if style is None:
            style = etree.SubElement(table._tbl.tblPr, '{http://schemas.openxmlformats.org/drawingml/2006/main}tableStyleId')
        style.text = TABLE_STYLE
        for index, width in enumerate(widths):
            table.columns[index].width = _inches(width)
        total = 0
        for row_index, row in enumerate([columns] + list(rows)):
            height = row_height(row, widths, size)
            total += height
            table.rows[row_index].height = _inches(height)
            for col_index, value in enumerate(row):
                cell = table.cell(row_index, col_index)
                cell.margin_left = cell.margin_right = _inches(0.06)
                cell.margin_top = cell.margin_bottom = _inches(0.04)
                cell.text_frame.word_wrap = True
                cell.text_frame.text = str(value)
                for paragraph in cell.text_frame.paragraphs:
                    paragraph.space_before = paragraph.space_after = self.Pt(0)
                    for run in paragraph.runs:
                        run.font.size = self.Pt(size)
                        run.font.bold = True if row_index == 0 else None
        return total

    def _fill_body(self, slide, left, top, width, height, entries, size):
        """The template's body placeholder (its own bullets per level) holding `entries` [(text, level, style)]."""
        body = _placeholder(slide, BODY_IDX)
        body.left, body.top, body.width, body.height = _inches(left), _inches(top), _inches(width), _inches(height)
        frame = body.text_frame
        frame.word_wrap = True
        for index, (text, level, style) in enumerate(entries or [('', 0, '')]):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            paragraph.level = level
            if style == 'bold' and index:
                paragraph.space_before = self.Pt(size * 0.6)
            run = paragraph.add_run()
            run.text = text
            run.font.size = self.Pt(size + (1 if style == 'bold' else 0))
            run.font.bold = style == 'bold' or None
            run.font.italic = style == 'italic' or None

    # --- slide types -------------------------------------------------------------------------------

    def table(self, title, columns, widths, rows, notes=(), empty='None recorded.', source='', after=()):
        """A table over as many slides as its rows need; the header row repeats on every slide. `after`:
        lines [(text, style)] under the table on its last slide (on a slide of their own when there is no
        room); `source`: the source line of every slide."""
        rows = rows or [[empty] + [''] * (len(columns) - 1)]
        chars = _chars(widths, TABLE_PT)

        # A row taller than one slide continues on the next slide instead of being clipped.
        max_lines = max(1, int((TABLE_HEIGHT - row_height(columns, widths) - 0.12) / (TABLE_PT * 1.25 / 72)))
        expanded = []
        for row in rows:
            if _row_lines(row, chars) <= max_lines:
                expanded.append(row)
                continue
            pieces = [_wrapped(cell, per) for cell, per in zip(row, chars)]
            for start in range(0, max(len(piece) for piece in pieces), max_lines):
                expanded.append(['\n'.join(piece[start:start + max_lines]) for piece in pieces])
        rows = expanded

        pages, page, used = [], [], row_height(columns, widths)
        for row in rows:
            needed = row_height(row, widths)
            if page and used + needed > TABLE_HEIGHT:
                pages.append(page)
                page, used = [], row_height(columns, widths)
            page.append(row)
            used += needed
        pages.append(page)
        after_height = sum(_text_lines(text, sum(widths), 13) for text, _ in after) * 13 * 1.35 / 72 + 0.15
        for number, chunk in enumerate(pages):
            slide = self._titled('table', title if number == 0 else f'{title} (cont.)', keep_body=False)
            height = self.place_table(slide, LEFT, BODY_TOP, columns, widths, chunk)
            last = number == len(pages) - 1
            if last and after and BODY_TOP + height + 0.15 + after_height <= BODY_BOTTOM:
                self.textbox(slide, LEFT, BODY_TOP + height + 0.15, sum(widths), after_height,
                             [(text, 13, style) for text, style in after])
                after = ()
            self.source(slide, source)
            _notes(slide, notes)
        if after:
            slide = self._titled('text', f'{title} (cont.)', keep_body=False)
            self.textbox(slide, LEFT, BODY_TOP, WIDTH, BODY_BOTTOM - BODY_TOP, [(text, 14, style) for text, style in after])
            self.source(slide, source)
            _notes(slide, notes)

    def panel(self, title, groups, side=None, foot='', source='', notes=()):
        """Grouped points: [(heading, [bullet, ...])] in the template's body, with an optional table on the
        right: side = (caption, columns, widths, rows). Text steps down from 16 to 12 pt to fit one slide;
        groups that still do not fit continue on the next slide."""
        width = SIDE_LEFT - LEFT - 0.25 if side else WIDTH
        bottom = BODY_BOTTOM - (0.5 if foot else 0)
        room = bottom - BODY_TOP

        def height(chunk, size):
            lines = sum(1 + sum(_text_lines(bullet, width - 0.5, size) for bullet in bullets) for _, bullets in chunk)
            return lines * size * 1.3 / 72 + len(chunk) * size * 0.6 / 72

        size = next((size for size in (16, 15, 14, 13, 12) if height(groups, size) <= room), 12)
        pages, page = [], []
        for group in groups:
            if page and height(page + [group], size) > room:
                pages.append(page)
                page = []
            page.append(group)
        pages.append(page)
        for number, chunk in enumerate(pages):
            slide = self._titled('text', title if number == 0 else f'{title} (cont.)')
            entries = [entry for heading, bullets in chunk
                       for entry in [(heading, 0, 'bold')] + [(bullet, 1, '') for bullet in bullets]]
            self._fill_body(slide, LEFT, BODY_TOP, width, room, entries, size)
            if side and number == 0:
                caption, columns, widths, rows = side
                scale = SIDE_WIDTH / sum(widths)
                widths = [value * scale for value in widths]
                table_size = next((value for value in (12, 11, 10)
                                   if 0.4 + sum(row_height(row, widths, value) for row in [columns] + rows) <= room), 10)
                self.textbox(slide, SIDE_LEFT, BODY_TOP, SIDE_WIDTH, 0.35, [(caption, 15, 'bold')])
                self.place_table(slide, SIDE_LEFT, BODY_TOP + 0.4, columns, widths, rows, table_size)
            if foot and number == len(pages) - 1:
                self.textbox(slide, LEFT, bottom + 0.05, WIDTH, 0.45, [(foot, 11, '')])
            self.source(slide, source)
            _notes(slide, notes)

    def twin(self, title, left, right, foot='', source='', notes=(), strip=()):
        """Two tables side by side: left/right = (caption, columns, widths, rows), with an optional row of
        figure tiles above them (strip: [(label, value)]). False (nothing added) when they do not fit one
        slide at 10 pt or more; the caller then uses one table."""
        half = (WIDTH - 0.25) / 2
        strip_plan = self._strip_plan(strip) if strip else None
        if strip and strip_plan is None:
            return False
        top = BODY_TOP + (strip_plan[3] + 0.2 if strip_plan else 0)
        room = BODY_BOTTOM - top - 0.4 - (0.55 if foot else 0)
        parts = []
        for caption, columns, widths, rows in (left, right):
            scale = half / sum(widths)
            parts.append((caption, columns, [value * scale for value in widths], rows))
        size = next((size for size in (12, 11, 10)
                     if all(sum(row_height(row, widths, size) for row in [columns] + rows) <= room
                            for _, columns, widths, rows in parts)), None)
        if size is None:
            return False
        slide = self._titled('table', title, keep_body=False)
        if strip_plan:
            self._draw_strip(slide, strip, strip_plan, BODY_TOP)
        heights = []
        for index, (caption, columns, widths, rows) in enumerate(parts):
            left_at = LEFT + index * (half + 0.25)
            self.textbox(slide, left_at, top, half, 0.35, [(caption, 14, 'bold')])
            heights.append(self.place_table(slide, left_at, top + 0.4, columns, widths, rows, size))
        if foot:
            self.textbox(slide, LEFT, top + 0.4 + max(heights) + 0.12, WIDTH, 0.5, [(foot, 11, '')])
        self.source(slide, source)
        _notes(slide, notes)
        return True

    def flow(self, title, steps, groups, source='', notes=()):
        """A process route: steps [(title, detail)] as boxes joined by arrows, then grouped points below."""
        from pptx.enum.dml import MSO_THEME_COLOR
        from pptx.enum.shapes import MSO_SHAPE
        from pptx.enum.text import MSO_ANCHOR

        slide = self._titled('text', title)
        count = max(1, len(steps))
        gap = 0.32
        width = (WIDTH - gap * (count - 1)) / count
        top, height = BODY_TOP + 0.1, 1.65
        for index, (name, detail) in enumerate(steps):
            left = LEFT + index * (width + gap)
            box = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, _inches(left), _inches(top),
                                         _inches(width), _inches(height))
            box.fill.solid()
            box.fill.fore_color.theme_color = MSO_THEME_COLOR.ACCENT_1
            box.line.fill.background()
            frame = box.text_frame
            frame.word_wrap = True
            frame.vertical_anchor = MSO_ANCHOR.TOP
            frame.margin_left = frame.margin_right = _inches(0.08)
            frame.margin_top = _inches(0.1)
            for number, (text, size, bold) in enumerate(((name, 13, True), (detail, 10.5, None))):
                paragraph = frame.paragraphs[0] if number == 0 else frame.add_paragraph()
                run = paragraph.add_run()
                run.text = text
                run.font.size, run.font.bold = self.Pt(size), bold
                run.font.color.theme_color = MSO_THEME_COLOR.BACKGROUND_1
            if index < count - 1:
                arrow = slide.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, _inches(left + width + 0.05),
                                               _inches(top + height / 2 - 0.13), _inches(gap - 0.1), _inches(0.26))
                arrow.fill.solid()
                arrow.fill.fore_color.theme_color = MSO_THEME_COLOR.ACCENT_1
                arrow.line.fill.background()
        below = top + height + 0.3
        entries = [entry for heading, bullets in groups
                   for entry in [(heading, 0, 'bold')] + [(bullet, 1, '') for bullet in bullets]]
        lines = sum(1 + sum(_text_lines(bullet, WIDTH - 0.5, 14) for bullet in bullets) for _, bullets in groups)
        size = 14 if lines * 14 * 1.3 / 72 <= BODY_BOTTOM - below else 12
        self._fill_body(slide, LEFT, below, WIDTH, BODY_BOTTOM - below, entries, size)
        self.source(slide, source)
        _notes(slide, notes)

    # --- varied designs: each returns False and adds nothing when its content does not fit ---------

    def _shape(self, slide, kind, left, top, width, height, fill=None):
        from pptx.enum.shapes import MSO_SHAPE

        shape = slide.shapes.add_shape(getattr(MSO_SHAPE, kind), _inches(left), _inches(top),
                                       _inches(width), _inches(height))
        if fill is None:
            shape.fill.background()
        else:
            shape.fill.solid()
            shape.fill.fore_color.theme_color = fill
        shape.line.fill.background()
        shape.shadow.inherit = False
        return shape

    def _write(self, shape, paragraphs, margin=0.1, top=0.08, bottom=0.08, anchor='top', align='left'):
        """Text in a shape: paragraphs [(text, size, bold, colour, bullet)] (colour None: theme text 1)."""
        from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN

        frame = shape.text_frame
        frame.word_wrap = True
        frame.auto_size = MSO_AUTO_SIZE.NONE
        frame.vertical_anchor = {'middle': MSO_ANCHOR.MIDDLE, 'bottom': MSO_ANCHOR.BOTTOM}.get(anchor, MSO_ANCHOR.TOP)
        frame.margin_left = frame.margin_right = _inches(margin)
        frame.margin_top, frame.margin_bottom = _inches(top), _inches(bottom)
        for index, (text, size, bold, colour, bullet) in enumerate(paragraphs):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            paragraph.space_before = self.Pt(round(size * PARA_GAP) if index else 0)
            paragraph.space_after = self.Pt(0)
            paragraph.alignment = {'center': PP_ALIGN.CENTER}.get(align, PP_ALIGN.LEFT)
            if bullet:
                props = paragraph._p.get_or_add_pPr()
                props.set('marL', str(_inches(BULLET_INDENT)))
                props.set('indent', str(-_inches(BULLET_INDENT)))
                etree.SubElement(props, qn('a:buChar'), char='•')
            run = paragraph.add_run()
            run.text = text
            run.font.size = self.Pt(size)
            run.font.bold = bold or None
            run.font.color.theme_color = THEME.TEXT_1 if colour is None else colour

    @staticmethod
    def _card_text(heading, bullets, size, style):
        head = [(heading, size + (2 if style == 'rule' else 1), True,
                 THEME.BACKGROUND_1 if style == 'band' else THEME.ACCENT_1, False)]
        return head, [(text, size, False, None, True) for text in bullets]

    def _band(self, groups, width, size):
        """The heading band height shared by all band cards of one slide."""
        return max(_block(self._card_text(heading, bullets, size, 'band')[0], width - 0.2) for heading, bullets in groups) + 0.14

    def _need(self, groups, width, size, style):
        """The card height the tallest card of `groups` needs."""
        needs = []
        for heading, bullets in groups:
            head, body = self._card_text(heading, bullets, size, style)
            if style == 'band':
                needs.append(_block(body, width - 0.2) + 0.24)
            elif style == 'rule':
                needs.append(0.12 + _block(head + body, width - 0.2) + 0.2)
            else:   # bar
                needs.append(_block(head + body, width - 0.34) + 0.24)
        return max(needs) + (self._band(groups, width, size) if style == 'band' else 0)

    def _card(self, slide, left, top, width, height, heading, bullets, size, style, band=0.0):
        head, body = self._card_text(heading, bullets, size, style)
        if style == 'band':   # white card under a navy heading band
            card = self._shape(slide, 'RECTANGLE', left, top, width, height, THEME.BACKGROUND_1)
            self._write(card, body, top=band + 0.12, bottom=0.1)
            self._write(self._shape(slide, 'RECTANGLE', left, top, width, band, THEME.ACCENT_1), head,
                        top=0.07, bottom=0.07, anchor='middle')
        elif style == 'rule':   # open column under a teal rule
            self._shape(slide, 'RECTANGLE', left, top, width, 0.06, THEME.ACCENT_6)
            self._write(self._shape(slide, 'RECTANGLE', left, top + 0.06, width, height - 0.06), head + body,
                        top=0.08, bottom=0.08)
        else:                   # white card with a teal bar on the left
            card = self._shape(slide, 'RECTANGLE', left, top, width, height, THEME.BACKGROUND_1)
            self._write(card, head + body, margin=0.12, top=0.12, bottom=0.1)
            card.text_frame.margin_left = _inches(0.22)
            self._shape(slide, 'RECTANGLE', left, top, 0.07, height, THEME.ACCENT_6)

    def _grid_plan(self, groups, top, bottom, style, sizes=(16, 15, 14, 13, 12, 11, 10), max_rows=2):
        """(rows, columns, card width, card height, text size) for cards that fit; None when none fits."""
        for size in sizes:
            for rows, cols in GRIDS.get(len(groups), []):
                if rows > max_rows:
                    continue
                width = (WIDTH - CARD_GAP * (cols - 1)) / cols
                room = (bottom - top - CARD_GAP * (rows - 1)) / rows
                need = self._need(groups, width, size, style)
                if room > 0.6 and need <= room:
                    # Cards a little taller than their text, not stretched over an empty slide.
                    return rows, cols, width, min(room, need * 1.12 + 0.3), size
        return None

    def _draw_grid(self, slide, groups, top, plan, style):
        rows, cols, width, height, size = plan
        band = self._band(groups, width, size) if style == 'band' else 0
        for index, (heading, bullets) in enumerate(groups):
            row, col = divmod(index, cols)
            in_row = min(cols, len(groups) - row * cols)
            offset = (WIDTH - in_row * width - (in_row - 1) * CARD_GAP) / 2   # a short last row is centred
            self._card(slide, LEFT + offset + col * (width + CARD_GAP), top + row * (height + CARD_GAP),
                       width, height, heading, bullets, size, style, band)

    def _strip_plan(self, tiles):
        """(tile width, gap, value size, height) for a row of figure tiles [(label, value)]; None if too long."""
        if not 1 <= len(tiles) <= 6:
            return None
        gap = 0.18
        width = (WIDTH - gap * (len(tiles) - 1)) / len(tiles)
        big = all(len(str(value)) <= 8 for _, value in tiles)
        for size in ((26,) if big else (13, 12, 11)):
            height = max(_block(self._tile_text(label, value, size, big), width - 0.2) for label, value in tiles) + 0.2
            if height <= 1.3:
                return width, gap, size, height
        return None

    @staticmethod
    def _tile_text(label, value, size, big):
        label_line = (str(label).upper(), 9.5, True, THEME.ACCENT_6, False)
        value_line = (str(value), size, True, THEME.ACCENT_1, False)
        return [value_line, label_line] if big else [label_line, value_line]

    def _draw_strip(self, slide, tiles, plan, top):
        width, gap, size, height = plan
        big = size >= 20
        for index, (label, value) in enumerate(tiles):
            left = LEFT + index * (width + gap)
            tile = self._shape(slide, 'RECTANGLE', left, top, width, height, THEME.BACKGROUND_1)
            self._write(tile, self._tile_text(label, value, size, big), top=0.1, bottom=0.08,
                        anchor='middle', align='center' if big else 'left')
            self._shape(slide, 'RECTANGLE', left, top + height - 0.05, width, 0.05, THEME.ACCENT_1)

    def cards(self, title, groups, style='band', strip=(), foot='', source='', notes=()):
        """Grouped points [(heading, [bullet])] as 2–8 cards ('band', 'rule' or 'bar' style), with an
        optional row of figure tiles above (strip: [(label, value)]) and a foot line."""
        groups = [(heading, [text for text in bullets if text]) for heading, bullets in groups]
        groups = [group for group in groups if group[1]]
        if not 2 <= len(groups) <= 8:
            return False
        strip_plan = self._strip_plan(strip) if strip else None
        if strip and strip_plan is None:
            return False
        top = BODY_TOP + (strip_plan[3] + 0.25 if strip_plan else 0)
        bottom = BODY_BOTTOM - _foot_height(foot)
        plan = self._grid_plan(groups, top, bottom, style)
        if plan is None:
            return False
        slide = self._titled('text', title, keep_body=False)
        if strip_plan:
            self._draw_strip(slide, strip, strip_plan, BODY_TOP)
        self._draw_grid(slide, groups, top, plan, style)
        if foot:
            self.textbox(slide, LEFT, bottom + 0.06, WIDTH, _foot_height(foot), [(foot, 11, '')])
        self.source(slide, source)
        _notes(slide, notes)
        return True

    def chevrons(self, title, steps, groups, source='', notes=()):
        """A process route as chevrons [(title, detail)], details under each, then the groups as columns."""
        count = len(steps)
        if not 3 <= count <= 7:
            return False
        gap, top, high = 0.05, BODY_TOP + 0.1, 0.72
        width = (WIDTH - gap * (count - 1)) / count
        inner = width - high - 0.12   # the chevron's points take about half its height on each side

        def fits(name, size):   # at most two lines, and no word wider than the line (no broken words)
            longest = max((len(word) for word in name.split()), default=0)
            return (_block([(name, size, True, None, False)], inner) <= 2.1 * size * LINE_SPACING / 72
                    and longest * size * 0.62 / 72 <= inner)

        name_size = next((size for size in (12, 11, 10) if all(fits(name, size) for name, _ in steps)), None)
        details = lambda size: max(_block([(detail, size, False, None, False)], width - 0.12) for _, detail in steps)
        detail_size = next((size for size in (12, 11, 10) if details(size) <= 1.7), None)
        if name_size is None or detail_size is None:
            return False
        below = top + high + 0.15 + details(detail_size) + 0.3
        plan = self._grid_plan(groups, below, BODY_BOTTOM, 'rule', sizes=(13, 12, 11, 10), max_rows=1) if groups else None
        if groups and plan is None:
            return False
        slide = self._titled('text', title, keep_body=False)
        for index, (name, detail) in enumerate(steps):
            left = LEFT + index * (width + gap)
            shape = self._shape(slide, 'PENTAGON' if index == 0 else 'CHEVRON', left, top, width, high,
                                THEME.ACCENT_1 if index % 2 == 0 else THEME.ACCENT_6)
            self._write(shape, [(name, name_size, True, THEME.BACKGROUND_1, False)], margin=0.03, top=0.03,
                        bottom=0.03, anchor='middle', align='center')
            box = slide.shapes.add_textbox(_inches(left), _inches(top + high + 0.1), _inches(width), _inches(1.8))
            self._write(box, [(detail, detail_size, False, None, False)], margin=0.06, top=0.02)
        if plan:
            self._draw_grid(slide, groups, below, plan, 'rule')
        self.source(slide, source)
        _notes(slide, notes)
        return True

    def steps(self, title, steps, groups, source='', notes=()):
        """Numbered steps down the left [(title, detail)], the groups in a navy panel on the right."""
        count = len(steps)
        if not 2 <= count <= 8:
            return False
        room = BODY_BOTTOM - BODY_TOP
        left_width = 7.1 if groups else WIDTH
        text_width = left_width - 0.62
        for size in (14, 13, 12, 11):
            rows = [[(name, size, True, THEME.ACCENT_1, False), (detail, size - 2, False, None, False)]
                    for name, detail in steps]
            heights = [max(0.46, _block(row, text_width - 0.1) + 0.08) for row in rows]
            spacing = 0.14
            if sum(heights) + spacing * (count - 1) <= room:
                break
        else:
            return False
        panel_width = WIDTH - left_width - 0.3
        panel = None
        for panel_size in (13, 12, 11, 10):
            panel = [entry for heading, bullets in groups
                     for entry in [(heading, panel_size + 1, True, THEME.BACKGROUND_1, False)]
                     + [(text, panel_size, False, THEME.BACKGROUND_1, True) for text in bullets]]
            if _block(panel, panel_width - 0.36) + 0.4 <= room:
                break
        else:
            if groups:
                return False
        slide = self._titled('text', title, keep_body=False)
        tops, at = [], BODY_TOP
        for height in heights:
            tops.append(at)
            at += height + spacing
        if count > 1:   # the thread joining the numbers
            self._shape(slide, 'RECTANGLE', LEFT + 0.2, tops[0] + 0.21, 0.03, tops[-1] - tops[0], THEME.ACCENT_6)
        for number, (row, row_top, height) in enumerate(zip(rows, tops, heights), 1):
            dot = self._shape(slide, 'OVAL', LEFT, row_top, 0.42, 0.42, THEME.ACCENT_6)
            self._write(dot, [(str(number), 14, True, THEME.BACKGROUND_1, False)], margin=0, top=0, bottom=0,
                        anchor='middle', align='center')
            box = slide.shapes.add_textbox(_inches(LEFT + 0.6), _inches(row_top), _inches(text_width), _inches(height))
            self._write(box, row, margin=0.05, top=0.02, bottom=0)
        if groups:
            left = LEFT + left_width + 0.3
            height = min(room, _block(panel, panel_width - 0.36) + 0.5)
            self._write(self._shape(slide, 'RECTANGLE', left, BODY_TOP, panel_width, height, THEME.ACCENT_1),
                        panel, margin=0.18, top=0.18, bottom=0.12)
        self.source(slide, source)
        _notes(slide, notes)
        return True

    def callout_table(self, title, columns, widths, rows, heading, bullets, source='', notes=()):
        """A table on the left and a navy callout (heading, bullets) on the right, on one slide."""
        if not rows or not bullets:
            return False
        room = BODY_BOTTOM - BODY_TOP
        table_width = 7.55
        widths = [value * table_width / sum(widths) for value in widths]
        size = next((size for size in (12, 11, 10)
                     if sum(row_height(row, widths, size) for row in [columns] + rows) <= room), None)
        width = WIDTH - table_width - 0.3
        text = None
        for text_size in (14, 13, 12, 11):
            text = [(heading, text_size + 2, True, THEME.BACKGROUND_1, False)] + \
                   [(entry, text_size, False, THEME.BACKGROUND_1, True) for entry in bullets]
            if _block(text, width - 0.4) + 0.45 <= room:
                break
        else:
            return False
        if size is None:
            return False
        slide = self._titled('table', title, keep_body=False)
        self.place_table(slide, LEFT, BODY_TOP, columns, widths, rows, size)
        height = min(room, _block(text, width - 0.4) + 0.55)
        self._write(self._shape(slide, 'RECTANGLE', LEFT + table_width + 0.3, BODY_TOP, width, height, THEME.ACCENT_1),
                    text, margin=0.2, top=0.2, bottom=0.12)
        self.source(slide, source)
        _notes(slide, notes)
        return True

    def timeline(self, title, items, source='', notes=()):
        """Milestones [(milestone, date or status)] on a line, labels above and below in turn."""
        count = len(items)
        if not 3 <= count <= 8:
            return False
        slot = WIDTH / count
        width = min(2 * slot - 0.2, 3.4)
        line = BODY_TOP + 2.75
        room = min(line - 0.35 - BODY_TOP, BODY_BOTTOM - line - 0.35)
        text, size = None, None
        for size in (17, 16, 15, 14, 13, 12, 11, 10):
            text = [[(when, size + 1, True, THEME.ACCENT_6, False), (name, size, False, None, False)]
                    for name, when in items]
            if max(_block(entry, width - 0.12) for entry in text) + 0.1 <= room:
                break
        else:
            return False
        slide = self._titled('text', title, keep_body=False)
        self._shape(slide, 'RECTANGLE', LEFT, line - 0.025, WIDTH, 0.05, THEME.ACCENT_1)
        for index, entry in enumerate(text):
            centre = LEFT + slot * (index + 0.5)
            need = _block(entry, width - 0.12) + 0.1
            above = index % 2 == 0
            self._shape(slide, 'RECTANGLE', centre - 0.01, line - 0.3 if above else line, 0.02, 0.3, THEME.ACCENT_6)
            self._shape(slide, 'OVAL', centre - 0.13, line - 0.13, 0.26, 0.26, THEME.ACCENT_6)
            left = min(max(centre - width / 2, LEFT), LEFT + WIDTH - width)
            box = slide.shapes.add_textbox(_inches(left), _inches(line - 0.32 - need if above else line + 0.32),
                                           _inches(width), _inches(need))
            self._write(box, entry, margin=0.06, top=0.02, bottom=0.02, anchor='bottom' if above else 'top',
                        align='center')
        self.source(slide, source)
        _notes(slide, notes)
        return True

    def end(self):
        slide = self.prs.slides.add_slide(self.layouts['end'])
        heading = _placeholder(slide, TITLE_IDX)
        heading.text_frame.text = 'Thank you'

    def save(self):
        buffer = io.BytesIO()
        self.prs.core_properties.title = 'Bid kick-off meeting'
        self.prs.save(buffer)
        return buffer.getvalue()


def _facts(item):
    # A fact the record shortened ('…') is shown to its last full sentence (the record keeps it as read).
    return [(_whole(fact.get('text'), 400), 0, '') for fact in item.get('facts') or []]


def _discussion(item):
    entries = []
    if item.get('prompt'):
        entries.append((item['prompt'], 0, 'italic'))
    if item.get('notes'):
        entries.append(('Discussion', 0, 'bold'))
        entries += [(_text(line), 1, '') for line in item['notes'].split('\n') if _text(line)]
    return entries


QUALIFICATION_CATEGORIES = ('technical_qualification', 'commercial_qualification', 'scope_assumption')
DECK_KEY_REQUIREMENTS = 5     # critical requirements shown on the slide; the full list stays in the record
DECK_LISTED_DELIVERABLES = 10


def _deliverable_entries(item, listed):
    """The deliverables slide: the register summarised in one line (the full register stays in the
    KOM record), then the item's other facts."""
    entries = [(text, level, style) for text, level, style in _facts(item)
               if not text.startswith('Deliverables register:')]
    if listed:
        titles = '; '.join(_whole(entry['title'], 160) for entry in listed[:DECK_LISTED_DELIVERABLES])
        more = f' and {len(listed) - DECK_LISTED_DELIVERABLES} more' if len(listed) > DECK_LISTED_DELIVERABLES else ''
        entries.insert(0, (f"Deliverables register ({len(listed)} in the KOM record): {titles}{more}", 0, ''))
    if not entries and item.get('empty_note'):
        entries = [(item['empty_note'], 0, 'italic')]
    return entries


def _requirement_entries(registers, compliance):
    """Compliance status and the few most critical mandatory requirements, as lines (no long table)."""
    from .kom_registers import COMPLIANCE

    requirements = (registers.get('requirements') or {}).get('items') or []
    if not requirements:
        return []
    tally = {}
    for entry in requirements:
        status = (compliance.get(entry['id']) or {}).get('status', 'open')
        tally[status] = tally.get(status, 0) + 1
    entries = [('Compliance status (bid team): ' + '; '.join(f'{COMPLIANCE[key]}: {tally[key]}'
                                                            for key in COMPLIANCE if key in tally), 0, 'bold')]
    shown, seen = [], set()
    for entry in requirements:   # the same requirement read twice (two ids) is shown once
        key = _text(entry['text']).casefold()
        if key not in seen:
            seen.add(key)
            shown.append(entry)
    # A requirement whose read text stops mid-sentence stays in the record but is not a key line.
    complete = [entry for entry in shown if re.search(r'[.;:)!?]$', _text(entry['text']))]
    shown = complete if complete else shown
    entries += [(f"{_whole(entry['text'])} ({entry.get('status_label') or 'open'})", 1, '')
                for entry in shown[:DECK_KEY_REQUIREMENTS]]
    return entries


def _quantity_table(deck, quantities):
    """One 'Scope of work – package quantities' table: each sheet's quantities by scope column, as the
    tender states them (never added across scopes or kinds); the tender notes and sources in the notes."""
    from .kom_quantities import sheet_line

    sheets = quantities.get('sheets') or []
    if not sheets:
        return
    rows, notes = [], []
    for sheet in sheets:
        package, scopes, stated = sheet_line(sheet, '\n')   # one line per scope column, title whole
        if sheet.get('issues'):
            scopes += '\nTotals disagree: see Clarifications to raise'
        rows.append([package, scopes or '-', stated or '-',
                     ', '.join(part for part in (sheet.get('source_file'), sheet.get('source_page')) if part)])
        written = ' '.join(f"{note['number']}) {note['text']}" if note['number'] else note['text']
                           for note in sheet.get('notes') or [])
        notes.append(f"- Package {sheet['package']} ({sheet.get('source_file')}, {sheet.get('source_page')})"
                     + (f": notes {written}" if written else ''))
        notes += [f"  To clarify: {issue}" for issue in sheet.get('issues') or []]
    deck.table('Scope of work – package quantities',
               ['Package', 'Quantities by scope (tender sheet)', 'Quantities in the tender notes', 'Source'],
               [4.4, 3.3, 2.5, 1.78], rows, notes=notes)


def _when(value, pattern='%d %b %Y'):
    return value.astimezone(ZONE).strftime(pattern) if value else ''


def _bid_manager(row):
    return next((person['name'] for person in row.attendees or []
                 if 'bid manager' in (person.get('role') or '').casefold()), '')


def render_deck(row, deal, *, quote=None):
    """PPTX bytes of the KOM presentation for the record `row` (draft or approved)."""
    from .kom import CATEGORIES

    from .kom_slides import basic_rows, render as render_written, slide_notes, source_line

    deck = Deck()
    # The same opportunity keeps the same designs on every rebuild; other opportunities look different.
    deck.seed = str(getattr(row, 'opportunity_id', '') or getattr(deal, 'pk', '') or '')
    client = deal.client.company_name if deal.client_id else ''
    items = [item for item in row.agenda if item.get('included', True)]
    deck.cover(deal.deal_name, [('Customer', client or 'To be confirmed'), ('Topic', 'Bid kick-off meeting'),
                                ('Date', _when(row.meeting_at) or 'To be confirmed'),
                                ('Bid submission', deal.submission_due_date.strftime('%d %b %Y')
                                 if deal.submission_due_date else 'To be confirmed'),
                                ('Proposal', quote.quote_number if quote else deal.deal_code)])

    registers = row.registers or {}
    # The AI writer's checked slide text (kom_writer); a component without it is drawn from its facts.
    written = (registers.get('kom_writer') or {}).get('slides') or {}
    basic = next((item for item in items if item['key'] == 'basic_info'), {'facts': []})
    rows = []
    for fact in basic.get('facts') or []:
        label, _, value = _text(fact.get('text')).partition(': ')
        rows.append([label, value] if value else ['', label])
    extra, refs = basic_rows(written, [entry[0] for entry in rows], [entry[1] for entry in rows])
    rows += extra
    rows.append(['Bid manager', _bid_manager(row) or 'To be confirmed in the meeting'])
    rows.append(['Meeting', ', '.join(part for part in (_when(row.meeting_at, '%d %b %Y, %H:%M'), row.location)
                                      if part) or 'To be confirmed'])
    notes = [_source_line(fact) for fact in basic.get('facts') or []]
    if refs:
        notes += slide_notes({'refs': refs})
    deck.table('Basic information', ['Item', 'Details'], [3.2, 8.55], rows, notes=notes,
               source=source_line({**refs, 'record': {'kind': 'record'}}) if refs else '')

    by_key = {item['key']: item for item in items}
    strategy = by_key.get('strategy') or {}
    # The 12 KOM components; risks and the strategy item are shown after them or merged into them.
    for item in items:
        key = item['key']
        if key in ('basic_info', 'risks', 'strategy'):
            continue
        if render_written(deck, item, written, registers, row):
            if item.get('notes'):   # the team's discussion notes follow the written slide
                deck.bullets(f"{item['title']}: discussion", _discussion({**item, 'prompt': ''}))
            continue
        notes = [_source_line(fact) for fact in item.get('facts') or []]
        if key == 'disciplines' and registers.get('disciplines'):
            table_rows = [[entry['name'], entry.get('requirements') or '-', entry.get('deliverables') or '-',
                           '\n'.join(_whole(activity['text'], 220) for activity in (entry.get('activities') or [])[:2])
                           or '-'] for entry in registers['disciplines']]
            deck.table(item['title'], ['Discipline', 'Tender requirements', 'Deliverables', 'Typical activities (tender)'],
                       [2.4, 1.5, 1.3, 6.78], table_rows, notes=notes + ([item['prompt']] if item.get('prompt') else []))
            if item.get('notes'):
                deck.bullets(f"{item['title']}: discussion", _discussion({**item, 'prompt': ''}))
            continue
        entries = _facts(item) or ([(item['empty_note'], 0, 'italic')] if item.get('empty_note') else [])
        if key == 'deliverables':
            entries = _deliverable_entries(item, registers.get('deliverables') or [])
        elif key == 'requirements':
            entries += _requirement_entries(registers, row.compliance or {})
        extra = []
        if key == 'approach' and (strategy.get('facts') or strategy.get('notes')):
            # The proposal strategy agreed in the meeting belongs with the technical approach.
            extra = [('Proposal strategy', 0, 'bold')] + [(text, 1, '') for text, _, _ in _facts(strategy)]
            extra += [(_text(line), 1, '') for line in (strategy.get('notes') or '').split('\n') if _text(line)]
            notes += [_source_line(fact) for fact in strategy.get('facts') or []]
        if key == 'inputs':
            agreed = [entry for entry in row.decisions or [] if entry.get('category') in QUALIFICATION_CATEGORIES]
            if agreed:
                count = len(agreed)
                extra = [(f"Qualifications and assumptions agreed: {count} (see KOM decisions)", 0, 'bold')]
        deck.bullets(item['title'], entries + extra + _discussion(item), notes=notes)
        if key == 'scope':
            _quantity_table(deck, registers.get('package_quantities') or {})

    # Internal meeting sections, each only when the record holds something for it.
    risks = by_key.get('risks') or {}
    if risks.get('facts') or risks.get('notes'):
        deck.bullets(risks['title'], _facts(risks) + _discussion({**risks, 'prompt': ''}),
                     notes=[_source_line(fact) for fact in risks.get('facts') or []])
    questions = [entry for entry in row.clarifications or [] if entry.get('include', True)]
    if questions:
        deck.table('Clarifications to raise', ['No.', 'Question', 'Source'], [0.6, 8.6, 2.78],
                   [[index, _clip(entry['question'], 400),
                     ', '.join(part for part in (entry.get('source_file'), entry.get('source_page')) if part)
                     or 'Bid team'] for index, entry in enumerate(questions, 1)])
    titles = {item['key']: item['title'] for item in row.agenda}
    if row.actions:
        deck.table('Bid preparation actions', ['No.', 'Action', 'Owner', 'Due', 'Status'],
                   [0.6, 6.4, 2.3, 1.4, 1.28],
                   [[index, entry['task'] + (f"\n({titles[entry['agenda_key']]})"
                                             if titles.get(entry.get('agenda_key')) else ''),
                     entry.get('owner') or 'To assign', entry.get('due') or 'To agree',
                     'Done' if entry.get('status') == 'done' else 'Open']
                    for index, entry in enumerate(row.actions, 1)])
    if row.decisions:
        deck.table('KOM decisions', ['No.', 'Category', 'Decision', 'Reference / justification'],
                   [0.6, 2.3, 5.6, 3.48],
                   [[index, CATEGORIES.get(entry.get('category'), ''), entry.get('text') or '',
                     ' / '.join(part for part in (entry.get('reference'), entry.get('justification')) if part) or '-']
                    for index, entry in enumerate(row.decisions, 1)])
    deck.end()
    return deck.save()
