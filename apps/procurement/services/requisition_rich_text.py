"""Purchase description and recommendation: plain text, or the PR editor's HTML.

Unformatted text is stored exactly as typed. frontend requisitionPlainText.js
applies the same test, so keep the two tag lists identical.
"""
import re

from apps.notifications.teams_formatting import teams_plain_text

from .po_rich_content import append_docx_rich_content, parse_meaningful_rich_content

_RICH_TAG = re.compile(
    r'</?(?:p|div|br|span|b|strong|i|em|u|s|strike|font|a|ul|ol|li|table|thead|tbody|tfoot|tr|td|th'
    r'|colgroup|col|caption|h[1-6]|blockquote|pre|code|sub|sup|hr)(?:\s+[\w:-]+\s*=[^<>]*|\s*/?)>', re.I)
_HEADING_SIZES = {1: 12.5, 2: 11}


def is_rich_text(value):
    return isinstance(value, str) and bool(_RICH_TAG.search(value))


def plain_text(value):
    """Readable text for spreadsheets, lists and single-purpose PO fields."""
    if not is_rich_text(value):
        return value or ''
    return teams_plain_text(value, default='', max_length=None)


def _use_form_typography(blocks, size):
    """The company form sets its own type size; headings stay proportionate."""
    for block in blocks:
        heading = block.style.pop('heading', None)
        for run in block.runs:
            run.style['font_size'] = _HEADING_SIZES.get(heading, size + .5 if heading else size)
            run.style['font_family'] = 'Arial'
        for row in block.rows:
            for cell in row:
                _use_form_typography(cell.blocks, size)


def append_rich_text(cell, value, *, document, width, size=9):
    """Add editable paragraphs, lists and tables to a Word cell."""
    # Word cannot store control characters.
    value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]', '', value)
    blocks = parse_meaningful_rich_content(value, default_font_size=size)
    _use_form_typography(blocks, size)
    append_docx_rich_content(cell, blocks, width, document=document)
    return bool(blocks)
