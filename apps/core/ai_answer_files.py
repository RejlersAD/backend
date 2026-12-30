"""Excel, Word, PDF and CSV downloads of RADAI Intelligence answers.

Any saved answer can be downloaded. When the user asks for a file, the assistant also adds a small ```radai_file
block that names it, so the page shows the finished file under the answer. The file is built from the answer the
user is reading (or from the one before it), never from hidden content.
"""
import csv
import io
import json
import re
from pathlib import Path

FILE_TYPES = {
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'pdf': 'application/pdf',
    'csv': 'text/csv; charset=utf-8',
}
CUT_OFF_WARNING = 'The answer reached its length limit, so this file may be incomplete.'
_BLOCK = re.compile(r'```(radai_file|radai_action)\b\s*(.*?)(?:```|\Z)', re.S)

FILE_PROMPT = (
    '\n\nFILES: RADAI turns your answer into a real Excel, Word, PDF or CSV file that the user downloads with one click. '
    'When the user asks to create, save, export or download a file (Excel, Word, PDF, CSV), do it this way:\n'
    '1. Write the complete content of the file as your normal answer: headings, and Markdown pipe tables for tabular data. '
    'In Excel every table becomes its own sheet, named after the heading above it, and the other text goes to a Notes sheet. '
    'Give every row in full; never shorten with "..." or "same as above".\n'
    '2. Put plain numbers in number cells, with the unit in the column heading, and label total rows "Total" or "Subtotal".\n'
    '3. End with exactly one block:\n'
    '```radai_file\n{"format": "xlsx", "name": "Man-hour estimate - Rev A", "formulas": {"Total hours": "[Quantity]*[Hours each]"}}\n```\n'
    '"format" is xlsx, docx, pdf or csv. "formulas" is optional and only for Excel: column heading to calculate, then + - * / on '
    'other column headings of the same table in square brackets. Still write the calculated numbers in the table; total rows '
    'become sums by themselves. Never write "=" formulas or cell references yourself.\n'
    'If the answer just before this one already holds the complete content and nothing changes, do not repeat it: reply with '
    'one sentence and add "content": "previous" to the block.\n'
    'Never say that you cannot create or save a file, and never give CSV text, copy-and-paste or Notepad steps. The file is '
    'a download: do not claim it was saved in a project folder; the user can upload it there. This is separate from any '
    'project actions, which draft the listed deliverables from drawings. Use the block only when a file is asked for.'
)


def split_answer(content):
    """(readable text, file block or None) of a saved answer."""
    spec = None
    for kind, body in _BLOCK.findall(content or ''):
        if kind == 'radai_file' and spec is None:
            try:
                value = json.loads(body.strip())
            except ValueError:
                continue
            if isinstance(value, dict) and value.get('format') in FILE_TYPES:
                spec = value
    return _BLOCK.sub('', content or '').strip(), spec


def _resolve(message):
    """(text, file block, answer the text comes from), following "content": "previous" to the answer before it."""
    text, spec = split_answer(message.content)
    source = message
    if spec and spec.get('content') == 'previous':
        earlier = message.conversation.messages.filter(role='assistant', pk__lt=message.pk).order_by('-pk')[:20]
        for row in earlier:
            earlier_text, earlier_spec = split_answer(row.content)
            if earlier_text and not (earlier_spec and earlier_spec.get('content') == 'previous'):
                text, source = earlier_text, row
                spec = {**(earlier_spec or {}), **spec}
                break
    return text, spec or {}, source


def answer_facts(message):
    """Lines for the file that say which model wrote the content and how much of the source files it was given."""
    source = _resolve(message)[2]
    usage = source.token_usage or {}
    model = usage.get('provider_model') or source.model
    facts = [f'Written by AI model: {model}'] if model else []
    skipped = usage.get('fallback_from') or []
    if skipped:
        facts.append(f"RADAI changed model: {skipped[0].get('model') or skipped[0].get('provider')} could not answer.")
    coverage = next((row['coverage'] for row in source.sources or [] if isinstance(row, dict) and row.get('coverage')), None)
    if coverage:
        read, total = coverage.get('selected_pages'), coverage.get('total_pages')
        facts.append(f'Source files: read in part only ({read} of {total} pages or parts). Check the scope that was not read.'
                     if coverage.get('partial') else f'Source files listed with the answer: all extracted text was read ({total} pages or parts).')
    return facts


def answer_content(message):
    """(text, formulas, warnings, name) for an assistant message."""
    text, spec, source = _resolve(message)
    cut_off = (source.token_usage or {}).get('stopped') == 'answer_limit'
    return text, spec.get('formulas'), [CUT_OFF_WARNING] if cut_off else [], str(spec.get('name') or '')


def file_name(name, fallback, fmt):
    """A safe file name with the right extension."""
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', ' ', name or fallback or '')
    name = re.sub(r'\s+', ' ', name).strip(' .')
    if Path(name).suffix.lower().lstrip('.') in FILE_TYPES:
        name = name.rsplit('.', 1)[0].rstrip(' .')
    return f'{name[:120].rstrip(" .") or "RADAI answer"}.{fmt}'


def _csv_cell(text):
    from .ai_workbook import number, plain
    text = plain(text)
    # A spreadsheet would run a cell that begins like a formula; a leading apostrophe keeps it text.
    return "'" + text if text[:1] in '=+-@\t' and text and not number(text) else text


def build_file(fmt, name, text, *, author='', design='rejlers', formulas=None, warnings=(), facts=()):
    """Bytes of the file. `facts` (how the answer was made) go on the Notes sheet in Excel."""
    from . import ai_design
    branded = design != 'plain'
    if fmt == 'xlsx':
        return ai_design.build_xlsx(name, text, author, branded, formulas=formulas, warnings=warnings, facts=facts)
    if fmt == 'csv':
        blocks = ai_design.parse_blocks(text)
        tables = [value for kind, value in blocks if kind in ('table', 'grid')]
        out = io.StringIO()
        writer = csv.writer(out, lineterminator='\r\n')
        for index, table in enumerate(tables):
            if index:
                writer.writerow([])
            writer.writerows([[_csv_cell(cell) for cell in row] for row in table])
        if not tables:
            writer.writerows([[_csv_cell(line)] for line in text.splitlines() if line.strip()])
        return out.getvalue().encode('utf-8-sig')  # the marker lets Excel read accents and symbols correctly
    if warnings:
        text = '\n\n'.join([*(f'**{warning}**' for warning in warnings), text])
    build = {'docx': ai_design.build_docx, 'pdf': ai_design.build_pdf}[fmt]
    return build(name, text, author, branded)
