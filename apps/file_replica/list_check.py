"""Check an existing Excel list of a project (equipment list, instrument index, line list...) against its drawings.

The drawings are read exactly as for a draft (deliverables.read_rows or the line list reader, clouds included); this
module only compares the result with the list, without AI, and saves a report in the deliverable's "Check" folder.
The checked list itself is never changed.
"""
import io
import re

from django.utils import timezone

from . import clouds, managed
from .clouds import compact
from .models import ReplicaEntry

MARK = '_Drawing check'       # in every report name, so a report is never read as a source
CHECK_FOLDER = 'Check'
MAX_ROWS, MAX_COLS = 20000, 60


def target(scope, folder, against=None):
    """The list to check: the named file, else the newest workbook in the deliverable's own folder."""
    if against:
        from .deliverables import source_files
        found = [entry for entry in source_files(scope, '', [against])[0] if entry.name.lower().endswith(('.xlsx', '.xlsm'))]
        if not found:
            raise ValueError(f'"{against}" is not an Excel list in this project folder.')
        return found[0]
    rows = [entry for entry in ReplicaEntry.objects.filter(scope=scope, deleted_at=None, is_directory=False,
                                                           parent_path__iexact=f'{scope.relative_path}/{folder}')
            .select_related('current_version').order_by('-modified_at', '-relative_path')
            if entry.name.lower().endswith(('.xlsx', '.xlsm')) and MARK not in entry.name and 'summary' not in entry.name.lower()]
    if not rows:
        raise ValueError(f'There is no Excel list to check in {folder} yet. Upload it there or name the file.')
    return rows[0]


def read_list(data, key, tags):
    """({compact tag: {'tag', header: value}}, {compact header: header}) of the sheet and column holding these tags."""
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    best = (0, None, 0)
    for sheet in book.worksheets:
        grid = [['' if value is None else str(value).strip() for value in row]
                for row in sheet.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLS, values_only=True)]
        width = max(map(len, grid), default=0)
        for column in range(width):
            cells = [compact(row[column]) for row in grid if column < len(row)]
            hits = len(set(cells) & tags) * 10 + (compact(key) in cells) * 5
            if hits > best[0]:
                best = (hits, grid, column)
    score, grid, column = best
    if not score:
        raise ValueError(f'No column with the {key} of the drawings was found in the list, so it could not be checked.')
    first = next((i for i, row in enumerate(grid) if column < len(row) and compact(row[column]) in tags), len(grid))
    head = next((i for i, row in enumerate(grid[:first]) if sum(map(bool, row)) >= 2 and column < len(row) and row[column]
                 and (compact(row[column]) == compact(key) or not re.search(r'\d', row[column]))), -1)
    headers = grid[head] if head >= 0 else []
    listed = {}
    for row in grid[head + 1:]:
        tag = row[column] if column < len(row) else ''
        if re.search(r'\d', tag) and compact(tag) not in listed:
            listed[compact(tag)] = {'tag': tag, **{compact(h): v for h, v in zip(headers, row) if h and v}}
    return listed, {compact(h): h for h in headers if h}


def compare(listed, headers, key, columns, inside, outside, choice):
    """[[tag, result, detail, drawing source, cloud, verify]], problems first."""
    out, seen = [], set()

    def line(row, result, detail=''):
        out.append([row['values'][key], result, detail, '; '.join(dict.fromkeys(row['where'])), clouds.label(row, choice),
                    'Verify (unclear)' if row['low'] else 'Confirmed twice' if row['in_text'] else 'Verify'])

    for row in inside:
        tag = compact(row['values'][key])
        seen.add(tag)
        if tag not in listed:
            line(row, 'Missing in the list')
            continue
        differ = [f'{column}: list "{listed[tag][compact(column)]}", drawing "{row["values"][column]}"' for column in columns
                  if column not in (key, 'Remarks') and row['values'].get(column) and listed[tag].get(compact(column))
                  and compact(column) in headers and compact(listed[tag][compact(column)]) != compact(row['values'][column])]
        line(row, 'Value differs' if differ else 'OK', '; '.join(differ))
    for row in outside:
        tag = compact(row['values'][key])
        seen.add(tag)
        if tag in listed and choice == 'scope':
            line(row, 'In the list but outside the scope clouds')
    if choice in ('all', 'scope'):  # with the other choices only part of the drawings is read
        out += [[row['tag'], 'Not found on the drawings read', 'Deleted, on another drawing, or a different tag?', '', '', 'Verify']
                for tag, row in listed.items() if tag not in seen]
    order = ['Missing in the list', 'Value differs', 'In the list but outside the scope clouds', 'Not found on the drawings read', 'OK']
    return sorted(out, key=lambda row: (order.index(row[1]), str(row[0])))


def save(job, folder, doc_id, title, number, entry, key, columns, inside, outside, report, choice, present, facts):
    """Compare, save the report and return the job result."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from .deliverables import _table
    rows = [row for row in inside if row['values'].get(key)]
    tags = {compact(row['values'][key]) for row in rows + outside} - {''}
    listed, headers = read_list(managed.read_bytes(entry) or b'', key, tags)
    result = compare(listed, headers, key, columns, rows, [row for row in outside if row['values'].get(key)], choice)
    counts = {}
    for row in result:
        counts[row[1]] = counts.get(row[1], 0) + 1
    book = Workbook()
    sheet = book.active
    sheet.title = 'Check result'
    _table(sheet, ['No.', key, 'Result', 'Detail', 'Drawing source', 'Cloud', 'Verify'],
           [[index, *row] for index, row in enumerate(result, start=1)], [6, 24, 34, 70, 50, 22, 18])
    info = book.create_sheet('Basis & Summary')
    for line in [[f'{number} {title} – check against drawings'], ['DRAFT – for engineering check. Prepared with RADAI; the list was not changed.'],
                 [], *facts, ['List checked', f'{entry.name} (version {entry.current_version.number if entry.current_version else "-"})'],
                 ['Items in the list', len(listed)], [], *([name, count] for name, count in counts.items()), [],
                 clouds.basis(choice, present) or ['Clouds', 'None found on the drawings.'],
                 ['Values', 'Compared only where the list has a column with the same name as in RADAI\'s reading.']]:
        info.append(line)
    info['A1'].font, info['A2'].font = Font(bold=True, size=14), Font(bold=True, color='C00000')
    info.column_dimensions['A'].width, info.column_dimensions['B'].width = 40, 100
    _table(book.create_sheet('Sources'), ['File', 'File version', 'Parts read', 'Rows found', 'Read by', 'Note'],
           [[p['name'], p['version'], p['sheets'], p['lines'], p['method'], p['error']] for p in report], [44, 12, 12, 12, 28, 60])
    out = io.BytesIO()
    book.save(out)
    place = f'{job.scope.relative_path}/{folder}/{CHECK_FOLDER}'
    managed.ensure_folder(job.scope, place, job.requested_by)
    name = managed._clean_name(f'{number}-{doc_id}{MARK} {timezone.localdate():%Y-%m-%d} {title}.xlsx')
    saved, _ = managed.put_file(job.scope, f'{place}/{name}', out.getvalue(), job.requested_by)
    issues = len(result) - counts.get('OK', 0)
    return {'check': {'list': entry.name, 'issues': issues, 'counts': counts}, 'lines': issues, 'unit': 'finding',
            'pids': report, 'files': [{'id': str(saved.pk), 'name': saved.name, 'path': saved.relative_path}], 'archived': [],
            'folder': place, 'scope': str(job.scope.pk), 'doc_id': doc_id, 'title': title, 'clouds': sorted(present)}
