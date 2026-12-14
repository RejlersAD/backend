"""Project automations on RADAI-managed project folders (soft-coded).

Mirrors "Project Setup Tool\\Documentation\\LINE-LIST-AUTOMATION.md", which used to run as a
scheduled task against R:. Paths and file names below are relative to the project folder and can be
overridden per deployment with settings.FILE_REPLICA_AUTOMATION, e.g.

    FILE_REPLICA_AUTOMATION = {'line_list': {'output_folder': '5. Engineering/5.1 Process/Line Lists'}}

Every output is a DRAFT for engineering check: nothing is issued, transmitted or entered in a register.
"""
import io
import logging
import re
import string
import threading
import time
from collections import OrderedDict
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from . import managed
from .models import ReplicaEntry, ReplicaJob

logger = logging.getLogger(__name__)

DEFAULTS = {
    'line_list': {
        'label': 'Build draft line list from P&IDs',
        'pid_folder': '5. Engineering/5.1 Process/PRO-006 P&IDs',
        'output_folder': '5. Engineering/5.1 Process/PRO-010 Line List',
        'archive_folder': '9. Archive',
        'list_name': '{number}-PRO-010-{rev}_Line List (DRAFT).xlsx',
        'summary_name': '{number}-PRO-010-{rev}_Line List Summary.xlsx',
        'extensions': ['.pdf'],
        'max_pids': 40,
        # Line numbers are recognised in any project format: size + inch mark, a service code, then 2-5 more
        # dash-separated groups, one of them a 3-6 digit sequence. Examples:
        #   10"-SG-AC3N-8133 (size-service-class-sequence)  16"-PG-5140-031440-X-N (ADCO: size-service-sequence-class-ins-trace)
        'pattern': r'(?<![A-Z0-9])(\d{1,2}(?:\s?\d/\d)?|\d/\d)\s?(?:"|\u201d|\'\')\s?-\s?([A-Z]{1,4})((?:\s?-\s?[A-Z0-9]{1,8}){2,5})(?![A-Z0-9])',
        # Outlined/scanned drawings with no readable text: AI vision first (providers tried in order), then OCR.
        'vision_providers': ['claude', 'openai', 'gemini'],
        'use_vision': True,
        # Auto also has the first available AI model (the organization's API keys) read every drawing that has
        # text, so each line is checked by two independent readings ("Confirmed twice" / "Verify").
        'auto_verify': True,
        'use_ocr': True,
        # OCR of a large drawing set can run for hours on a small server: stop each drawing after this long and
        # keep (and say) what was read.
        'ocr_max_minutes': 15,
    },
    # Any other deliverable folder of the project (equipment list, instrument index, design basis...): deliverables.py.
    'deliverable': {'label': 'Draft a project deliverable from its source documents'},
}
# A running job reports that it is alive this often; with no sign of life for STALE_AFTER_MINUTES it is
# reported as failed (e.g. the server restarted mid-run).
HEARTBEAT_SECONDS = 60
STALE_AFTER_MINUTES = 10


def config(kind, scope=None):
    """Settings of an action. With a project folder, a P&ID or line list folder the team renamed is found by its Doc ID."""
    overrides = (getattr(settings, 'FILE_REPLICA_AUTOMATION', None) or {}).get(kind) or {}
    cfg = {**DEFAULTS[kind], **overrides}
    if scope is not None and kind == 'line_list':
        from .placement import deliverable_folders, folder_index
        index = folder_index(scope)
        by_doc = deliverable_folders(index)
        for name, doc_id in (('pid_folder', 'PRO-006'), ('output_folder', 'PRO-010')):
            if cfg[name].casefold() not in index and doc_id in by_doc:
                cfg[name] = by_doc[doc_id][0][len(scope.relative_path) + 1:]
    return cfg


def kinds():
    """What the chat and the API may start: {kind: label}."""
    return {kind: config(kind)['label'] for kind in DEFAULTS}


# --------------------------------------------------------------------------- running jobs

def start(job):
    """Run a job in the background (inline when FILE_REPLICA_JOBS_INLINE, e.g. in tests)."""
    if getattr(settings, 'FILE_REPLICA_JOBS_INLINE', False):
        run(job.pk)
        return
    # Start only once the job row is committed, so the worker thread (its own DB connection) can read it.
    transaction.on_commit(lambda: threading.Thread(target=_thread_main, args=(job.pk,), daemon=True,
                                                   name=f'replica-job-{job.pk}').start())


def _heartbeat(job_id, stop):
    while not stop.wait(HEARTBEAT_SECONDS):
        try:
            close_old_connections()
            ReplicaJob.objects.filter(pk=job_id, status='running').update(updated_at=timezone.now())
        except Exception:  # noqa: BLE001 - a missed beat must not end the heartbeat
            logger.warning('Replica job %s heartbeat missed', job_id)
    connection.close()


def _thread_main(job_id):
    close_old_connections()
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(job_id, stop), daemon=True, name=f'replica-beat-{job_id}').start()
    try:
        run(job_id)
    finally:
        stop.set()
        close_old_connections()


def run(job_id):
    job = ReplicaJob.objects.select_related('scope__source', 'scope__project', 'requested_by').get(pk=job_id)
    if job.status != 'queued':
        return job
    ReplicaJob.objects.filter(pk=job.pk).update(status='running', updated_at=timezone.now())
    job.status = 'running'
    try:
        from .deliverables import build_deliverable
        handler = {'line_list': build_line_list, 'deliverable': build_deliverable}[job.kind]
        from apps.ai_budget.hooks import suppressed
        with suppressed():  # the job charges its own AI-vision calls to the project
            result = handler(job)
        ReplicaJob.objects.filter(pk=job.pk).update(status='completed', result=result, completed_at=timezone.now(),
                                                    updated_at=timezone.now())
    except Exception as exc:  # noqa: BLE001 - the job records the failure for the person who asked
        logger.exception('Replica job %s (%s) failed', job.pk, job.kind)
        ReplicaJob.objects.filter(pk=job.pk).update(status='failed', error=f'{type(exc).__name__}: {exc}'[:1000],
                                                    completed_at=timezone.now(), updated_at=timezone.now())
    return ReplicaJob.objects.get(pk=job.pk)


def mark_stale(queryset):
    cutoff = timezone.now() - timedelta(minutes=STALE_AFTER_MINUTES)
    queryset.filter(status__in=['queued', 'running'], updated_at__lt=cutoff).update(
        status='failed', error='Stopped without finishing (the server may have restarted). Run it again.',
        completed_at=timezone.now())


def _progress(job, **values):
    job.progress = {**(job.progress or {}), **values}
    ReplicaJob.objects.filter(pk=job.pk).update(progress=job.progress, updated_at=timezone.now())


# --------------------------------------------------------------------------- line list

def _join(*parts):
    return '/'.join(part.strip('/') for part in parts if part)


def pid_files(scope, cfg=None, only=None):
    """Current P&ID files in the project's P&ID folder (optionally only the named ones)."""
    cfg = cfg or config('line_list', scope)
    folder = _join(scope.relative_path, cfg['pid_folder'])
    files = ReplicaEntry.objects.filter(scope=scope, deleted_at=None, is_directory=False,
                                        normalized_path__startswith=folder.casefold() + '/').order_by('relative_path')
    files = [entry for entry in files if entry.name.lower().endswith(tuple(cfg['extensions']))]
    if only:
        wanted = {str(name).casefold() for name in only}
        files = [entry for entry in files if entry.name.casefold() in wanted or entry.relative_path.casefold() in wanted]
    return files[:cfg['max_pids']]


def _revisions(scope, cfg, number):
    """Existing revisions of the line list in the output folder: {rev: [entries]} (A, B, ... order)."""
    folder = _join(scope.relative_path, cfg['output_folder'])
    names = {}
    for kind in ('list_name', 'summary_name'):
        pattern = re.escape(cfg[kind].format(number=number, rev='REVTOKEN')).replace('REVTOKEN', r'([A-Z]{1,2})')
        names[kind] = re.compile(f'^{pattern}$', re.IGNORECASE)
    found = {}
    for entry in ReplicaEntry.objects.filter(scope=scope, deleted_at=None, is_directory=False,
                                             parent_path__iexact=folder):
        for regex in names.values():
            match = regex.match(entry.name)
            if match:
                found.setdefault(match.group(1).upper(), []).append(entry)
    return OrderedDict(sorted(found.items(), key=lambda item: (len(item[0]), item[0])))


def _next_rev(revs):
    if not revs:
        return 'A'
    last = list(revs)[-1]
    letters = string.ascii_uppercase
    if last[-1] != 'Z':
        return last[:-1] + letters[letters.index(last[-1]) + 1]
    return 'A' * (len(last) + 1)


def parse_line_numbers(text, pattern=None):
    """Line numbers in a block of drawing text, any project format. Returns {line number: fields}."""
    regex = re.compile(pattern or config('line_list')['pattern'])
    found = {}
    for match in regex.finditer(text or ''):
        raw = re.sub(r'\s+', '', match.group(0)).replace('\u201d', '"').replace("''", '"')
        groups = raw.split('-')
        size = groups[0].rstrip('"')
        service = groups[1] if len(groups) > 1 else ''
        rest = groups[2:]
        sequence = next((g for g in rest if re.fullmatch(r'\d{3,5}', g)), '')
        if not sequence and not any(re.fullmatch(r'\d{3,6}', g) for g in rest):
            continue  # needs a numeric sequence somewhere: excludes drawing numbers and notes
        others = [g for g in rest if g != sequence]
        spec = next((g for g in others if re.search(r'\d', g)), others[0] if others else '')
        suffix = '-'.join(g for g in others if g != spec)
        found.setdefault(raw, {'tag': raw, 'size': size, 'service': service, 'sequence': sequence or rest[0],
                               'spec': spec, 'suffix': suffix})
    return found


# Chat provider id -> the P&ID vision extractor's provider id.
VISION_PROVIDER = {'anthropic': 'claude', 'claude': 'claude', 'openai': 'openai', 'gemini': 'gemini'}


def auto_attempts(cfg, job=None):
    """"Auto" AI readers for drawings, in order, honouring the organization's approved-model list.

    With no approved list every configured provider may read (its default vision model). With a list, a provider
    reads only with a model on it (the person's own chat menu is already filtered by the policy); a provider
    with no approved model is skipped rather than used against the policy."""
    providers = cfg.get('vision_providers') or []
    user = getattr(job, 'requested_by', None) if job is not None else None
    if user is None:
        return [(provider, None) for provider in providers]
    from apps.enterprise.enforcement import active_policy
    if not (active_policy(user) or {}).get('allowed_chat_models'):
        return [(provider, None) for provider in providers]
    from apps.core.ai_workspace_views import chat_models
    menu = [row for row in chat_models(user) if row['provider'] in ('anthropic', 'openai', 'gemini')]
    chat_id = {'claude': 'anthropic'}
    attempts = []
    for provider in providers:
        row = next((row for row in menu if row['provider'] == chat_id.get(provider, provider)), None)
        if row:
            attempts.append((provider, row['model_id']))
    return attempts


def _extract(data, cfg, job=None):
    """Line numbers from one P&ID. Returns (rows, method, pages); each row says which reading found it.

    With a model chosen in the chat for this request, that model always reads the drawing too (alongside the
    embedded text), so lines found by both are confirmed twice and the rest are marked to verify. If the chosen
    model cannot answer, no other paid model is used instead: the drawing text / OCR result is kept and noted.
    Without a choice ("Auto"): embedded text, cross-checked by the first AI model that answers (providers in order,
    via the organization's API keys) when auto_verify is on; then OCR for drawings nobody could read.
    """
    import pdfplumber
    chosen = ((job.params or {}).get('model') if job is not None else None) or None
    rows = {}
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        pages = len(pdf.pages)
        for number, page in enumerate(pdf.pages, start=1):
            for tag, row in parse_line_numbers(page.extract_text() or '', cfg['pattern']).items():
                rows.setdefault(tag, {**row, 'pages': [], 'found_by': ['drawing text']})['pages'].append(number)
            page.close()  # frees its parsed objects: a 72-sheet P&ID set took 8 GB without this
    import pymupdf
    from .clouds import shx_texts
    with pymupdf.open(stream=data, filetype='pdf') as pdf:  # text that AutoCAD drew as line work and kept as hidden notes
        for number, page in enumerate(pdf, start=1):
            for tag, row in parse_line_numbers('\n'.join(shx_texts(page)), cfg['pattern']).items():
                found = rows.setdefault(tag, {**row, 'pages': [], 'found_by': ['drawing text']})['pages']
                if number not in found:
                    found.append(number)
    if rows and not chosen and not cfg.get('auto_verify'):
        return list(rows.values()), 'embedded text', pages
    note = ''
    if cfg.get('use_vision') or chosen:
        from apps.ai_budget import hooks as ai_budget
        from apps.core.ai_consumer_clients import project_keys
        from apps.pid_checker_v2.services.vision_extractor import extract_line_tags_via_vision
        own_keys = ai_budget.dedicated_keys(job.scope.project) if job is not None else {}  # as in the project's chats
        attempts = ([(VISION_PROVIDER.get(chosen['provider']), chosen['model_id'])] if chosen
                    else auto_attempts(cfg, job))
        if not attempts and not chosen:
            note = ' (no AI model on the approved list can read drawings)'
        for provider, model in attempts:
            try:
                with project_keys(own_keys):
                    result = extract_line_tags_via_vision(data, provider, '', model=model)
            except Exception as exc:  # noqa: BLE001 - no key, limit or outage: try the next way
                logger.info('Line list vision (%s) unavailable: %s', provider, exc)
                note = (f' ({model} could not read it: {type(exc).__name__})' if chosen
                        else ' (no AI check: no AI model answered)')
                continue
            if job is not None:  # AI vision costs are charged to the project's AI budget
                ai_budget.record(project=job.scope.project, user=job.requested_by, provider=provider,
                                 model=result.get('model') or '', usage=result.get('token_usage') or {},
                                 source='line-list-vision', request_id=str(job.pk),
                                 dedicated={'claude': 'anthropic'}.get(provider, provider) in own_keys)
            reader = result.get('model') or model or provider
            had_text = any('drawing text' in row['found_by'] for row in rows.values())
            for item in result.get('tags') or []:
                text = item.get('tag') if isinstance(item, dict) else str(item)
                for tag, row in parse_line_numbers(text, cfg['pattern']).items():
                    found = rows.setdefault(tag, {**row, 'pages': [], 'found_by': []})['found_by']
                    if reader not in found:
                        found.append(reader)
            if rows:
                return list(rows.values()), f'{"drawing text + " if had_text else ""}AI vision ({reader})', pages
    if rows:  # the chosen model could not read it: keep the drawing text
        return list(rows.values()), f'embedded text{note}', pages
    if cfg.get('use_ocr'):
        from apps.pid_checker_v2.services import line_tag_extractor as extractor
        found = {}
        minutes = cfg.get('ocr_max_minutes')
        if extractor._extract_via_ocr(data, found, time.monotonic() + minutes * 60 if minutes else None) is False:
            note += f' (INCOMPLETE: stopped after {minutes} minutes; run it again with a working AI model)'
        for tag in found.values():
            rows.setdefault(tag.tag, {'tag': tag.tag, 'size': tag.size, 'service': tag.service, 'sequence': tag.serial,
                                      'spec': tag.spec, 'suffix': '', 'pages': [], 'found_by': ['OCR']})
        return list(rows.values()), f'OCR{note}', pages
    return [], 'no readable text', pages


def _line_clouds(data, tags):
    """Mark each line number with the clouds it is printed in. Returns (kinds of cloud found, notes)."""
    import pymupdf
    from . import clouds
    with pymupdf.open(stream=data, filetype='pdf') as pdf:
        found = clouds.read(pdf)
        if not found or not found.kinds:
            return set(), []
        for number in range(1, len(pdf) + 1):
            sheet = found.sheet(number)
            for tag in tags:
                inside = sheet.inside(tag['tag'])
                if inside is not None:
                    clouds.mark(tag, inside, whole=sheet.vector and not sheet.has('scope'))
                    if number not in tag['pages']:
                        tag['pages'].append(number)
        return found.kinds, found.notes


def build_line_list(job):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from . import clouds, deliverables, list_check

    scope, params = job.scope, job.params or {}
    choice, present, cloud_notes = params.get('clouds') or 'all', set(), []
    cfg = config('line_list', scope)
    checked = list_check.target(scope, cfg['output_folder'], params.get('against')) if params.get('check') else None
    project = scope.project
    number = managed.BAD_NAME_CHARS.sub('-', (project.code if project else '') or scope.relative_path.split(' ')[0])
    pids = pid_files(scope, cfg, (job.params or {}).get('pids'))
    if not pids:
        raise ValueError(f'No P&ID PDFs found in "{cfg["pid_folder"]}". Upload the P&IDs there first.')
    _progress(job, total=len(pids), done=0, current='')

    lines = OrderedDict()   # tag -> {'tag', 'size', ..., 'pids': [names]}
    per_pid = []
    for index, entry in enumerate(pids, start=1):
        _progress(job, current=entry.name)
        data = managed.read_bytes(entry)
        try:
            tags, method, sheets = _extract(data, cfg, job)
            error = ''
        except Exception as exc:  # noqa: BLE001 - one unreadable drawing must not stop the others
            tags, method, sheets, error = [], 'failed', 0, f'{type(exc).__name__}: {exc}'[:300]
        if tags:
            kinds, notes = _line_clouds(data, tags)
            present |= kinds
            cloud_notes += [(entry.name, note) for note in notes]
        per_pid.append({'name': entry.name, 'path': entry.relative_path, 'version': entry.current_version.number if entry.current_version else None,
                        'lines': len(tags), 'method': method, 'sheets': sheets, 'error': error})
        for tag in tags:
            row = lines.setdefault(tag['tag'], {**tag, 'pids': [], 'where': [], 'found_by': []})
            if tag.get('clouds') and tag['clouds'] is not row.get('clouds'):  # the same line on another P&ID
                clouds.mark(row, None if tag['clouds']['unknown'] else tag['clouds']['kinds'], tag['clouds']['whole'])
            row['found_by'] = list(dict.fromkeys(row['found_by'] + tag.get('found_by', [])))
            if entry.name not in row['pids']:
                row['pids'].append(entry.name)
            if tag.get('pages'):
                row['where'].append(f"{entry.name} sh. {', '.join(str(p) for p in tag['pages'])}")
        _progress(job, done=index, current='')

    inside, outside = clouds.split(list(lines.values()), choice, present)
    if checked:
        if not lines:
            raise ValueError('No line numbers were read from the P&IDs, so the list could not be checked.')

        def as_row(row):
            return {'values': {'Line number': row['tag']}, 'where': row['where'] or row['pids'], 'low': False,
                    'in_text': len(row['found_by']) > 1, 'clouds': row.get('clouds')}
        return list_check.save(
            job, cfg['output_folder'], deliverables.LINE_LIST, 'Line List', number, checked, 'Line number', ['Line number'],
            [as_row(row) for row in inside], [as_row(row) for row in outside], per_pid, choice, present,
            [['Project', f'{project.code} {project.name}' if project else scope.relative_path],
             ['Date', timezone.localdate().strftime('%d-%b-%Y')],
             ['Prepared by', getattr(job.requested_by, 'email', '') or 'RADAI']])
    if lines and not inside:
        raise ValueError(f'None of the {len(lines)} lines read is inside a {choice} cloud, so nothing was saved.')
    revs = _revisions(scope, cfg, number)
    rev = _next_rev(revs)
    today = timezone.localdate().strftime('%d-%b-%Y')
    bold, head_fill = Font(bold=True, color='FFFFFF'), PatternFill('solid', fgColor='1F3864')
    draft = 'DRAFT – for engineering check. Generated by RADAI; nothing has been issued or entered in a register.'

    def table(sheet, headers, rows, widths):
        sheet.append(headers)
        for cell in sheet[sheet.max_row]:
            cell.font, cell.fill = bold, head_fill
            cell.alignment = Alignment(wrap_text=True, vertical='center')
        first = sheet.max_row
        for row in rows:
            sheet.append(row)
        sheet.freeze_panes = sheet.cell(row=first + 1, column=1)
        sheet.auto_filter.ref = f'A{first}:{get_column_letter(len(headers))}{max(sheet.max_row, first)}'
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width

    # Line list workbook
    book = Workbook()
    sheet = book.active
    sheet.title = 'Line List'
    cloud = ['Cloud'] if present or choice != 'all' else []

    def line_row(index, row):
        sheets = '; '.join(row['where']) if len(row['pids']) > 1 else ', '.join(w.rsplit(' sh. ', 1)[-1] for w in row['where'])
        return ([index, ', '.join(row['pids']), sheets, row['tag'], row['size'], row['service'],
                     'Legend not provided', row['sequence'], row['spec'], row['suffix'], '', '', '', '', '',
                     'Confirmed twice' if len(row['found_by']) > 1 else 'Verify',
                     'On several P&IDs' if len(row['pids']) > 1 else '', ' + '.join(row['found_by']),
                     *(clouds.label(row, choice) for _ in cloud)])
    heads = (['No.', 'P&ID', 'Sheet', 'Line number (as printed)', 'Size (in)', 'Service code', 'Service description',
                  'Sequence', 'Piping class', 'Other codes', 'From', 'To', 'Design P', 'Design T', 'Design data source',
                  'Verify', 'Remarks', 'Found by', *cloud])
    widths = [6, 30, 22, 28, 9, 10, 18, 10, 12, 11, 18, 18, 10, 10, 22, 14, 20, 28, 24]
    table(sheet, heads, [line_row(index, row) for index, row in enumerate(inside, start=1)], widths)
    if outside:
        table(book.create_sheet('Outside clouds'), heads, [line_row(index, row) for index, row in enumerate(outside, start=1)], widths)
    basis = book.create_sheet('Basis & Summary')
    for line in [
        [f'{number} Line List – Rev {rev}'], [draft], [],
        ['Project', f'{project.code} {project.name}' if project else scope.relative_path],
        ['Revision', rev], ['Date', today],
        ['Prepared by', getattr(job.requested_by, 'email', '') or 'RADAI'],
        ['Source folder', cfg['pid_folder']], ['P&IDs read', len(pids)], ['Lines found', len(lines)], *filter(None, [clouds.basis(choice, present)]), [],
        ['Rules'],
        ['AI model', ((job.params or {}).get('model') or {}).get('model_id') or 'Auto (RADAI picks)'],
        ['Line numbers are copied as printed on the drawings (spaces removed): embedded drawing text first; for outlined or scanned drawings AI vision, then OCR. Unreadable text is not guessed.'],
        ['An AI model (the one chosen in the chat, or on Auto the first available via the organization API keys) reads every drawing as well. "Confirmed twice" = found by the drawing text and the AI model; "Verify" = found by one reading only.'],
        ['Any project line-number format is recognised (size, inch mark, service code, then the class/sequence/other groups). Service descriptions need the project legend and are not filled in.'],
        ['A line that appears on several P&IDs is listed once with all P&IDs named.'],
        ['From/To, design pressure and temperature are left blank: they need the P&ID routing and the project legend, HMB or datasheets, and must be filled in by the engineer.'],
        ['Check each drawing for lines without a printed size or with an unusual format; they are not recognised.'],
    ]:
        basis.append(line)
    basis['A1'].font = Font(bold=True, size=14)
    basis['A2'].font = Font(bold=True, color='C00000')
    basis.column_dimensions['A'].width = 22
    basis.column_dimensions['B'].width = 90

    # Summary workbook: line count per P&ID + findings
    summary = Workbook()
    count = summary.active
    count.title = 'Line Count'
    table(count, ['P&ID', 'File version', 'Sheets', 'Lines found', 'Read by', 'Note'],
          [[p['name'], p['version'], p['sheets'], p['lines'], p['method'], p['error']] for p in per_pid], [40, 12, 9, 12, 26, 50])
    findings = summary.create_sheet('Findings & Actions')
    issues = []
    for p in per_pid:
        if p['error']:
            issues.append([p['name'], 'Drawing could not be read', p['error'], 'P&ID owner', 'Open'])
        elif not p['lines']:
            issues.append([p['name'], 'No line numbers recognised', 'Check whether the drawing uses a different line-number format or is a scanned image of low quality.', 'Process engineer', 'Open'])
    issues += [[name, 'Meaning of the clouds not certain', note, 'Process engineer', 'Open'] for name, note in cloud_notes]
    shared = [row for row in lines.values() if len(row['pids']) > 1]
    if shared:
        issues.append(['(several)', f'{len(shared)} lines appear on more than one P&ID', 'Confirm continuations and From/To at sheet breaks.', 'Process engineer', 'Open'])
    issues.append(['(all)', 'From/To and design conditions not filled', 'Complete from P&ID routing, legend, HMB and datasheets before issue.', 'Process engineer', 'Open'])
    table(findings, ['P&ID', 'Finding', 'Detail / action', 'Owner', 'Status'], issues, [34, 36, 70, 18, 10])

    # Save: previous revision to the archive, then the new files.
    folder = _join(scope.relative_path, cfg['output_folder'])
    archive = _join(scope.relative_path, cfg['archive_folder'])
    managed.ensure_folder(scope, folder, job.requested_by)
    archived = []
    if revs:
        managed.ensure_folder(scope, archive, job.requested_by)
        for entry in list(revs.values())[-1]:
            if not managed.get_entry(scope, _join(archive, entry.name)):
                managed.move(entry, archive, job.requested_by)
                archived.append(entry.name)
    saved = []
    for name, workbook in ((cfg['list_name'], book), (cfg['summary_name'], summary)):
        out = io.BytesIO()
        workbook.save(out)
        path = _join(folder, name.format(number=number, rev=rev))
        entry, _ = managed.put_file(scope, path, out.getvalue(), job.requested_by)
        saved.append({'id': str(entry.pk), 'name': entry.name, 'path': entry.relative_path})
    return {'revision': rev, 'lines': len(inside), 'outside': len(outside), 'clouds': sorted(present), 'pids': per_pid, 'files': saved, 'archived': archived,
            'folder': folder, 'scope': str(scope.pk)}
