"""Rich content blocks: Word paragraphs and tables kept with their exact formatting.

An approved reference document (a proposal draft the bid team approved) is stored per item as
reviewable blocks. Each block keeps its plain text where the review and edit screens read it
(`text`; for tables `columns` and `rows`) and, under `rich`, the Word formatting of that text:
paragraph, run, table, row and cell properties as WordprocessingML property elements. Only
property elements in the WordprocessingML namespace are accepted, never relationships, fields or
embedded objects, so a stored block cannot carry anything but formatting and text.

A reviewer who changes a block's text keeps its paragraph formatting; the changed text takes the
formatting of the block's first run. Block types:

    paragraph  {'type', 'text', 'rich': {'ppr', 'runs': [{'t', 'rpr'}]}}
    table      {'type', 'columns', 'rows', 'rich': {'tblpr', 'grid', 'rows': [{'trpr', 'cells':
                [{'tcpr', 'blocks'}]}]}}
    upload     {'type', 'title', 'text', 'rich': <paragraph rich>}: the "Upload the …" page line,
               replaced by the uploaded document wherever the same title appears.

Run text uses "\\t" for a tab, "\\n" for a line break and "\\f" for a page break.
"""
from __future__ import annotations

import copy
import re

from lxml import etree

from .table_layout import (NARROW_MARGINS, SHORT_ROW, minimum_width, content_widths, printed_cells, row_height, share_widths,
                           too_wide, valid_layout)

W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
XML_NS = 'http://www.w3.org/XML/1998/namespace'
PROPERTY_TAGS = {'ppr': 'pPr', 'rpr': 'rPr', 'tblpr': 'tblPr', 'trpr': 'trPr', 'tcpr': 'tcPr'}
# Change tracking, section breaks and numbering-free revisions never enter stored content.
DROPPED_PROPERTIES = {'sectPr', 'pPrChange', 'rPrChange', 'tblPrChange', 'trPrChange', 'tcPrChange', 'ins', 'del'}
UPLOAD = re.compile(r'Upload (?:the |Document: )(.+)')
MAX_DEPTH = 3
MAX_TEXT = 20_000


def upload_titles(blocks):
    titles = []
    for block in blocks:
        if block.get('type') == 'upload' and block.get('title'):
            titles.append(block['title'])
        elif block.get('type') == 'paragraph' and block.get('source') == 'generated':
            match = UPLOAD.fullmatch(str(block.get('text') or '').strip())
            if match:
                titles.append(match[1].strip())
        elif block.get('type') == 'table':
            for row in (block.get('rich') or {}).get('rows') or []:
                for cell in row['cells']:
                    titles.extend(upload_titles(cell['blocks']))
    return titles


class RichBlockError(ValueError):
    """A rich block is not valid stored content."""


def w(tag):
    return f'{{{W_NS}}}{tag}'


def _local(element):
    return etree.QName(element).localname


# --- reading Word XML -----------------------------------------------------------------------

def _clean_props(element):
    """Property element → canonical XML string (attributes outside the w: namespace removed)."""
    if element is None:
        return None
    element = copy.deepcopy(element)
    for child in list(element.iter()):
        if not isinstance(child.tag, str):
            child.getparent().remove(child)
            continue
        if etree.QName(child).namespace != W_NS or _local(child) in DROPPED_PROPERTIES:
            if child is not element and child.getparent() is not None:
                child.getparent().remove(child)
            continue
        for name in list(child.attrib):
            if etree.QName(name).namespace != W_NS or etree.QName(name).localname.startswith('rsid'):
                del child.attrib[name]
    for child in list(element.iter()):
        if isinstance(child.tag, str) and _local(child).startswith('rsid'):
            child.getparent().remove(child)
    xml = etree.tostring(element, encoding='unicode')
    return re.sub(r'\s+xmlns:\w+="[^"]+"', '', xml) if len(element) or element.attrib else None


def _run_text(run):
    parts = []
    for child in run:
        name = _local(child) if isinstance(child.tag, str) else ''
        if name == 't':
            parts.append(child.text or '')
        elif name == 'tab':
            parts.append('\t')
        elif name == 'br':
            parts.append('\f' if child.get(w('type')) == 'page' else '\n')
        elif name == 'cr':
            parts.append('\n')
        elif name == 'noBreakHyphen':
            parts.append('‑')
        elif name == 'sym':
            parts.append(chr(int(child.get(w('char'), '20'), 16)))
    return ''.join(parts)


def _paragraph_runs(paragraph):
    """Runs of a paragraph in reading order (hyperlinks, smart tags and inserted text included)."""
    runs, in_field = [], 0
    for run in paragraph.iter(w('r')):
        if any(_local(a) in ('del', 'moveFrom') for a in run.iterancestors() if isinstance(a.tag, str)):
            continue
        for marker in run.findall(w('fldChar')):
            kind = marker.get(w('fldCharType'))
            in_field = 1 if kind == 'begin' else 2 if kind == 'separate' else 0
        if in_field == 1 or run.find(w('instrText')) is not None:
            continue
        if run.find(f'.//{w("drawing")}') is not None or run.find(f'.//{w("pict")}') is not None:
            raise RichBlockError('An approved reference may hold pictures only in the layout (cover, dividers).')
        text = _run_text(run)
        if text:
            runs.append({'t': text, 'rpr': _clean_props(run.find(w('rPr')))})
    merged = []
    for run in runs:
        if merged and merged[-1]['rpr'] == run['rpr']:
            merged[-1]['t'] += run['t']
        else:
            merged.append(run)
    return merged


def paragraph_block(paragraph):
    runs = _paragraph_runs(paragraph)
    rich = {'ppr': _clean_props(paragraph.find(w('pPr'))), 'runs': runs}
    text = ''.join(run['t'] for run in runs)
    match = UPLOAD.fullmatch(text.strip())
    if match:
        return {'type': 'upload', 'title': match[1].strip(), 'text': text.strip(), 'rich': rich}
    return {'type': 'paragraph', 'text': text, 'rich': rich}


def table_block(table, depth=0):
    if depth >= MAX_DEPTH:
        raise RichBlockError('Tables are nested too deeply.')
    grid = [int(col.get(w('w'), '0')) for col in table.findall(f'{w("tblGrid")}/{w("gridCol")}')]
    rows = []
    for row in table.findall(w('tr')):
        cells = []
        for cell in row.findall(w('tc')):
            cells.append({'tcpr': _clean_props(cell.find(w('tcPr'))), 'blocks': element_blocks(list(cell), depth + 1)})
        rows.append({'trpr': _clean_props(row.find(w('trPr'))), 'cells': cells})
    rich = {'tblpr': _clean_props(table.find(w('tblPr'))), 'grid': grid, 'rows': rows}
    return _project_table({'type': 'table', 'rich': rich})


def element_blocks(elements, depth=0):
    """Body (or cell) elements → rich blocks. Bookmarks, section properties and other markers
    are layout, not content, and are skipped."""
    blocks = []
    for element in elements:
        if not isinstance(element.tag, str):
            continue
        name = _local(element)
        if name == 'p':
            blocks.append(paragraph_block(element))
        elif name == 'tbl':
            blocks.append(table_block(element, depth))
        elif name == 'sdt':
            content = element.find(w('sdtContent'))
            if content is not None:
                blocks.extend(element_blocks(list(content), depth))
    return blocks


def cell_text(cell):
    return '\n'.join(block_text(block) for block in cell['blocks']).strip()


def block_text(block):
    if block.get('type') == 'table':
        return '\n'.join(' | '.join(row) for row in [block.get('columns') or []] + (block.get('rows') or []))
    return block.get('text') or ''


def _project_table(block):
    texts = [[cell_text(cell) for cell in row['cells']] for row in block['rich']['rows']]
    block['columns'], block['rows'] = (texts[0], texts[1:]) if texts else ([], [])
    return block


# --- validation (stored and reviewer-edited content) ----------------------------------------

def _parse_props(xml, key):
    if xml is None:
        return None
    if not isinstance(xml, str) or len(xml) > 20_000:
        raise RichBlockError('Formatting must be a WordprocessingML property element.')
    try:
        element = etree.fromstring(xml if 'xmlns:w=' in xml else
                                   xml.replace(f'<w:{PROPERTY_TAGS[key]}', f'<w:{PROPERTY_TAGS[key]} xmlns:w="{W_NS}"', 1),
                                   parser=etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))
    except etree.XMLSyntaxError:
        raise RichBlockError('Formatting is not well-formed.') from None
    if element.tag != w(PROPERTY_TAGS[key]):
        raise RichBlockError(f'Expected {PROPERTY_TAGS[key]} formatting.')
    for child in element.iter():
        if not isinstance(child.tag, str) or etree.QName(child).namespace != W_NS or _local(child) in DROPPED_PROPERTIES:
            raise RichBlockError('Formatting may hold WordprocessingML properties only.')
        if any(etree.QName(name).namespace not in (W_NS, None) for name in child.attrib):
            raise RichBlockError('Formatting attributes must be WordprocessingML attributes.')
    return element


def _check_text(value, label):
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise RichBlockError(f'{label} must be text of at most {MAX_TEXT} characters.')
    return value


def _check_runs(rich):
    runs = rich.get('runs')
    if not isinstance(runs, list) or len(runs) > 400:
        raise RichBlockError('A paragraph has at most 400 runs.')
    for run in runs:
        if not isinstance(run, dict) or set(run) - {'t', 'rpr'}:
            raise RichBlockError('A run has text and formatting only.')
        _check_text(run.get('t'), 'Run text')
        _parse_props(run.get('rpr'), 'rpr')


def validate_block(block, depth=0):
    """Check one stored or edited rich block; returns it with text and formatting in step."""
    if not isinstance(block, dict) or not isinstance(block.get('rich'), dict):
        raise RichBlockError('A rich block has rich formatting.')
    kind, rich = block.get('type'), block['rich']
    if kind in ('paragraph', 'upload'):
        if set(rich) - {'ppr', 'runs'}:
            raise RichBlockError('Paragraph formatting has ppr and runs only.')
        _parse_props(rich.get('ppr'), 'ppr')
        _check_runs(rich)
        text = _check_text(block.get('text', ''), 'Paragraph text')
        if kind == 'upload':
            title = block.get('title')
            if not isinstance(title, str) or not title.strip() or len(title) > 300:
                raise RichBlockError('An upload page names the document to upload.')
            return {'type': 'upload', 'title': title.strip(), 'text': text, 'rich': _sync_runs(rich, text)}
        return {**{k: v for k, v in block.items() if k in ('citations', 'source', 'ref')},
                'type': 'paragraph', 'text': text, 'rich': _sync_runs(rich, text)}
    if kind == 'table':
        if depth >= MAX_DEPTH or set(rich) - {'tblpr', 'grid', 'rows'}:
            raise RichBlockError('A table has table formatting, a grid and rows.')
        _parse_props(rich.get('tblpr'), 'tblpr')
        grid, rows = rich.get('grid'), rich.get('rows')
        if not isinstance(grid, list) or not 1 <= len(grid) <= 64 or any(type(g) is not int or not 0 <= g <= 40_000 for g in grid):
            raise RichBlockError('A table grid has 1 to 64 column widths.')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
            raise RichBlockError('A table has 1 to 2000 rows.')
        checked = []
        for row in rows:
            if not isinstance(row, dict) or set(row) - {'trpr', 'cells'} or not isinstance(row.get('cells'), list) \
                    or not 1 <= len(row['cells']) <= 64:
                raise RichBlockError('A table row has 1 to 64 cells.')
            _parse_props(row.get('trpr'), 'trpr')
            cells = []
            for cell in row['cells']:
                if not isinstance(cell, dict) or set(cell) - {'tcpr', 'blocks'} or not isinstance(cell.get('blocks'), list):
                    raise RichBlockError('A table cell has formatting and blocks.')
                _parse_props(cell.get('tcpr'), 'tcpr')
                cells.append({'tcpr': cell.get('tcpr'), 'blocks': [validate_block(b, depth + 1) for b in cell['blocks']]})
            checked.append({'trpr': row.get('trpr'), 'cells': cells})
        result = {'type': 'table', 'rich': {'tblpr': rich.get('tblpr'), 'grid': list(grid), 'rows': checked}}
        _apply_cell_edits(result, block)
        return {**{k: v for k, v in block.items() if k in ('citations', 'source', 'ref')}, **_project_table(result)}
    raise RichBlockError('Rich blocks are paragraphs, tables or upload pages.')


def _sync_runs(rich, text):
    """Keep the runs when they still spell the text; else one run with the first run's look."""
    runs = rich.get('runs') or []
    if ''.join(run['t'] for run in runs) == text:
        return {'ppr': rich.get('ppr'), 'runs': [dict(run) for run in runs]}
    first = runs[0]['rpr'] if runs else None
    return {'ppr': rich.get('ppr'), 'runs': [{'t': text, 'rpr': first}] if text else []}


def _apply_cell_edits(result, edited):
    """A reviewer who edits the plain `columns`/`rows` of a rich table changes those cells' text."""
    texts = [edited.get('columns') or []] + list(edited.get('rows') or [])
    for row, values in zip(result['rich']['rows'], texts):
        if not isinstance(values, list):
            continue
        for cell, value in zip(row['cells'], values):
            if isinstance(value, str) and value != cell_text(cell):
                paragraphs = [b for b in cell['blocks'] if b['type'] in ('paragraph', 'upload')]
                look = paragraphs[0]['rich'] if paragraphs else {'ppr': None, 'runs': []}
                lines = value.split('\n') or ['']
                cell['blocks'] = [{'type': 'paragraph', 'text': line,
                                   'rich': _sync_runs({'ppr': look.get('ppr'), 'runs': look.get('runs') or []}, line)}
                                  for line in lines]


def is_rich(blocks):
    return bool(blocks) and all(isinstance(b, dict) and isinstance(b.get('rich'), dict) for b in blocks)


# --- writing Word XML -----------------------------------------------------------------------

def _props_element(xml, key):
    element = _parse_props(xml, key)
    return copy.deepcopy(element) if element is not None else None


def _append_text(run, text):
    buffer = []

    def flush():
        if buffer:
            node = etree.SubElement(run, w('t'))
            node.text = ''.join(buffer)
            node.set(f'{{{XML_NS}}}space', 'preserve')
            buffer.clear()

    for char in text:
        if char == '\t':
            flush()
            etree.SubElement(run, w('tab'))
        elif char == '\n':
            flush()
            etree.SubElement(run, w('br'))
        elif char == '\f':
            flush()
            etree.SubElement(run, w('br')).set(w('type'), 'page')
        else:
            buffer.append(char)
    flush()


def paragraph_element(rich, text_override=None, picture_writer=None):
    """A Word paragraph. A run marked {'picture': field} (set at render time by `fill_blocks`,
    never stored) holds the picture `picture_writer(field)` returns in place of its text."""
    paragraph = etree.Element(w('p'), nsmap={'w': W_NS})
    ppr = _props_element(rich.get('ppr'), 'ppr')
    if ppr is not None:
        paragraph.append(ppr)
    runs = rich.get('runs') or []
    if text_override is not None:
        runs = [{'t': text_override, 'rpr': runs[0]['rpr'] if runs else None}]
    for item in runs:
        run = etree.SubElement(paragraph, w('r'))
        rpr = _props_element(item.get('rpr'), 'rpr')
        if rpr is not None:
            run.append(rpr)
        drawing = picture_writer(item['picture']) if item.get('picture') and picture_writer else None
        if drawing is not None:
            run.append(drawing)
        else:
            _append_text(run, item.get('t') or '')
    return paragraph


def fill_blocks(blocks, texts=None, pictures=()):
    """Copies of `blocks` with field texts replaced at render time: `texts` maps a field to its
    value; a field in `pictures` becomes a picture run (signature, stamp). The stored blocks keep
    their fields, so a later build fills them again from the then current setting."""
    texts, pictures = texts or {}, tuple(pictures)
    keys = list(texts) + list(pictures)
    if not keys:
        return blocks
    split = re.compile('(' + '|'.join(re.escape(p) for p in pictures) + ')') if pictures else None
    out = []
    for block in blocks:
        if block['type'] == 'table':
            rich = block['rich']
            rows = [{**row, 'cells': [{**cell, 'blocks': fill_blocks(cell['blocks'], texts, pictures)}
                                      for cell in row['cells']]} for row in rich['rows']]
            out.append({**block, 'rich': {**rich, 'rows': rows}})
            continue
        if not any(key in (block.get('text') or '') for key in keys):
            out.append(block)
            continue
        runs = []
        for run in block['rich'].get('runs') or []:
            text = run['t']
            for key, value in texts.items():
                text = text.replace(key, value)
            for piece in (split.split(text) if split else [text]):
                if piece in pictures:
                    runs.append({'t': '', 'rpr': run.get('rpr'), 'picture': piece})
                elif piece:
                    runs.append({'t': piece, 'rpr': run.get('rpr')})
        out.append({**block, 'text': ''.join(r['t'] for r in runs), 'rich': {**block['rich'], 'runs': runs}})
    return out


def table_element(rich, write_cell_blocks):
    table = etree.Element(w('tbl'), nsmap={'w': W_NS})
    tblpr = _props_element(rich.get('tblpr'), 'tblpr')
    table.append(tblpr if tblpr is not None else etree.Element(w('tblPr')))
    grid = etree.SubElement(table, w('tblGrid'))
    for width in rich['grid']:
        etree.SubElement(grid, w('gridCol')).set(w('w'), str(width))
    for row in rich['rows']:
        tr = etree.SubElement(table, w('tr'))
        trpr = _props_element(row.get('trpr'), 'trpr')
        if trpr is not None:
            tr.append(trpr)
        for cell in row['cells']:
            tc = etree.SubElement(tr, w('tc'))
            tcpr = _props_element(cell.get('tcpr'), 'tcpr')
            if tcpr is not None:
                tc.append(tcpr)
            for element in write_cell_blocks(cell['blocks']):
                tc.append(element)
            if tc.find(w('p')) is None or _local(tc[-1]) != 'p':
                etree.SubElement(tc, w('p'))   # Word requires a cell to end with a paragraph
    return table


def block_elements(blocks, upload_writer=None, picture_writer=None, wide=None):
    """Rich blocks → Word elements. `upload_writer(block)` may return the elements of an uploaded
    document for an upload block; otherwise its "Upload the …" line is printed. The tables that need a
    landscape page are added to `wide`."""
    out = []
    for block in blocks:
        kind = block['type']
        if kind == 'table':
            out.append(table_element(block['rich'],
                                     lambda inner: block_elements(inner, upload_writer, picture_writer)))
            if wide is not None and block.get(WIDE):
                wide.append(out[-1])
        elif kind == 'upload':
            replaced = upload_writer(block) if upload_writer else None
            out.extend(replaced if replaced else [paragraph_element(block['rich'], picture_writer=picture_writer)])
        else:
            out.append(paragraph_element(block['rich'], picture_writer=picture_writer))
    return out


# Rejlers layout guide (RADAI_LAYOUT_GUIDE.md), from the 57 pt page margin, in twips: body text justified
# with one clear 12 pt gap between paragraphs and list items (about 25 pt from one bullet to the next); a
# bullet at 25 pt with its text at 43 pt (82 / 100 pt on the page), wrapped lines under the text. Word adds
# a paragraph's space after to the next one's space before, LibreOffice (the PDF) keeps the larger: 12 pt
# after and none before gives the same gap in both; text after a heading or a table keeps 6 pt before.
SPLIT_SOURCES = ('generated', 'ai', 'client_form')   # written text: its line breaks are paragraph ends
FIGURE = '__figure__'
LANDSCAPE_WIDTH = 14570   # the template's page turned, with its own side margins
BODY_BEFORE, BODY_AFTER = 120, 240
BULLET_IND = (862, 360)
TABLE_GAP = 240   # a heading right under a table keeps this space from it (body text: BODY_BEFORE)
WIDE = 'landscape'   # block key: the table needs a landscape page (submission_document places it)


def _row_props(repeat=False, whole=True):
    inner = ('<w:cantSplit/>' if whole else '') + ('<w:tblHeader/>' if repeat else '')
    return f'<w:trPr xmlns:w="{W_NS}">{inner}</w:trPr>' if inner else None


def text_runs(text, runs):
    """[[(piece, bold)…] per printed line] of a cell; stored runs count only while they spell the text."""
    if runs and ''.join(str(run.get('text') or '') for run in runs) != text:
        runs = [{'text': text, 'bold': True}] if all(run.get('bold') for run in runs) else None
    lines = [[]]
    for run in runs or [{'text': text}]:
        for index, piece in enumerate(str(run.get('text') or '').split('\n')):
            if index:
                lines.append([])
            if piece:
                lines[-1].append((piece, bool(run.get('bold'))))
    return lines


CELL_BULLET = re.compile(r'^([•–\-])\s+(?=\S)')


def _cell_paragraphs(text, runs, *, bold=False, align='', color='', keep_next=False):
    """The paragraphs of a client form's cell: one per printed line, its bullets on a hanging indent."""
    out = []
    for pieces in text_runs(text, runs):
        line = ''.join(piece for piece, _ in pieces)
        mark = CELL_BULLET.match(line)
        inner = '<w:keepNext/>' if keep_next else ''
        inner += '<w:spacing w:before="0" w:after="0"/>'
        if mark:
            line = f'{mark[1]}\t{line[mark.end():]}'
            pieces = [(line, all(strong for _, strong in pieces))]
            inner = inner.replace('<w:spacing', '<w:tabs><w:tab w:val="left" w:pos="380"/></w:tabs><w:spacing')
            inner += '<w:ind w:left="380" w:hanging="220"/>'
        if align in ('center', 'right'):
            inner += f'<w:jc w:val="{align}"/>'
        rich_runs = []
        for piece, strong in pieces:
            props = ('<w:b/>' if strong or bold else '') + (f'<w:color w:val="{color}"/>' if color else '')
            rich_runs.append({'t': piece, 'rpr': f'<w:rPr xmlns:w="{W_NS}">{props}</w:rPr>' if props else None})
        out.append({'type': 'paragraph', 'text': line, 'rich': {
            'ppr': f'<w:pPr xmlns:w="{W_NS}">{inner}</w:pPr>', 'runs': rich_runs}})
    return out


def _title_row(row, cells, count):
    """A row that only names the rows under it ("8 | Role based Access Control"): one text over the
    answer columns, nothing to fill in."""
    shown = [c for c, cell in enumerate(cells) if cell is not None and str(row[c]).strip()]
    return (0 < len(shown) <= 2 and not any(cell and cell.get('open') for cell in cells)
            and (cells[shown[-1]].get('span') or 1) > count / 2 and len(str(row[shown[-1]])) < 120
            and '☐' not in str(row[shown[-1]]))


def merged_table(block, width):
    """A table with the client's own merged cells, shading and proportions (`cell_layout`)."""
    rows, layout = [[str(v) for v in row] for row in block['rows']], block['cell_layout']
    count = len(layout[0])
    shares = block.get('column_shares') or []
    if len(shares) != count or not all(isinstance(v, (int, float)) and v > 0 for v in shares):
        shares = [1] * count
    grid = share_widths(shares, rows, width, layout)
    runs, repeat = block.get('cell_runs') or {}, block.get('repeat_rows') or 0
    signing = bool(block.get('signing'))
    rich_rows, tall = [], set()
    titled = [_title_row(row, cells, count) for row, cells in zip(rows, layout)]   # stays with the row it names
    for index, cells in enumerate(printed_cells(layout)):
        heights = []
        for column, cell, state in cells:
            wide = sum(grid[column:column + (cell.get('span') or 1)])
            if state != 'continue' and not cell.get('vertical') and (cell.get('down') or 1) == 1:
                heights.append(row_height([rows[index][column]], [wide]))
        if max(heights, default=0) > SHORT_ROW:
            tall.add(index)
    for index, cells in enumerate(printed_cells(layout)):
        out = []
        for column, cell, state in cells:
            span = cell.get('span') or 1
            wide = sum(grid[column:column + span])
            inner = f'<w:tcW w:w="{wide}" w:type="dxa"/>' + (f'<w:gridSpan w:val="{span}"/>' if span > 1 else '')
            if state:
                inner += '<w:vMerge w:val="restart"/>' if state == 'restart' else '<w:vMerge/>'
            if cell.get('fill'):
                inner += f'<w:shd w:val="clear" w:color="auto" w:fill="{cell["fill"]}"/>'
            if wide < minimum_width([rows[index][column]]):   # room for the word
                inner += (f'<w:tcMar><w:left w:w="{NARROW_MARGINS // 3}" w:type="dxa"/>'
                          f'<w:right w:w="{NARROW_MARGINS // 3}" w:type="dxa"/></w:tcMar>')
            if cell.get('vertical'):
                inner += '<w:textDirection w:val="btLr"/><w:vAlign w:val="center"/>'
            text = rows[index][column] if state != 'continue' else ''
            keep = index < len(rows) - 1 and (signing or index < repeat or titled[index])
            out.append({'tcpr': f'<w:tcPr xmlns:w="{W_NS}">{inner}</w:tcPr>', 'blocks': _cell_paragraphs(
                text, runs.get(f'{index}:{column}') if state != 'continue' else None, bold=index < repeat,
                align=cell.get('align') or '', color=cell.get('color') or '', keep_next=keep)})
        props = _row_props(repeat=index < repeat, whole=index not in tall)
        upright = max((len(rows[index][c]) for c, cell, state in cells if cell.get('vertical') and state != 'continue'), default=0)
        if upright:   # upright text needs the row as tall as it is long
            props = (props or f'<w:trPr xmlns:w="{W_NS}"></w:trPr>').replace(
                '</w:trPr>', f'<w:trHeight w:val="{min(2400, upright * 115 + 200)}" w:hRule="atLeast"/></w:trPr>')
        rich_rows.append({'trpr': props, 'cells': out})
    tblpr = (f'<w:tblPr xmlns:w="{W_NS}"><w:tblStyle w:val="TableGrid"/><w:tblW w:w="{width}" w:type="dxa"/>'
             f'<w:tblLayout w:type="fixed"/></w:tblPr>')
    # `rows` stay the plain grid of the stored block: the printed cells do not line up with it.
    return {'type': 'table', 'columns': [], 'rows': rows, 'rich': {'tblpr': tblpr, 'grid': grid, 'rows': rich_rows}}


def _space_before(block, twips):
    """The printed block with at least `twips` before it (a heading or text right under a table)."""
    ppr = block['rich'].get('ppr')
    if ppr and '<w:spacing' in ppr:
        if match := re.search(r'w:before="(\d+)"', ppr):
            ppr = ppr if int(match[1]) >= twips else ppr.replace(match[0], f'w:before="{twips}"', 1)
        else:
            ppr = ppr.replace('<w:spacing', f'<w:spacing w:before="{twips}"', 1)
    else:
        spacing = f'<w:spacing w:before="{twips}"/>'
        if not ppr:
            ppr = f'<w:pPr xmlns:w="{W_NS}">{spacing}</w:pPr>'
        else:   # schema order: pStyle, keepNext, keepLines, pageBreakBefore … spacing, ind, jc
            head = re.match(r'(<w:pPr[^>]*>)((?:<w:(?:pStyle|keepNext|keepLines|pageBreakBefore)\b[^>]*/>)*)', ppr)
            ppr = ppr[:head.end()] + spacing + ppr[head.end():]
    return {**block, 'rich': {**block['rich'], 'ppr': ppr}}


def gap_after_tables(blocks):
    """Printed blocks where nothing sits against the table above it; two tables get a small line between."""
    out = []
    for block in blocks:
        if out and out[-1]['type'] == 'table':
            if block['type'] == 'table':
                out.append({'type': 'paragraph', 'text': '', 'rich': {'ppr': (
                    f'<w:pPr xmlns:w="{W_NS}"><w:spacing w:before="0" w:after="0" w:line="120" w:lineRule="exact"/></w:pPr>'),
                    'runs': []}})
            elif block['type'] == 'paragraph' and str(block.get('text') or '').strip() and block['text'] != '\f':
                heading = re.search(r'w:val="(?:Heading|center)', block['rich'].get('ppr') or '')
                block = _space_before(block, TABLE_GAP if heading else BODY_BEFORE)
        out.append(block)
    return out


def plain_to_rich(blocks, width=9638):
    """Ordinary drafted blocks (heading, paragraph, bullets, table) in the same rich form, so a
    section without approved text still prints in the layout's own styles."""
    out, flowing = [], set()   # flowing: ids of the body paragraphs printed so far

    def para(text, style=None, bold=False, keep_case=False, keep_next=False, center=False, underline=False,
             body=False, indent=None):
        # keep_next (tailored client forms): a signing block stays on one page with what follows.
        # body (RADAI_LAYOUT_GUIDE.md): justified, the guide's gap between all paragraphs and list items;
        # `indent` (twips: left, hanging) puts a list or clause on its hanging indent.
        inner = (f'<w:pStyle w:val="{style}"/>' if style else '') + ('<w:keepNext/>' if keep_next else '')
        if body:
            before = 0 if out and id(out[-1]) in flowing else BODY_BEFORE
            inner += f'<w:spacing w:before="{before}" w:after="{BODY_AFTER}"/>'
        if indent:
            inner += f'<w:ind w:left="{indent[0]}" w:hanging="{indent[1]}"/>'
        if body and style:
            inner += '<w:contextualSpacing w:val="0"/>'   # the list style's own spacing is replaced
        inner += '<w:jc w:val="center"/>' if center else '<w:jc w:val="both"/>' if body else ''
        ppr = f'<w:pPr xmlns:w="{W_NS}">{inner}</w:pPr>' if inner else None
        # keep_case: the heading prints as written, not in the style's capitals (tailored builds).
        props = (('<w:b/>' if bold else '') + ('<w:caps w:val="0"/>' if keep_case else '')
                 + ('<w:u w:val="single"/>' if underline else ''))
        rpr = f'<w:rPr xmlns:w="{W_NS}">{props}</w:rPr>' if props else None
        made = {'type': 'paragraph', 'text': text, 'rich': {'ppr': ppr, 'runs': [{'t': text, 'rpr': rpr}] if text else []}}
        if body:
            flowing.add(id(made))
        return made

    for block in blocks or []:
        kind = block.get('type')
        if kind == 'heading' and block.get('align') == 'center':
            # A client form's own title, centred (and underlined) as the client prints it.
            out.append(para(block.get('text') or '', bold=True, keep_case=True, keep_next=True, center=True,
                            underline=bool(block.get('underline'))))
        elif kind in ('part', 'heading'):
            out.append(para(block.get('text') or '', f"Heading{min(int(block.get('level') or 1), 3)}",
                            keep_case=bool(block.get('keep_case'))))
        elif kind == 'paragraph':
            text = block.get('text') or ''
            if text == '\f' or not text.strip():
                out.append(para(text, keep_next=bool(block.get('keep_next'))))
                continue
            # Generated text and client forms: each printed line is a paragraph of its own (a line break
            # inside a justified paragraph stretches the line, and its lines lose their spacing).
            margin = block.get('indent') or {}
            indent = ((round(float(margin.get('left') or 0) * 20), round(-float(margin.get('first') or 0) * 20))
                      if margin else None)
            lines = ([line for line in text.split('\n') if line.strip()]
                     if block.get('source') in SPLIT_SOURCES else [text])   # a reviewer's "\n" stays
            for line in lines:   # one at a time: each paragraph's space before depends on the one above
                match = UPLOAD.fullmatch(line.strip()) if block.get('source') == 'generated' else None
                if match:
                    line = f'Upload Document: {match[1].strip()}'
                paragraph = para(line, keep_next=bool(block.get('keep_next')), body=True, indent=indent)
                if match:
                    paragraph.update(type='upload', title=match[1].strip())
                out.append(paragraph)
        elif kind == 'bullets':
            if block.get('text'):
                out.append(para(block['text'], body=True))
            for item in block.get('items') or []:
                out.append(para(item, 'ListBullet', body=True, indent=BULLET_IND))
        elif kind == 'figure' and block.get('figure_id'):
            # A client's own form page (or a tender figure): its stored picture, placed at render time.
            out.append({'type': 'upload', 'title': f"{FIGURE}{block['figure_id']}", 'text': '',
                        'new_page': bool(out) and str(out[-1].get('title') or '').startswith(FIGURE),
                        'rich': {'ppr': None, 'runs': []}})
        elif kind == 'table':
            columns, rows = block.get('columns') or [], block.get('rows') or []
            if valid_layout(block.get('cell_layout'), rows):
                wide = width == 9638 and too_wide([], rows, width, block['cell_layout'])
                table = merged_table(block, LANDSCAPE_WIDTH if wide else width)
                out.append({**table, WIDE: True} if wide else table)
                continue
            if block.get('header') is False and not any(str(c).strip() for c in columns):
                # A label/value table (the letter's From/To lines): no empty header row; labels in bold.
                count = max(len(r) for r in rows) if rows else 1
                runs = block.get('cell_runs') or {}
                tblpr = (f'<w:tblPr xmlns:w="{W_NS}"><w:tblStyle w:val="TableGrid"/><w:tblW w:w="9638" w:type="dxa"/>'
                         f'<w:tblLayout w:type="fixed"/></w:tblPr>')
                # keep_rows (client forms): rows never split and the table stays on one page.
                keep = bool(block.get('keep_rows'))
                row_pr = f'<w:trPr xmlns:w="{W_NS}"><w:cantSplit/></w:trPr>' if keep else None
                rich_rows = [{'trpr': row_pr, 'cells': [
                    {'tcpr': None, 'blocks': [para(str(v), bold=any(r.get('bold') for r in runs.get(f'{i}:{j}') or []),
                                                   keep_next=keep and i < len(rows) - 1)]}
                    for j, v in enumerate((row + [''] * count)[:count])]} for i, row in enumerate(rows)]
                widths = [2400, 9638 - 2400] if count == 2 else content_widths([], [[str(v) for v in row] for row in rows])
                out.append(_project_table({'type': 'table', 'rich': {'tblpr': tblpr, 'grid': widths, 'rows': rich_rows}}))
                continue
            count = max([len(columns)] + [len(r) for r in rows]) or 1
            # column_shares (percent): fixed widths, as authored.py prints them (a client form's own columns)
            shares = block.get('column_shares') or []
            texts = [[str(v) for v in row] for row in rows]
            wide = width == 9638 and too_wide(columns, texts, width)
            table_width = LANDSCAPE_WIDTH if wide else width
            if len(shares) == count and all(isinstance(v, (int, float)) and v > 0 for v in shares):
                grid = share_widths(shares, ([[str(v) for v in columns]] if columns else []) + texts, table_width)
            else:
                grid = content_widths(columns, texts, table_width)
            tblpr = (f'<w:tblPr xmlns:w="{W_NS}"><w:tblStyle w:val="TableGrid"/><w:tblW w:w="{table_width}" w:type="dxa"/>'
                     f'<w:tblLayout w:type="fixed"/></w:tblPr>')
            # The header row repeats on every page and a row is kept whole, unless it is so tall that
            # keeping it whole would leave a large blank space.
            header_pr = _row_props(repeat=True)
            whole = [row_height(row, grid) <= SHORT_ROW for row in ([columns] if columns else []) + texts]
            runs = block.get('cell_runs') or {}
            first = 1 if columns else 0

            def bold_cell(index, column):
                # the header row is bold; a data cell is bold when all its stored formatting is bold
                if index < first:
                    return True
                cell = runs.get(f'{index - first}:{column}') or []
                return bool(cell) and all(isinstance(r, dict) and r.get('bold') for r in cell)

            # Narrow client response columns need their full width for short labels and row numbers.
            compact = (f'<w:tcPr xmlns:w="{W_NS}"><w:tcMar><w:left w:w="20" w:type="dxa"/>'
                       '<w:right w:w="20" w:type="dxa"/></w:tcMar></w:tcPr>')
            narrow = [grid[c] < minimum_width([row[c] if c < len(row) else '' for row in ([columns] if columns else []) + texts])
                      or block.get('source') == 'client_form' and grid[c] < 900 for c in range(count)]
            rich_rows = [{'trpr': header_pr if index == 0 and columns else _row_props(whole=whole[index]),
                          'cells': [{'tcpr': compact if narrow[column] else None,
                                     'blocks': [para(str(v), bold=bold_cell(index, column),
                                                     keep_next=bool(columns) and index == 0 and len(rows) > 0)]}
                                    for column, v in enumerate((row + [''] * count)[:count])]}
                         for index, row in enumerate(([columns] if columns else []) + rows)]
            table = _project_table({'type': 'table', 'rich': {'tblpr': tblpr, 'grid': grid, 'rows': rich_rows}})
            out.append({**table, WIDE: True} if wide else table)
    return gap_after_tables(out)
