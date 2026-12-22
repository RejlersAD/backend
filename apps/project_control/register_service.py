"""Engineering register: seed from the RADAI standard, import the R: workbook, update rows, and measure progress."""
import io
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .register_models import (COMPLETE, EARNED, ISSUED, OUT_OF_SCOPE, STATUS_CHOICES, EngineeringDeliverable,
                              EngineeringRegisterInfo)

STATUS_BY_LABEL = {label.casefold(): code for code, label in STATUS_CHOICES}
STATUS_BY_LABEL.update({'as built': 'as_built', 'n/a': 'na', 'na': 'na', 'not started': 'not_started', 'hold': 'on_hold',
                        'started': 'in_progress', '': 'not_started'})
STATUS_LABEL = dict(STATUS_CHOICES)
EDITABLE = ('planned_start', 'planned_finish', 'actual_issue', 'rev', 'status', 'responsible', 'remarks')
MAX_IMPORT_BYTES = 5 * 1024 * 1024
DOC_ID = re.compile(r'^[A-Z]{2,5}-\d{2,4}[A-Z]?$')


def _ids(value):
    return [part.strip() for part in re.split(r'[,;]', str(value or '')) if part.strip() and part.strip() != '-']


def _date(value):
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ('%Y-%m-%d', '%d-%b-%Y', '%d/%m/%Y', '%d-%m-%Y', '%d %b %Y'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def status_code(value):
    code = STATUS_BY_LABEL.get(str(value or '').strip().casefold())
    if code is None:
        raise ValidationError({'status': f'Unknown status "{str(value)[:30]}". Use: {", ".join(STATUS_LABEL.values())}.'})
    return code


def seed_from_standard(project, user):
    """Create the register from the company standard (159 deliverables) when the project has none yet."""
    from apps.core.ai_engineering_standard import deliverables
    if EngineeringDeliverable.objects.filter(project=project, is_deleted=False).exists():
        raise ValidationError({'detail': 'This project already has a register.'})
    with transaction.atomic():
        EngineeringDeliverable.objects.bulk_create([EngineeringDeliverable(
            project=project, doc_id=row['doc_id'], discipline=row['discipline'], title=row['title'],
            needs=row['needs'], feeds_into=row['feeds_into'], interfaces=row['interfaces'], remarks=row['remarks'],
            weight=Decimal(str(row['weight'] or 0)).quantize(Decimal('0.000001')), updated_by=user)
            for row in deliverables()])
        EngineeringRegisterInfo.objects.update_or_create(project=project, defaults={
            'source': 'standard', 'source_file': '', 'imported_at': timezone.now(), 'updated_by': user})
    return EngineeringDeliverable.objects.filter(project=project, is_deleted=False).count()


def import_workbook(project, upload, user):
    """Upsert rows from an R: 'Deliverables Register.xlsx' (Register and Project Info sheets)."""
    import openpyxl
    if upload.size > MAX_IMPORT_BYTES or not upload.name.lower().endswith('.xlsx'):
        raise ValidationError({'file': 'Upload the Deliverables Register as an .xlsx file up to 5 MB.'})
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(upload.read()), data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 - any unreadable workbook is the user's file problem
        raise ValidationError({'file': 'This file could not be read as an Excel workbook.'})
    if 'Register' not in workbook.sheetnames:
        raise ValidationError({'file': 'No "Register" sheet: use the RADAI Deliverables Register workbook.'})
    rows = list(workbook['Register'].iter_rows(values_only=True))
    head = [str(cell or '').strip().casefold() for cell in rows[0]] if rows else []
    col = {name: head.index(name) for name in head if name}
    if 'doc id' not in col:
        raise ValidationError({'file': 'The Register sheet has no "Doc ID" column.'})
    get = lambda row, name: row[col[name]] if name in col and col[name] < len(row) else None
    parsed, problems = [], []
    for number, row in enumerate(rows[1:], start=2):
        doc_id = str(get(row, 'doc id') or '').strip().upper()
        if not doc_id:
            continue
        if not DOC_ID.match(doc_id):
            problems.append(f'Row {number}: "{doc_id[:20]}" is not a Doc ID')
            continue
        try:
            status = status_code(get(row, 'status'))
        except ValidationError:
            problems.append(f'Row {number} {doc_id}: unknown status "{str(get(row, "status"))[:20]}", kept as Not Started')
            status = 'not_started'
        weight = get(row, 'weight %')
        try:
            weight = Decimal(str(weight or 0)).quantize(Decimal('0.000001'))
        except Exception:  # noqa: BLE001
            weight = Decimal(0)
        parsed.append({
            'doc_id': doc_id, 'discipline': str(get(row, 'discipline') or '').strip()[:40],
            'title': ' '.join(str(get(row, 'deliverable') or '').split())[:255],
            'needs': _ids(get(row, 'needs (predecessors)')), 'feeds_into': _ids(get(row, 'feeds into')),
            'interfaces': _ids(get(row, 'interfaces with')),
            'planned_start': _date(get(row, 'planned start')), 'planned_finish': _date(get(row, 'planned finish')),
            'actual_issue': _date(get(row, 'actual issue')), 'rev': str(get(row, 'rev') or '').strip()[:10],
            'status': status, 'responsible': str(get(row, 'responsible') or '').strip()[:160],
            'remarks': str(get(row, 'remarks') or '').strip(), 'weight': weight})
    if not parsed:
        raise ValidationError({'file': 'No deliverable rows were found on the Register sheet.'})
    info = {}
    if 'Project Info' in workbook.sheetnames:
        for row in workbook['Project Info'].iter_rows(values_only=True):
            label = str(row[0] or '').strip().casefold() if row else ''
            if label.startswith('kick-off meeting'):
                info['kom_date'] = _date(row[1])
            elif label == 'project manager' and row[1] and str(row[1]).strip().casefold() != 'enter name':
                info['project_manager'] = str(row[1]).strip()[:160]
    notice = ''
    if info.get('project_manager'):
        # Same rule as the page: only an eligible RADAI user is recorded; otherwise the current name stays.
        from .register_managers import MANAGER_POSITIONS, manager_options, match_manager
        named = info.pop('project_manager')
        current = EngineeringRegisterInfo.objects.filter(project=project).values_list('project_manager', flat=True).first()
        person = match_manager(named, manager_options(project, user))
        if person:
            info['project_manager'] = person['label']
        elif named != current:
            notice = (f'The workbook names "{named}" as Project Manager, but no single active RADAI user with the position '
                      f'{" or ".join(MANAGER_POSITIONS)} matches, so the Project Manager was not changed.')
    with transaction.atomic():
        existing = {row.doc_id: row for row in EngineeringDeliverable.objects.select_for_update()
                    .filter(project=project, is_deleted=False)}
        created = updated = 0
        for data in parsed:
            row = existing.get(data['doc_id'])
            if row is None:
                EngineeringDeliverable.objects.create(project=project, updated_by=user, **data)
                created += 1
            else:
                for field, value in data.items():
                    setattr(row, field, value)
                row.updated_by = user
                row.save()
                updated += 1
        EngineeringRegisterInfo.objects.update_or_create(project=project, defaults={
            **info, 'source': 'import', 'source_file': upload.name[:255], 'imported_at': timezone.now(), 'updated_by': user})
    return {'created': created, 'updated': updated, 'problems': problems[:50], 'project_manager_notice': notice}


def update_row(project, doc_id, data, user):
    row = EngineeringDeliverable.objects.filter(project=project, doc_id=doc_id, is_deleted=False).first()
    if not row:
        raise ValidationError({'doc_id': 'No such deliverable in this register.'})
    changes = {}
    for field in EDITABLE:
        if field not in data:
            continue
        value = data[field]
        if field == 'status':
            value = status_code(STATUS_LABEL.get(value, value))
        elif field in ('planned_start', 'planned_finish', 'actual_issue'):
            value = _date(value) if value not in (None, '') else None
            if data[field] not in (None, '') and value is None:
                raise ValidationError({field: 'Use a date like 2026-12-31.'})
        else:
            value = str(value or '').strip()[:160 if field == 'responsible' else (10 if field == 'rev' else 2000)]
        if getattr(row, field) != value:
            changes[field] = (str(getattr(row, field) or ''), str(value or ''))
            setattr(row, field, value)
    if row.planned_start and row.planned_finish and row.planned_finish < row.planned_start:
        raise ValidationError({'planned_finish': 'Planned finish is before planned start.'})
    if changes:
        row.updated_by = user
        row.save()
    return row, changes


def update_info(project, data, user):
    """Save the KOM date and Project Manager; returns the Project Manager change for the audit log, or None.

    The Project Manager is chosen by `project_manager_id` (null clears it). A name typed before this rule stays as it
    is, and may be sent back unchanged, but no new free text is accepted.
    """
    from .register_managers import chosen_manager
    info = EngineeringRegisterInfo.objects.filter(project=project).first() or EngineeringRegisterInfo(project=project)
    before, person = info.project_manager, None
    if 'project_manager_id' in data:
        if data['project_manager_id'] in (None, ''):
            info.project_manager = ''
        else:
            person = chosen_manager(project, user, data['project_manager_id'])
            info.project_manager = person['label']
    elif 'project_manager' in data:
        text = str(data['project_manager'] or '').strip()
        if text and text != before:
            raise ValidationError({'project_manager': 'Choose the Project Manager from the list of RADAI users. '
                                                      'Refresh the page if you do not see the list.'})
        info.project_manager = text
    if 'kom_date' in data:
        info.kom_date = _date(data['kom_date']) if data['kom_date'] else None
    info.updated_by = user
    info.save()
    if info.project_manager == before:
        return None
    return {'from': before, 'to': info.project_manager, 'user_id': person['user_id'] if person else None}


def row_payload(row, today, by_id):
    blocking = [need for need in row.needs if need in by_id and by_id[need].status not in ISSUED + OUT_OF_SCOPE]
    open_row = row.status not in COMPLETE + OUT_OF_SCOPE
    not_issued = row.status not in ISSUED + OUT_OF_SCOPE   # late = not issued (IFR or later) by its planned finish
    return {'doc_id': row.doc_id, 'discipline': row.discipline, 'title': row.title, 'needs': row.needs,
            'feeds_into': row.feeds_into, 'interfaces': row.interfaces,
            'planned_start': row.planned_start.isoformat() if row.planned_start else None,
            'planned_finish': row.planned_finish.isoformat() if row.planned_finish else None,
            'actual_issue': row.actual_issue.isoformat() if row.actual_issue else None,
            'rev': row.rev, 'status': row.status, 'status_label': STATUS_LABEL.get(row.status, row.status),
            'responsible': row.responsible, 'remarks': row.remarks, 'weight': float(row.weight),
            'earned': EARNED.get(row.status, 0),
            'late': bool(not_issued and row.planned_finish and row.planned_finish < today),
            # A hold is work that should be under way (started, marked on hold, or past its planned start) while a
            # predecessor (Needs) is not issued yet; future, not-started rows are simply waiting their turn.
            'on_hold': bool(open_row and blocking and (row.status in ('in_progress', 'on_hold')
                                                      or (row.status == 'not_started' and row.planned_start
                                                          and row.planned_start <= today))),
            'blocked_by': blocking}


def team_project_managers(project):
    """People marked Project Manager on the project's team. They decide who uses RADAI Intelligence on it."""
    rows = (project.memberships.filter(role='project_manager', is_active=True, user__is_active=True)
            .select_related('user').order_by('joined_at'))
    return [{'user_id': row.user_id, 'name': (row.user.get_full_name() or '').strip() or row.user.email,
             'email': row.user.email} for row in rows]


def register_summary(project, today=None):
    """Rows plus the workbook's progress figures (planned, actual, SPI) per project and per discipline."""
    today = today or timezone.localdate()
    rows = list(EngineeringDeliverable.objects.filter(project=project, is_deleted=False).order_by('doc_id'))
    by_id = {row.doc_id: row for row in rows}
    payload = [row_payload(row, today, by_id) for row in rows]
    in_scope = [item for item in payload if item['status'] not in OUT_OF_SCOPE]

    def measure(items):
        total = sum(item['weight'] for item in items)
        if not total:
            return {'planned': None, 'actual': None, 'spi': None}
        planned = sum(item['weight'] for item in items if item['planned_finish'] and item['planned_finish'] <= today.isoformat()) / total
        actual = sum(item['weight'] * item['earned'] for item in items) / total
        return {'planned': round(planned * 100, 1), 'actual': round(actual * 100, 1),
                'spi': round(actual / planned, 2) if planned else None}

    disciplines = {}
    for item in in_scope:
        disciplines.setdefault(item['discipline'], []).append(item)
    counts = {}
    for item in payload:
        counts[item['status']] = counts.get(item['status'], 0) + 1
    soon = (today + timedelta(days=14)).isoformat()
    info = EngineeringRegisterInfo.objects.filter(project=project).first()
    managers = team_project_managers(project)
    return {
        'rows': payload,
        'summary': {
            **measure(in_scope), 'total': len(payload), 'in_scope': len(in_scope), 'counts': counts,
            'issued': sum(1 for item in in_scope if item['status'] in ISSUED),
            'complete': sum(1 for item in in_scope if item['status'] in COMPLETE),
            'late': sum(1 for item in in_scope if item['late']), 'holds': sum(1 for item in in_scope if item['on_hold']),
            'due_soon': sum(1 for item in in_scope if item['status'] not in ISSUED and item['planned_finish']
                            and today.isoformat() <= item['planned_finish'] <= soon),
            'dated': sum(1 for item in in_scope if item['planned_finish']),
            'disciplines': [{'discipline': name, 'count': len(items), **measure(items),
                             'late': sum(1 for item in items if item['late'])}
                            for name, items in sorted(disciplines.items())],
        },
        'info': {'kom_date': info.kom_date.isoformat() if info and info.kom_date else None,
                 'project_manager': ', '.join(person['name'] for person in managers)
                 or (info.project_manager if info else ''),
                 # From the project team (Project Control). When set, the typed name above is not used.
                 'team_project_managers': managers,
                 'typed_project_manager': info.project_manager if info else '',
                 'source': info.source if info else '',
                 'source_file': info.source_file if info else '',
                 'imported_at': info.imported_at.isoformat() if info and info.imported_at else None},
        'statuses': [{'value': code, 'label': label} for code, label in STATUS_CHOICES],
        'as_of': today.isoformat(),
    }


def register_text(project, limit=12):
    """Compact live-register facts for the chat context (late and held deliverables first)."""
    data = attach_server_files(register_summary(project), project)
    if not data['rows']:
        return ''
    s = data['summary']
    lines = [f"ENGINEERING REGISTER (live, as of {data['as_of']}): {s['in_scope']} deliverables in scope, "
             f"{s['issued']} issued, {s['complete']} complete; planned {s['planned']}%, actual {s['actual']}%, "
             f"SPI {s['spi']}; {s['late']} late, {s['holds']} on hold (Needs not issued), {s['due_soon']} due in 14 days."]
    if data['info']['kom_date']:
        lines.append(f"KOM date {data['info']['kom_date']}; PM {data['info']['project_manager'] or 'not set'}.")
    for item in s['disciplines']:
        lines.append(f"  {item['discipline']}: {item['count']} deliverables, actual {item['actual']}% vs planned {item['planned']}%"
                     + (f", {item['late']} late" if item['late'] else ''))
    if data.get('server'):
        lines.append(f"R: folder {data['server']['folder']} (last scan {data['server']['last_scan'] or 'never'}): "
                     f"{data['server']['files']} files, {data['server']['findings']} register/file mismatches.")
        for r in [r for r in data['rows'] if r.get('file_findings')][:limit]:
            lines.append(f"[{r['doc_id']}] R: {'; '.join(r['file_findings'])}")
    flagged = [r for r in data['rows'] if r['late'] or r['on_hold']][:limit]
    for r in flagged:
        why = []
        if r['late']:
            why.append(f"late (planned finish {r['planned_finish']})")
        if r['on_hold']:
            why.append(f"waiting for {', '.join(r['blocked_by'])}")
        lines.append(f"[{r['doc_id']}] {r['title']} - {r['status_label']} Rev {r['rev'] or '-'}, "
                     f"{r['responsible'] or 'no owner'}: {'; '.join(why)}")
    return '\n'.join(lines)


# ---------------------------------------------------------------- R: drive (file server replica) cross-check
ISSUED_NAME = re.compile(r'^(?P<no>.+?)-(?P<doc>[A-Z]{2,5}-\d{2,4}[A-Z]?)-(?P<rev>[A-Z0-9]{1,3})(?:_w\d+)?_', re.IGNORECASE)


def server_files(project):
    """The project's R: folder as catalogued by the file server replica, grouped by Doc ID.

    Working files are those under '5. Engineering/5.x <Discipline>/<Doc ID> <Title>/'; issued files are those in
    '8. Deliverables & Transmittals/' named '<Project No>-<Doc ID>-<Rev>_<Title>'. Only scopes whose folder access an
    administrator has confirmed are used; returns None when the project has no such R: folder.
    """
    try:
        from apps.file_replica.models import ReplicaEntry, ReplicaScope
    except Exception:  # noqa: BLE001 - the replica app is optional
        return None
    scope = (ReplicaScope.objects.filter(project=project, access_enabled=True).select_related('source')
             .order_by('relative_path').first())
    if not scope:
        return None
    per_doc = {}
    entries = (ReplicaEntry.objects.filter(scope=scope, is_directory=False).exclude(status='missing')
               .only('relative_path', 'name', 'modified_at'))
    for entry in entries:
        parts = entry.relative_path.split('/')
        if len(parts) >= 5 and parts[1] == '5. Engineering':
            doc_id = parts[3].split(' ')[0].upper()
            bucket = per_doc.setdefault(doc_id, {'working': [], 'issued': []})
            # Files in Check\ (working saves) are allowed any name; only the deliverable folder's own files count.
            bucket['working'].append({'name': entry.name, 'path': entry.relative_path, 'in_check': 'Check' in parts[4:-1],
                                      'modified_at': entry.modified_at})
        elif len(parts) >= 3 and parts[1] == '8. Deliverables & Transmittals':
            match = ISSUED_NAME.match(entry.name)
            if match:
                per_doc.setdefault(match['doc'].upper(), {'working': [], 'issued': []})['issued'].append(
                    {'name': entry.name, 'path': entry.relative_path, 'rev': match['rev'].upper(), 'modified_at': entry.modified_at})
    return {'scope_id': str(scope.pk), 'folder': scope.relative_path, 'source': scope.source.name,
            'last_scan': scope.source.last_success_at, 'per_doc': per_doc}


def file_findings(row, files, code):
    """Where the register row and its R: files disagree (instruction.md 4.4, 4.9 and 10)."""
    findings = []
    working = [f for f in files.get('working', []) if not f['in_check']]
    issued_revs = sorted({f['rev'] for f in files.get('issued', [])})
    if working and row['status'] == 'not_started':
        findings.append(f"Work started on R: ({len(working)} file{'s' if len(working) != 1 else ''}) but the register says Not Started")
    if issued_revs and row['status'] not in ISSUED:
        findings.append(f"Issued on R: (Rev {', '.join(issued_revs)}) but the register says {row['status_label']}")
    elif issued_revs and row['rev'] and row['rev'].upper() not in issued_revs:
        findings.append(f"Register Rev {row['rev']} but issued file(s) on R: are Rev {', '.join(issued_revs)}")
    if row['status'] in ISSUED and not issued_revs:
        findings.append(f"Register says {row['status_label']} but no issued file in 8. Deliverables & Transmittals")
    prefix = f"{code}-{row['doc_id']}-".casefold() if code else ''
    misnamed = [f['name'] for f in working if prefix and not f['name'].casefold().startswith(prefix)]
    if misnamed:
        findings.append(f"{len(misnamed)} file{'s' if len(misnamed) != 1 else ''} not named {code}-{row['doc_id']}-<Rev>_<Title>: "
                        + ', '.join(misnamed[:3]))
    return findings


def attach_server_files(data, project):
    """Add each row's R: files and findings, and an R: summary, to a register_summary() result."""
    server = server_files(project)
    if server is None:
        data['server'] = None
        return data
    code = str(project.code or '').strip()
    total_findings = 0
    for row in data['rows']:
        files = server['per_doc'].get(row['doc_id'], {'working': [], 'issued': []})
        latest = max((f['modified_at'] for f in files['working'] + files['issued'] if f['modified_at']), default=None)
        row['files'] = {'working': len([f for f in files['working'] if not f['in_check']]),
                        'issued': [f['name'] for f in files['issued']],
                        'latest': latest.isoformat() if latest else None,
                        'names': [f['name'] for f in files['working'] if not f['in_check']][:5]}
        row['file_findings'] = file_findings(row, files, code)
        total_findings += len(row['file_findings'])
    unknown = sorted(doc for doc in server['per_doc'] if doc not in {row['doc_id'] for row in data['rows']})
    data['server'] = {'folder': server['folder'], 'source': server['source'],
                      'last_scan': server['last_scan'].isoformat() if server['last_scan'] else None,
                      'files': sum(len(v['working']) + len(v['issued']) for v in server['per_doc'].values()),
                      'findings': total_findings, 'rows_with_findings': sum(1 for r in data['rows'] if r['file_findings']),
                      'unregistered_doc_ids': unknown[:20]}
    return data
