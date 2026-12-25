"""The AI-written slides of the KOM presentation (kom_writer output, stored in the KOM record).

Each function draws one agenda component from the writer's checked content and returns True, or
returns False when the record holds no such content, so the caller draws the no-AI version. Text is
the writer's; quantities come from the tender sheet reader; layout comes from the company template
(kom_pptx.Deck). Sources are printed in one short line per slide and in full in the speaker notes.
"""
from __future__ import annotations

import re

WRITER_NOTE = 'Slide text written by RADAI\'s AI writer from the cited tender text: check it before the meeting.'
_SCOPE_WORD = re.compile(r'\s*scope$', re.I)
MAX_BASIC_ROWS = 5   # tender rows added to the basic information table (one slide)


def _text(value):
    return ' '.join(str(value or '').split())


def _page_numbers(location):
    numbers = [int(value) for value in re.findall(r'\d{1,4}', location or '')]
    if re.search(r'[–-]', location or '') and len(numbers) == 2:
        return set(range(numbers[0], numbers[1] + 1)) if numbers[1] - numbers[0] < 400 else set(numbers)
    return set(numbers)


def _ranges(pages):
    pages, result = sorted(pages), []
    for page in pages:
        if result and page == result[-1][1] + 1:
            result[-1][1] = page
        else:
            result.append([page, page])
    return ', '.join(str(a) if a == b else f'{a}–{b}' for a, b in result)


def source_line(refs, limit=165):
    """'Sources: <file> pp. …; <file> p. …' for the cited excerpts (tender files first)."""
    files, others = {}, []
    for ref in (refs or {}).values():
        if ref.get('kind') == 'tender' or (ref.get('kind') == 'register' and ref.get('location')):
            files.setdefault(ref.get('source') or 'Tender', set()).update(_page_numbers(ref.get('location')))
        else:
            label = 'opportunity record' if ref.get('kind') == 'record' else 'RADAI tender reading'
            if label not in others:
                others.append(label)
    parts = []
    for name, pages in files.items():
        listed = _ranges(pages)
        parts.append(f"{name}, {'p.' if len(pages) == 1 else 'pp.'} {listed}" if pages else name)
    text = 'Sources: ' + '; '.join(parts + others)
    if len(text) > limit:   # too many pages: the page span of each file
        parts = [f'{name}, pp. {min(pages)}–{max(pages)}' if len(pages) > 1 else
                 (f'{name}, p. {min(pages)}' if pages else name) for name, pages in files.items()]
        text = 'Sources: ' + '; '.join(parts + others)
    return text if len(text) <= limit + 60 else text[:limit + 57].rsplit(';', 1)[0] + '; see notes'


def slide_notes(content, item=None, extra=()):
    lines = [WRITER_NOTE]
    if item and item.get('prompt'):
        lines.append(f"Meeting prompt: {item['prompt']}")
    lines += list(extra)
    lines += [f"- [{cite}] {ref.get('source')}{', ' + ref['location'] if ref.get('location') else ''}: {ref.get('text')}"
              for cite, ref in (content.get('refs') or {}).items()]
    return lines


def _groups(content, field='groups'):
    return [(group['heading'], [bullet['text'] for bullet in group['bullets']]) for group in content.get(field) or []]


def basic_rows(slides, known_labels, known_values):
    """Tender facts for the basic information table that the record rows do not give: (rows, refs)."""
    content = (slides or {}).get('introduction') or {}
    rows, refs = [], {}
    labels = {_text(label).casefold() for label in known_labels}
    values = ' '.join(known_values).casefold()
    for row in content.get('basic') or []:
        if row['label'].casefold() in labels or (row['value'].casefold() in values and len(row['value']) > 6):
            continue
        if len(rows) >= MAX_BASIC_ROWS:
            break
        rows.append([row['label'], row['value']])
        refs.update({cite: content['refs'][cite] for cite in row['cites'] if cite in content.get('refs', {})})
    return rows, refs


def _compact(sheet):
    """One sheet's quantities in one cell: by scope as the tender states them, then the note quantities."""
    from .kom_quantities import _fmt

    groups = [group for group in sheet.get('groups') or [] if group.get('summary')]
    parts = [group['summary'] if len(groups) == 1 else
             f"{_SCOPE_WORD.sub('', group['label'])}: {group['summary']}" for group in groups]
    for row in sheet.get('note_quantities') or []:
        number = _fmt(row['quantity'])
        # The note numbers and texts are in the speaker notes; the cell keeps the quantity only.
        parts.append(f"{number} {row['kind']} (design basis)" if row['basis'] == 'design basis' else f"{number} {row['kind']}")
    return '; '.join(parts) + (' *' if sheet.get('issues') else '') if parts else ('-' + (' *' if sheet.get('issues') else ''))


def _package_notes(quantities):
    notes = []
    for sheet in quantities.get('sheets') or []:
        written = ' '.join(f"{note['number']}) {note['text']}" if note['number'] else note['text']
                           for note in sheet.get('notes') or [])
        notes.append(f"- Package {sheet['package']} ({sheet.get('source_file')}, {sheet.get('source_page')})"
                     + (f": notes {written}" if written else ''))
        notes += [f'  To clarify: {issue}' for issue in sheet.get('issues') or []]
    return notes


def _scope(deck, item, content, registers):
    quantities = registers.get('package_quantities') or {}
    sheets = {sheet['package']: sheet for sheet in quantities.get('sheets') or []}
    rows = content.get('packages') or []
    foot = ' '.join(entry['text'].rstrip('.') + '.' for entry in content.get('notes') or [])
    if any(sheet.get('issues') for sheet in sheets.values()):
        foot = (foot + ' ' if foot else '') + '* The tender sheet\'s totals disagree: see Clarifications to raise.'
    source, notes = source_line(content.get('refs')), slide_notes(content, item, _package_notes(quantities))
    if not rows:
        groups = _groups(content)
        if not groups:
            return False
        deck.panel(item['title'], groups, foot=foot, source=source, notes=notes)
        return True
    if sheets:
        columns, widths = ['Pkg', 'Work package', 'Tender quantity'], [0.7, 2.75, 2.3]
        table = [[row['package'], row['name'], _compact(sheets[row['package']]) if row['package'] in sheets else '-',
                  row.get('area') or ''] for row in rows]
    else:
        columns, widths = ['Pkg', 'Work package', 'Area'], [0.9, 7.0, 3.85]
        table = [[row['package'], row['name'], row.get('area') or '-', ''] for row in rows]
    areas = list(dict.fromkeys(entry[3] for entry in table))
    if sheets and len(areas) == 2 and all(areas):
        parts = [(area.upper(), columns, widths, [entry[:3] for entry in table if entry[3] == area]) for area in areas]
        if deck.twin(item['title'], parts[0], parts[1], foot=foot, source=source, notes=notes):
            return True
    if sheets and any(areas):
        columns, widths = ['Area', 'Pkg', 'Work package', 'Tender quantity'], [1.5, 0.8, 4.6, 4.85]
        table = [[entry[3] or '-'] + entry[:3] for entry in table]
    else:
        table = [entry[:3] for entry in table]
        widths = [0.9, 5.6, 5.25] if sheets else widths
    deck.table(item['title'], columns, widths, table, notes=notes, source=source,
               after=[(foot, '')] if foot else ())
    return True


def _tables(deck, item, content, rows, columns, widths, after=()):
    if not rows:
        return False
    deck.table(item['title'], columns, widths, rows, notes=slide_notes(content, item),
               source=source_line(content.get('refs')), after=after)
    return True


def render(deck, item, slides, registers, row):
    """Draw agenda component `item` from the writer's content; False when there is none."""
    key = item['key']
    name = {'scope': 'packages'}.get(key, key)
    content = (slides or {}).get(name)
    if not content:
        return False
    source, notes = source_line(content.get('refs')), slide_notes(content, item)
    if key == 'introduction':
        glance = [[entry['label'], entry['value']] for entry in content.get('glance') or []]
        deck.panel(item['title'], _groups(content),
                   side=('Tender at a glance', ['Parameter', 'Tender basis'], [2.0, 3.5], glance) if glance else None,
                   source=source, notes=notes)
        return True
    if key in ('objectives', 'inputs'):
        groups = _groups(content)
        if key == 'inputs':
            from .kom_pptx import QUALIFICATION_CATEGORIES

            agreed = [entry for entry in row.decisions or [] if entry.get('category') in QUALIFICATION_CATEGORIES]
            if agreed:
                groups.append(('Agreed in the meeting', [f'Qualifications and assumptions: {len(agreed)} (see KOM decisions)']))
        deck.panel(item['title'], groups, source=source, notes=notes)
        return True
    if key == 'background':
        why = [entry['text'] for entry in content.get('why') or []]
        after = ([('Why the work is needed', 'bold')] + [(f'•  {text}', '') for text in why]) if why else ()
        return _tables(deck, item, content, [[entry['area'], entry['item'], entry['description']]
                                             for entry in content.get('rows') or []],
                       ['Area', 'Existing facility', 'What exists'], [2.2, 2.9, 6.65], after)
    if key == 'scope':
        return _scope(deck, item, content, registers)
    if key == 'approach':
        steps = [(entry['title'], entry['detail']) for entry in content.get('steps') or []]
        deck.flow(f"{item['title']}: proposed execution route", steps, _groups(content), source=source, notes=notes)
        return True
    if key == 'facilities':
        common = [entry['text'] for entry in content.get('common') or []]
        return _tables(deck, item, content, [[entry['area'], entry['existing'], entry['change']]
                                             for entry in content.get('rows') or []],
                       ['Area', 'Existing', 'New or modified scope'], [2.6, 4.0, 5.15],
                       [('Common engineering services: ' + '  •  '.join(common), '')] if common else ())
    if key == 'disciplines':
        drawn = _tables(deck, item, content, [[entry['discipline'], entry['activities'], entry['deliverables']]
                                              for entry in content.get('rows') or []],
                        ['Discipline', 'Key activities', 'Deliverables'], [2.3, 5.6, 3.85])
        support = (slides or {}).get('support')
        if drawn and support:
            people = [(f"{entry['experience']}: {entry['roles']}", '') for entry in support.get('personnel') or []]
            rows = [[entry['function'], entry['activities'], entry['outputs']] for entry in support.get('rows') or []]
            after = ([('Key personnel: minimum experience stated in the tender', 'bold')] + people) if people else ()
            if rows:
                deck.table(f"{item['title']}: management and support", ['Function', 'Key activities', 'Outputs'],
                           [2.8, 5.3, 3.65], rows, notes=slide_notes(support), source=source_line(support.get('refs')),
                           after=after)
            elif people:
                deck.panel(f"{item['title']}: management and support",
                           [('Key personnel: minimum experience', [text for text, _ in people])],
                           source=source_line(support.get('refs')), notes=slide_notes(support))
        return drawn
    if key == 'requirements':
        from .kom_pptx import _requirement_entries

        rows = [[entry['topic'], entry['requirement']] for entry in content.get('rows') or []]
        software = [[entry['discipline'], entry['software']] for entry in content.get('software') or []]
        status = _requirement_entries(registers, row.compliance or {})
        foot = status[0][0] if status else ''
        if not rows:
            return False
        if software and deck.twin(item['title'], ('Engineering basis', ['Topic', 'Requirement'], [1.7, 4.05], rows),
                                  ('Software required by the tender', ['Discipline', 'Software'], [1.7, 4.05], software),
                                  foot=foot, source=source, notes=notes):
            return True
        deck.table(item['title'], ['Topic', 'Requirement'], [2.6, 9.15], rows, notes=notes, source=source,
                   after=[(foot, '')] if foot else ())
        if software:
            deck.table(f"{item['title']}: software", ['Discipline', 'Software required by the tender'], [2.6, 9.15],
                       software, notes=notes, source=source)
        return True
    if key == 'deliverables':
        listed = registers.get('deliverables') or []
        after = [(f'Deliverables register: {len(listed)} entries in the KOM record. Quantities and hours are '
                  'estimated by the disciplines.', '')] if listed else ()
        return _tables(deck, item, content, [[entry['discipline'], entry['groups'], 'TBC']
                                             for entry in content.get('rows') or []],
                       ['Discipline', 'Main deliverable groups', 'Qty / hours'], [2.6, 7.65, 1.5], after)
    if key == 'schedule':
        return _tables(deck, item, content, [[entry['milestone'], entry['status']] for entry in content.get('rows') or []],
                       ['Milestone', 'Date / status'], [4.6, 7.15])
    return False
