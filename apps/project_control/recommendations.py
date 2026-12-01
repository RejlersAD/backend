"""Next best actions for an engineering project: what is late, blocked or missing, and where documents belong.

Everything is read from what RADAI already holds (no AI call, no new data): the engineering register (dates,
status, Needs, owners), the project's managed folder (which files exist where) and the placement advice of
apps.file_replica.placement. Each recommendation says why, how urgent it is, and the folder to act in.
The health score is a simple, explainable sum of penalties so a team can see exactly what moves it.
"""
from django.utils import timezone

from .register_models import COMPLETE, OUT_OF_SCOPE

# Supporting documents a discipline normally needs from the client before its deliverables can be done well.
# (label, words that identify such a file by name). Soft-coded; extend with REGISTER_CLIENT_INPUTS in settings.
CLIENT_INPUTS = {
    'Process': [('Basis of Design / design basis data', ['basis of design', 'bod', 'design basis', 'dbm']),
                ('Feed, product and utility data', ['feed', 'composition', 'product spec', 'utility', 'utilities']),
                ('Existing P&IDs / PFDs of the plant', ['p&id', 'pid', 'pfd', 'as-built', 'as built'])],
    'Mechanical': [('Client mechanical standards / existing equipment data', ['mechanical', 'equipment', 'datasheet', 'dep'])],
    'Piping': [('Client piping specifications / material classes', ['piping', 'pms', 'piping class', 'material spec'])],
    'Electrical': [('Existing single line diagrams and load data', ['sld', 'single line', 'load list', 'electrical'])],
    'Instrumentation': [('Client instrumentation standards / approved vendor list', ['instrument', 'vendor list', 'avl', 'dcs', 'esd'])],
    'Civil & Structural': [('Topographic and geotechnical survey', ['survey', 'geotech', 'topo', 'soil'])],
    'HSE': [('Client HSE requirements and studies', ['hse', 'safety', 'hazop', 'hazid', 'qra'])],
    'Pipeline': [('Pipeline route / survey data', ['route', 'alignment', 'survey', 'pipeline'])],
    'Corrosion & Integrity': [('Inspection and corrosion history', ['corrosion', 'inspection', 'integrity', 'thickness'])],
}
CLIENT_FOLDER = '4. Client Input Data'
LOOSE_LEVELS = ('', '5. Engineering', '8. Deliverables & Transmittals')  # files should not sit loose here
EXPECTED_LOOSE = {'project info.txt'}  # placed in the project root by the Project Setup Standard itself
PENALTY = {'late': (6, 36), 'hold': (4, 20), 'input': (5, 20), 'mismatch': (2, 12), 'misplaced': (1, 8), 'undated': (10, 10),
           'soon': (2, 10)}
MAX_PER_KIND = 8


def _client_inputs():
    from django.conf import settings
    return {**CLIENT_INPUTS, **(getattr(settings, 'REGISTER_CLIENT_INPUTS', None) or {})}


def _item(kind, priority, title, detail, path='', doc_id='', action='open', **extra):
    return {'kind': kind, 'priority': priority, 'title': title, 'detail': detail, 'path': path, 'doc_id': doc_id,
            'action': action, **extra}


def build(project, today=None):
    from apps.file_replica import managed, placement
    from .register_service import attach_server_files, register_summary
    today = today or timezone.localdate()
    data = attach_server_files(register_summary(project, today), project)
    rows, summary = data['rows'], data['summary']
    scope = managed.project_scope(project)
    index = placement.folder_index(scope) if scope else {}
    deliverables = placement.deliverable_folders(index)
    folder_of = lambda doc: deliverables.get(doc, ('',))[0]  # noqa: E731
    owner = {row['doc_id']: row['responsible'] for row in rows}
    status = {row['doc_id']: row['status_label'] for row in rows}
    items, counts = [], {}

    def add(kind, item):
        counts[kind] = counts.get(kind, 0) + 1
        if counts[kind] <= MAX_PER_KIND:
            items.append(item)

    if not scope:
        items.append(_item('setup', 1, 'Set up the project folder', 'There is no project folder yet, so documents have '
                           'nowhere to go. An administrator can set it up from the standard in Files.', action='files'))
    if not rows:
        items.append(_item('setup', 1, 'Start the engineering register', 'Start it from the RADAI standard or import the '
                           'Deliverables Register, so RADAI can track what is pending.', action='register'))
    in_scope = [row for row in rows if row['status'] not in OUT_OF_SCOPE]
    if in_scope and not summary['dated']:
        counts['undated'] = 1
        items.append(_item('undated', 1, 'Add planned dates', 'No deliverable has a planned finish, so nothing can be '
                           'late or due. Import the P6 schedule (.xer) in Register, or enter the dates.', action='register'))
    if rows and not data['info']['kom_date']:
        items.append(_item('setup', 3, 'Enter the kick-off (KOM) date', 'Durations and progress count from it.',
                           action='register'))

    # Late, waiting and due soon (most urgent first)
    for row in sorted((r for r in in_scope if r['late']), key=lambda r: r['planned_finish']):
        days = (today - timezone.datetime.fromisoformat(row['planned_finish']).date()).days
        files = row.get('files') or {}
        add('late', _item('late', 1, f"{row['doc_id']} {row['title']} is {days} day{'s' if days != 1 else ''} late",
                          f"Planned finish {row['planned_finish']}, status {row['status_label']}"
                          f"{', owner ' + row['responsible'] if row['responsible'] else ', no owner assigned'}"
                          f"{'; no working files yet' if files and not files.get('working') else ''}.",
                          folder_of(row['doc_id']), row['doc_id'], days=days))
    for row in (r for r in in_scope if r['on_hold']):
        waiting = ', '.join(f"{doc} ({status.get(doc, '?')}{', ' + owner[doc] if owner.get(doc) else ''})"
                            for doc in row['blocked_by'])
        add('hold', _item('hold', 1 if row['status'] == 'in_progress' else 2, f"{row['doc_id']} {row['title']} is waiting for its inputs",
                          f'It needs {waiting} to be issued first. Chase the owner, or agree to proceed on a preliminary issue.',
                          folder_of(row['blocked_by'][0]) if row['blocked_by'] else '', row['doc_id']))
    soon = (today + timezone.timedelta(days=14)).isoformat()
    for row in in_scope:
        files = row.get('files') or {}
        if (row['status'] == 'not_started' and row['planned_finish'] and today.isoformat() <= row['planned_finish'] <= soon
                and not files.get('working')):
            add('soon', _item('soon', 2, f"{row['doc_id']} {row['title']} is due {row['planned_finish']} and not started",
                              f"No working files in its folder yet{'; owner ' + row['responsible'] if row['responsible'] else '; assign an owner'}.",
                              folder_of(row['doc_id']), row['doc_id'], action='upload'))

    # Supporting documents from the client, per discipline that still has open work
    if scope:
        from apps.file_replica.managed import _live
        client_root = index.get(CLIENT_FOLDER.casefold())
        client_files = ([name.casefold() for name in _live(scope).filter(is_directory=False, relative_path__startswith=client_root + '/')
                         .values_list('name', flat=True)] if client_root else [])
        open_disciplines = sorted({row['discipline'] for row in in_scope if row['status'] not in COMPLETE})
        missing = [{'discipline': discipline, 'label': label}
                   for discipline in open_disciplines for label, words in _client_inputs().get(discipline, [])
                   if not any(word in name for name in client_files for word in words)]
        counts['input'] = len(missing)
        if len(missing) > 3:  # one checklist instead of a wall of separate items
            items.append(_item('input', 2, f'{len(missing)} supporting documents from the client not received yet',
                               f'Nothing in {CLIENT_FOLDER} looks like these yet. Upload each one there when the client sends it, '
                               'or raise a TQ for what is needed and missing.', client_root or '', action='upload', checklist=missing))
        else:
            for row in missing:
                items.append(_item('input', 2, f"{row['discipline']}: {row['label']} not received",
                                   f'No file in {CLIENT_FOLDER} looks like it. Upload it there when the client sends it, or raise a TQ '
                                   'if it is needed and missing.', client_root or '', action='upload', discipline=row['discipline']))

    # Register and files disagree (wrong status, missing issued file, file names)
    for row in rows:
        findings = row.get('file_findings') or []
        if findings:  # one card per deliverable, every finding listed; the score counts each finding
            add('mismatch', _item('mismatch', 2, f"{row['doc_id']} {row['title']}: register and files disagree",
                                  '; '.join(findings) + '.', folder_of(row['doc_id']), row['doc_id']))
            counts['mismatch'] += len(findings) - 1

    # Files that sit loose in the wrong level, with where they belong
    if scope:
        from apps.file_replica.managed import _live
        root = scope.relative_path
        code = managed.BAD_NAME_CHARS.sub('-', (project.code or '').strip())
        for entry in _live(scope).filter(is_directory=False).only('id', 'name', 'relative_path')[:5000]:
            parent = entry.relative_path[len(root) + 1:].rpartition('/')[0]
            if parent not in LOOSE_LEVELS and not (parent.startswith('5. Engineering/') and parent.count('/') == 1):
                continue
            if not parent and entry.name.casefold() in EXPECTED_LOOSE:
                continue
            advice = placement.suggest(scope, entry.name, index, deliverables, code)
            where = advice['folder'] if advice else 'its deliverable or topic folder'
            add('misplaced', _item('misplaced', 3, f'Move {entry.name}', f"It sits in {parent or 'the project root'}. "
                                   f"Suggested: {where}" + (f" ({advice['reason']})" if advice else '') + '.',
                                   advice['path'] if advice else '', advice['doc_id'] if advice else '', action='move',
                                   file_path=entry.relative_path, entry_id=str(entry.pk)))

    score = 100
    for kind, (each, cap) in PENALTY.items():
        score -= min(cap, each * counts.get(kind, 0))
    score = max(0, score)
    items.sort(key=lambda item: (item['priority'], -item.get('days', 0)))
    return {
        'generated_at': timezone.now(), 'score': score,
        'grade': 'On track' if score >= 85 else 'Needs attention' if score >= 65 else 'At risk',
        'counts': counts, 'items': items, 'quick_wins': counts.get('misplaced', 0),
        'progress': {key: summary.get(key) for key in ('planned', 'actual', 'spi', 'issued', 'in_scope', 'late', 'holds')},
        'penalties': {kind: min(cap, each * counts.get(kind, 0)) for kind, (each, cap) in PENALTY.items() if counts.get(kind)},
        'folder': scope.relative_path if scope else None, 'scope_id': str(scope.pk) if scope else None,
    }
