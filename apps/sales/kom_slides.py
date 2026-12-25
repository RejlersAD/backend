"""The AI-written slides of the KOM presentation (kom_writer output, stored in the KOM record).

Each function draws one agenda component from the writer's checked content and returns True, or
returns False when the record holds no such content, so the caller draws the no-AI version. Text is
the writer's; quantities come from the tender sheet reader; layout comes from the company template
(kom_pptx.Deck). Sources are printed in one short line per slide and in full in the speaker notes.
"""
from __future__ import annotations

import hashlib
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


def choose(deck, key, options):
    """Draw component `key` in one of its designs: options [(design, draw)] where draw() returns False
    when its content does not fit (nothing drawn). The first design tried depends on the tender (deck.seed),
    so tenders look different while a rebuild of the same tender looks the same; the design of the slide
    before is tried last. The last option always draws (a table or the grouped-points panel)."""
    options = [option for option in options if option[1]]
    if not options:
        return False
    start = int(hashlib.sha1(f'{deck.seed}:{key}'.encode()).hexdigest(), 16) % len(options)
    ordered = options[start:] + options[:start]
    ordered.sort(key=lambda option: option[0] == deck.last_design)
    for design, draw in ordered:
        if draw() is not False:
            deck.last_design = design
            return True
    return False


def _split(text):
    parts = [part.strip() for part in re.split(r';\s+', text or '') if part.strip()]
    return [part[0].upper() + part[1:] for part in parts]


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
        # Figure tiles: counts of the package rows (never sums of tender quantities).
        strip = [('Work packages', str(len(table)))] + [(f'{area} packages', str(len(part[3])))
                                                       for area, part in zip(areas, parts)]
        unclear = sum(1 for sheet in sheets.values() if sheet.get('issues'))
        if unclear:
            strip.append(('Sheets to clarify', str(unclear)))
        if deck.twin(item['title'], parts[0], parts[1], foot=foot, source=source, notes=notes, strip=strip) or \
                deck.twin(item['title'], parts[0], parts[1], foot=foot, source=source, notes=notes):
            deck.last_design = 'twin'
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


def render(deck, item, slides, registers, row):
    """Draw agenda component `item` from the writer's content; False when there is none."""
    key = item['key']
    name = {'scope': 'packages'}.get(key, key)
    content = (slides or {}).get(name)
    if not content:
        return False
    source, notes = source_line(content.get('refs')), slide_notes(content, item)
    title = item['title']

    def cards(groups, style, strip=(), foot=''):
        return lambda: deck.cards(title, groups, style, strip=strip, foot=foot, source=source, notes=notes)

    def panel(groups, side=None):
        return lambda: deck.panel(title, groups, side=side, source=source, notes=notes)

    def table(rows, columns, widths, after=()):
        return lambda: deck.table(title, columns, widths, rows, notes=notes, source=source, after=after)

    if key == 'introduction':
        glance = [[entry['label'], entry['value']] for entry in content.get('glance') or []]
        groups = _groups(content)
        strip = [tuple(entry) for entry in glance] if 2 <= len(glance) <= 6 else ()
        side = ('Tender at a glance', ['Parameter', 'Tender basis'], [2.0, 3.5], glance) if glance else None
        return choose(deck, key, [('band', strip and cards(groups, 'band', strip)),
                                  ('rule', strip and cards(groups, 'rule', strip)),
                                  ('panel', panel(groups, side))])
    if key in ('objectives', 'inputs'):
        groups = _groups(content)
        if key == 'inputs':
            from .kom_pptx import QUALIFICATION_CATEGORIES

            agreed = [entry for entry in row.decisions or [] if entry.get('category') in QUALIFICATION_CATEGORIES]
            if agreed:
                groups.append(('Agreed in the meeting', [f'Qualifications and assumptions: {len(agreed)} (see KOM decisions)']))
        return choose(deck, key, [('band', cards(groups, 'band')), ('rule', cards(groups, 'rule')),
                                  ('bar', cards(groups, 'bar')), ('panel', panel(groups))])
    if key == 'background':
        why = [entry['text'] for entry in content.get('why') or []]
        rows = [[entry['area'], entry['item'], entry['description']] for entry in content.get('rows') or []]
        if not rows:
            return False
        columns, widths = ['Area', 'Existing facility', 'What exists'], [2.2, 2.9, 6.65]
        after = ([('Why the work is needed', 'bold')] + [(f'•  {text}', '') for text in why]) if why else ()
        return choose(deck, key, [
            ('callout', why and (lambda: deck.callout_table(title, columns, widths, rows, 'Why the work is needed',
                                                            why, source=source, notes=notes))),
            ('table', table(rows, columns, widths, after))])
    if key == 'scope':
        return _scope(deck, item, content, registers)
    if key == 'approach':
        steps = [(entry['title'], entry['detail']) for entry in content.get('steps') or []]
        groups, heading = _groups(content), f"{title}: proposed execution route"
        return choose(deck, key, [
            ('chevrons', steps and (lambda: deck.chevrons(heading, steps, groups, source=source, notes=notes))),
            ('steps', steps and (lambda: deck.steps(heading, steps, groups, source=source, notes=notes))),
            ('flow', lambda: deck.flow(heading, steps, groups, source=source, notes=notes))])
    if key == 'facilities':
        common = [entry['text'] for entry in content.get('common') or []]
        entries = content.get('rows') or []
        if not entries:
            return False
        foot = ('Common engineering services: ' + '  •  '.join(common)) if common else ''
        groups = [(entry['area'], [f"Existing: {entry['existing']}", f"New or modified: {entry['change']}"])
                  for entry in entries]
        return choose(deck, key, [
            ('bar', cards(groups, 'bar', foot=foot)), ('band', cards(groups, 'band', foot=foot)),
            ('table', table([[entry['area'], entry['existing'], entry['change']] for entry in entries],
                            ['Area', 'Existing', 'New or modified scope'], [2.6, 4.0, 5.15],
                            [(foot, '')] if foot else ()))])
    if key == 'disciplines':
        entries = content.get('rows') or []
        groups = [(entry['discipline'], [entry['activities'], f"Deliverables: {entry['deliverables']}"])
                  for entry in entries]
        drawn = bool(entries) and choose(deck, key, [
            ('band', cards(groups, 'band')),
            ('table', table([[entry['discipline'], entry['activities'], entry['deliverables']] for entry in entries],
                            ['Discipline', 'Key activities', 'Deliverables'], [2.3, 5.6, 3.85]))])
        support = (slides or {}).get('support')
        if drawn and support:
            people = [(f"{entry['experience']}: {entry['roles']}", '') for entry in support.get('personnel') or []]
            rows = [[entry['function'], entry['activities'], entry['outputs']] for entry in support.get('rows') or []]
            after = ([('Key personnel: minimum experience stated in the tender', 'bold')] + people) if people else ()
            if rows:
                deck.table(f"{item['title']}: management and support", ['Function', 'Key activities', 'Outputs'],
                           [2.8, 5.3, 3.65], rows, notes=slide_notes(support), source=source_line(support.get('refs')),
                           after=after)
                deck.last_design = 'table'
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
        deck.last_design = 'table'
        if software and deck.twin(item['title'], ('Engineering basis', ['Topic', 'Requirement'], [1.7, 4.05], rows),
                                  ('Software required by the tender', ['Discipline', 'Software'], [1.7, 4.05], software),
                                  foot=foot, source=source, notes=notes):
            deck.last_design = 'twin'
            return True
        deck.table(item['title'], ['Topic', 'Requirement'], [2.6, 9.15], rows, notes=notes, source=source,
                   after=[(foot, '')] if foot else ())
        if software:
            deck.table(f"{item['title']}: software", ['Discipline', 'Software required by the tender'], [2.6, 9.15],
                       software, notes=notes, source=source)
        return True
    if key == 'deliverables':
        listed = registers.get('deliverables') or []
        entries = content.get('rows') or []
        if not entries:
            return False
        note = (f'Deliverables register: {len(listed)} entries in the KOM record. ' if listed else '') + \
            'Quantities and hours are estimated by the disciplines (TBC).'
        groups = [(entry['discipline'], _split(entry['groups'])) for entry in entries]
        return choose(deck, key, [
            ('rule', cards(groups, 'rule', foot=note)),
            ('table', table([[entry['discipline'], entry['groups'], 'TBC'] for entry in entries],
                            ['Discipline', 'Main deliverable groups', 'Qty / hours'], [2.6, 7.65, 1.5], [(note, '')]))])
    if key == 'schedule':
        entries = [[entry['milestone'], entry['status']] for entry in content.get('rows') or []]
        if not entries:
            return False
        return choose(deck, key, [
            ('timeline', lambda: deck.timeline(title, [tuple(entry) for entry in entries], source=source, notes=notes)),
            ('table', table(entries, ['Milestone', 'Date / status'], [4.6, 7.15]))])
    return False
