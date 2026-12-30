"""Excel workbooks from a chat answer: one sheet per table, real numbers, and formulas that are checked before use.

The model never writes an Excel formula. It names a calculation by column heading ("[Qty]*[Hours each]"); the
formula is written only where it gives the number shown in the answer. Where it does not, the shown number stays,
the cell is highlighted and a comment gives the calculated value, so arithmetic slips are visible to the engineer.
Total rows are matched to the sum of the rows above in the same way. Other text beginning with "=" stays text.
"""
import ast
import io
import operator
import re
from datetime import date

MAX_COLUMN_WIDTH = 60
_NUMBER = re.compile(r'^[-+−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s?%?$')
_TOTAL = re.compile(r'^(?:grand\s+|sub[\s-]*|overall\s+)?total\b', re.I)
_NOT_ADDITIVE = re.compile(r'rate|unit|each|per\b|average|avg|%|percent|factor|ratio|^(?:no\.?|item|#)$', re.I)
_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
# Functions allowed in a CSV sheet the assistant wrote with its own cell references (older answers). Anything else,
# and any link to another file or address, stays text.
_SAFE_FUNCTIONS = {'SUM', 'ROUND', 'ROUNDUP', 'ROUNDDOWN', 'MIN', 'MAX', 'AVERAGE', 'COUNT', 'COUNTA', 'COUNTIF', 'SUMIF',
                   'SUMPRODUCT', 'IF', 'IFERROR', 'AND', 'OR', 'NOT', 'ABS', 'INT', 'CEILING', 'FLOOR', 'MOD'}


def plain(text):
    """Cell text without light Markdown."""
    text = re.sub(r'<br\s*/?>', '\n', str(text), flags=re.I)
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = re.sub(r'`([^`]+)`', r'\1', text)
    return text.replace('\\|', '|').strip()


def number(text):
    """(value, decimals, is_percent) of a number as shown, or None. "007" and long codes are identifiers, not numbers."""
    text = plain(text)
    if not _NUMBER.match(text):
        return None
    percent = text.endswith('%')
    digits = text.rstrip('% ').replace(',', '').replace('−', '-').lstrip('+')
    whole = digits.lstrip('-').split('.')[0]
    if (len(whole) > 1 and whole.startswith('0')) or len(whole) > 12:
        return None
    decimals = len(digits.split('.')[1]) if '.' in digits else 0
    return float(digits) / (100 if percent else 1), decimals, percent


def safe_grid_formula(text):
    if not text.startswith('=') or len(text) > 500 or re.search(r'[\[\]|\\]|://|#', text):
        return False
    outside_quotes = re.sub(r'"[^"]*"', '""', text)
    return all(name.upper() in _SAFE_FUNCTIONS for name in re.findall(r'([A-Za-z_][\w.]*)\s*\(', outside_quotes))


def _compile(expression, columns):
    """(ast body, [column index]) of "[Qty]*[Hours each]", or None when it is not plain arithmetic on known columns."""
    used = []

    def name(match):
        index = columns.get(' '.join(match.group(1).casefold().split()))
        if index is None:
            raise KeyError(match.group(1))
        used.append(index)
        return f' c{index} '
    try:
        source = re.sub(r'\[([^\]]+)\]', name, str(expression).strip().lstrip('=')).strip()
        if not used or len(source) > 300:
            return None
        body = ast.parse(source, mode='eval').body
        for node in ast.walk(body):
            if not (isinstance(node, (ast.BinOp, ast.UnaryOp, ast.USub, ast.UAdd, ast.Load, *_OPERATORS))
                    or isinstance(node, ast.Constant) and type(node.value) in (int, float)
                    or isinstance(node, ast.Name) and re.fullmatch(r'c\d+', node.id)):
                return None
        return body, used
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None


def _evaluate(node, values):
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        return values[int(node.id[1:])]
    if isinstance(node, ast.UnaryOp):
        value = _evaluate(node.operand, values)
        return -value if isinstance(node.op, ast.USub) else value
    return _OPERATORS[type(node.op)](_evaluate(node.left, values), _evaluate(node.right, values))


def _agrees(shown, calculated):
    value, decimals, percent = shown
    return abs(value - calculated) <= 0.5 * 10 ** -(decimals + (2 if percent else 0)) + 1e-9


def _sheet_name(title, used):
    base = re.sub(r"[\[\]:*?/\\]", ' ', plain(title)).replace('\n', ' ').strip().strip("'")
    base = re.sub(r'^\d+[.)]\s+', '', re.sub(r'\s+', ' ', base))[:31].strip() or 'Table'
    name, n = base, 2
    while name.casefold() in used or name.casefold() == 'history':
        name = f'{base[:31 - len(str(n)) - 1].strip()} {n}'
        n += 1
    used.add(name.casefold())
    return name


def build_workbook(title, blocks, *, brand, disclaimer, formulas=None, branded=True, warnings=(), facts=()):
    """xlsx bytes from the blocks of ai_design.parse_blocks."""
    import xlsxwriter
    from xlsxwriter.utility import xl_col_to_name, xl_rowcol_to_cell

    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False,
                                        'strings_to_numbers': False, 'nan_inf_to_errors': True})
    formats = {}

    def style(**options):
        key = tuple(sorted(options.items()))
        if key not in formats:
            formats[key] = book.add_format({'font_name': brand['font'], 'font_size': 10, 'valign': 'top', **options})
        return formats[key]

    used, highlighted, sheets = set(), 0, 0

    def begin(name):
        sheet = book.add_worksheet(_sheet_name(name, used))
        sheet.set_landscape()
        sheet.set_paper(9)
        sheet.fit_to_pages(1, 0)
        sheet.set_footer(f'&L&8{disclaimer}&R&8Page &P of &N')
        heading = style(bold=True, font_size=13, font_color='#' + brand['navy']) if branded else style(bold=True, font_size=13)
        sheet.write_string(0, 0, f'{title} — RADAI Intelligence ({date.today():%d %b %Y})', heading)
        sheet.write_string(1, 0, disclaimer, style(italic=True, font_size=8, font_color='#' + brand['muted']))
        return sheet

    def widths(sheet, rows):
        for column in range(max((len(row) for row in rows), default=0)):
            longest = max((len(line) for row in rows if column < len(row) for line in (row[column].splitlines() or [''])), default=0)
            sheet.set_column(column, column, min(MAX_COLUMN_WIDTH, max(10, longest + 3)))

    head_style = (dict(bold=True, font_color='#FFFFFF', bg_color='#' + brand['navy'], border=1, border_color='#D5DCE6',
                       text_wrap=True) if branded else dict(bold=True, border=1, text_wrap=True))

    def write_table(name, rows):
        nonlocal highlighted
        sheet = begin(name)
        width = max(len(row) for row in rows)
        rows = [[plain(row[c]) if c < len(row) else '' for c in range(width)] for row in rows]
        header, data, top = rows[0], rows[1:], 3
        for c, text in enumerate(header):
            sheet.write_string(top, c, text, style(**head_style))
        columns = {' '.join(text.casefold().split()): c for c, text in enumerate(header) if text}
        rules = {}
        for target, expression in (formulas if isinstance(formulas, dict) else {}).items():
            index = columns.get(' '.join(str(target).casefold().split()))
            rule = _compile(expression, columns) if index is not None else None
            if rule and index not in rule[1]:
                rules[index] = rule
        # Columns that depend on other calculated columns come after them; values are what each cell will show.
        values = [[number(text) for text in row] for row in data]
        segments, start = [], 0  # runs of ordinary rows between total rows: [(first, last)]
        totals = []
        for r, row in enumerate(data):
            is_total = bool(_TOTAL.match(next((text for text in row if text), '')))
            if is_total and r > start:
                segments.append((start, r - 1))
            line = top + 1 + r
            shade = {'bg_color': '#' + brand['zebra']} if branded and r % 2 else {}
            for c, text in enumerate(row):
                base = dict(border=1, border_color='#D5DCE6', **shade, **({'bold': True} if is_total else {}))
                shown, formula, calculated = values[r][c], None, None
                if not is_total and c in rules and (shown or not text):
                    body, needs = rules[c]
                    if all(values[r][n] for n in needs):
                        try:
                            calculated = _evaluate(body, {n: values[r][n][0] for n in needs})
                            formula = '=' + ''.join(_excel(body, line, xl_rowcol_to_cell))
                        except (ZeroDivisionError, OverflowError):
                            formula = None
                elif is_total and shown and segments:
                    options = _total_options(c, values, segments, totals, top + 1, xl_col_to_name)
                    match = next((option for option in options if _agrees(shown, option[1])), None)
                    if match:
                        formula, calculated = match
                    elif options and not shown[2] and not _NOT_ADDITIVE.search(header[c]):
                        formula, calculated = options[0]
                if formula and shown and not _agrees(shown, calculated):
                    sheet.write_comment(line, c, f'Check this value. The answer shows {text}, but '
                                        f'{"the rows above add up to" if is_total else "the calculation gives"} {calculated:,.10g}.')
                    base['bg_color'] = '#FFE699'
                    highlighted += 1
                    formula = None
                if formula and not shown:  # blank in the answer: the calculation fills it in
                    shown = values[r][c] = (calculated, 0 if float(calculated).is_integer() else 2, False)
                if shown:
                    _, decimals, percent = shown
                    cell = style(align='right', num_format=('0' if percent else '#,##0' if abs(shown[0]) >= 1000 and ',' in text or not text
                                 else '0') + ('.' + '0' * decimals if decimals else '') + ('%' if percent else ''), **base)
                    if formula:
                        sheet.write_formula(line, c, formula, cell, calculated)
                    else:
                        sheet.write_number(line, c, shown[0], cell)
                else:
                    sheet.write_string(line, c, text, style(text_wrap=True, **base))
            if is_total:
                totals.append(r)
                start = r + 1
        widths(sheet, rows)
        if data:
            sheet.autofilter(top, 0, top + len(data), width - 1)
        sheet.freeze_panes(top + 1, 0)
        sheet.repeat_rows(top)

    def write_grid(name, rows):
        """A CSV the assistant wrote with its own cell references: kept at A1 so those references stay right."""
        sheet = book.add_worksheet(_sheet_name(name, used))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                text = text.strip()
                shown = number(text)
                if safe_grid_formula(text):
                    sheet.write_formula(r, c, text, style(), '')
                elif shown:
                    sheet.write_number(r, c, shown[0], style(num_format='0.00%' if shown[2] else 'General'))
                elif text:
                    sheet.write_string(r, c, text, style(bold=r == 0))
        widths(sheet, [[('' if text.startswith('=') else text) for text in row] for row in rows])

    heading, notes = '', []
    for kind, value in blocks:
        if kind in ('table', 'grid'):
            (write_table if kind == 'table' else write_grid)(heading or f'Table {sheets + 1}', value)
            sheets += 1
            notes.append(('muted', f'(table: see sheet {book.worksheets()[-1].get_name()})'))
        elif kind == 'heading':
            heading = value[1]
            notes.append(('heading', value[1]))
        else:
            notes.append((kind, value))
    text_only = [row for row in notes if row[0] not in ('muted', 'heading')]
    for warning in reversed(warnings):
        notes.insert(0, ('warning', warning))
    if highlighted:
        notes.insert(0, ('warning', f'{highlighted} highlighted value{"s do" if highlighted > 1 else " does"} not match the '
                                    'calculation. Open the comment on each yellow cell.'))
    if facts:
        notes += [('heading', 'How this file was made'), *(('bullet', fact) for fact in facts)]
    if not sheets or text_only or highlighted or warnings or facts:
        sheet = begin('Notes' if sheets else 'Content')
        sheet.set_column(0, 0, 110)
        looks = {'heading': dict(bold=True, font_size=11), 'muted': dict(italic=True, font_color='#' + brand['muted']),
                 'warning': dict(bold=True, bg_color='#FFE699')}
        for r, (kind, text) in enumerate(notes, start=3):
            sheet.write_string(r, 0, ('• ' if kind in ('bullet', 'number') else '') + plain(text)[:32000],
                               style(text_wrap=True, **looks.get(kind, {})))
    book.close()
    return buffer.getvalue()


def _excel(node, line, cell):
    """The checked arithmetic as an Excel formula for one row."""
    if isinstance(node, ast.Constant):
        yield f'{node.value:.15g}' if isinstance(node.value, float) else str(node.value)
    elif isinstance(node, ast.Name):
        yield cell(line, int(node.id[1:]))
    elif isinstance(node, ast.UnaryOp):
        yield '(-' if isinstance(node.op, ast.USub) else '('
        yield from _excel(node.operand, line, cell)
        yield ')'
    else:
        yield '('
        yield from _excel(node.left, line, cell)
        yield {ast.Add: '+', ast.Sub: '-', ast.Mult: '*', ast.Div: '/'}[type(node.op)]
        yield from _excel(node.right, line, cell)
        yield ')'


def _total_options(column, values, segments, totals, first_row, column_name):
    """Ways a total can be formed: the rows since the last total, or every ordinary row so far. [(formula, value)]"""
    letter = column_name(column)

    def added(parts):
        rows = [values[r][column] for a, b in parts for r in range(a, b + 1)]
        if not any(rows):
            return None
        ranges = ','.join(f'{letter}{first_row + a + 1}:{letter}{first_row + b + 1}' for a, b in parts)
        return f'=SUM({ranges})', sum(value[0] for value in rows if value)
    options = [added(segments[-1:]) if not totals or segments[-1][0] > totals[-1] else None, added(segments)]
    return [option for option in options if option]
