"""Enterprise project link: what an AI project can read from the RADAI project it is linked to.

One permission-checked snapshot feeds four features:
- the Project pulse card (schedule, cost, changes, procurement, documents, with health flags),
- live project context in chat (the same facts, cited as records),
- one-click report skills (status report, change impact, kick-off brief),
- smart setup (the project's team to invite and its documents to add as knowledge; owner only).

The link never grants access. Every section is built only when the person asking can access the
enterprise project AND has read access to the module that owns the records.
"""
import logging
from datetime import date

from django.utils import timezone

logger = logging.getLogger(__name__)

LIST_LIMIT = 5
OPEN_PO = ('draft', 'sent', 'acknowledged', 'in_progress', 'partially_received')
OPEN_PR = ('draft', 'submitted', 'in_review', 'approved')
OPEN_TASK = ('todo', 'in_progress', 'review', 'blocked')
OPEN_CHANGE = ('detected', 'reviewed')
SEVERITY_ORDER = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}


def _model(label):
    from django.apps import apps
    return apps.get_model(label)


def _allowed(user, module):
    from apps.rbac.action_policy import module_action_allowed
    try:
        return module_action_allowed(user, module, 'read')
    except Exception:  # noqa: BLE001 - a broken grant lookup must fail closed
        return False


def linked_project(user, workspace):
    """The linked enterprise project if this person may see it, else None."""
    from apps.planning_intelligence.access import can_access_enterprise_project
    project = getattr(workspace, 'enterprise_project', None) if workspace else None
    if not project or project.is_deleted:
        return None
    if not can_access_enterprise_project(user, project) or not _allowed(user, 'project_control'):
        return None
    return project


def project_access(user, workspace):
    """What this person can open in the linked enterprise project, and what is missing (None when not linked).

    Project Files follow the enterprise project's team: team members use its managed folder (read and upload) by
    default (file_replica team access); people reaching it through a folder grant only also need File Storage read
    access in Roles & Access. The engineering register needs the team AND Project Control read access.
    """
    project = getattr(workspace, 'enterprise_project', None) if workspace and workspace.enterprise_project_id else None
    if not project or project.is_deleted:
        return None
    from apps.planning_intelligence.access import can_access_enterprise_project
    from .ai_project_files import project_scope_for
    role = project.memberships.filter(user=user, is_active=True).values_list('role', flat=True).first()
    if project.owner_id == user.pk:
        role = 'owner'
    on_team = can_access_enterprise_project(user, project)
    control = _allowed(user, 'project_control')
    from apps.file_replica.permissions import team_access_enabled
    storage = _allowed(user, 'file_storage') or (on_team and team_access_enabled())
    folder = bool(project_scope_for(user, workspace))
    missing = (([] if on_team or folder else ['team']) + ([] if storage or not (on_team or folder) else ['file_storage'])
               + ([] if control else ['project_control']))
    return {'project_code': project.code, 'project_name': project.name, 'team_role': role,
            'files': folder and storage, 'register': on_team and control, 'missing': missing}


def can_manage_team(user, workspace):
    """True when this person may add people to the linked enterprise project's team (same rule as the project page)."""
    project = getattr(workspace, 'enterprise_project', None) if workspace and workspace.enterprise_project_id else None
    if not project or project.is_deleted:
        return False
    from rest_framework.exceptions import PermissionDenied
    from .project_assignment_policy import require_assignment_manager
    try:
        require_assignment_manager(user, project)
    except PermissionDenied:
        return False
    return True


def _money(value):
    return None if value is None else float(value)


def _day(value):
    return value.isoformat() if value else None


def _section(builder, *args):
    try:
        return builder(*args)
    except Exception as exc:  # noqa: BLE001 - one missing module must not hide the rest
        logger.warning('RADAI project link: %s unavailable (%s)', builder.__name__, type(exc).__name__)
        return None


def _overview(project, today):
    budget, spent = _money(project.budget), _money(project.spent)
    days_left = (project.end_date - today).days if project.end_date else None
    return {
        'id': project.pk, 'name': ' '.join((project.name or '').split()), 'code': project.code, 'status': project.status,
        'progress': project.progress, 'start_date': _day(project.start_date), 'end_date': _day(project.end_date),
        'days_left': days_left, 'budget': budget, 'spent': spent, 'contract_value': _money(project.contract_value),
        'currency': project.currency or '', 'client': project.client_name or '', 'location': project.location or '',
        'budget_used_percent': round(spent * 100 / budget, 1) if budget and spent is not None else None,
    }


def _schedule(project, today):
    from apps.core.project_models import ProjectMilestone, ProjectTask
    milestones = ProjectMilestone.objects.filter(project=project, is_deleted=False, is_completed=False)
    overdue_ms = milestones.filter(target_date__lt=today).order_by('target_date')
    upcoming_ms = milestones.filter(target_date__gte=today).order_by('target_date')
    tasks = ProjectTask.objects.filter(project=project, is_deleted=False, status__in=OPEN_TASK)
    overdue_tasks = tasks.filter(due_date__lt=today).order_by('due_date')
    row = lambda m: {'name': m.name, 'date': _day(m.target_date)}
    return {
        'overdue_milestones': [row(m) for m in overdue_ms[:LIST_LIMIT]], 'overdue_milestone_count': overdue_ms.count(),
        'upcoming_milestones': [row(m) for m in upcoming_ms[:LIST_LIMIT]],
        'open_tasks': tasks.count(), 'blocked_tasks': tasks.filter(status='blocked').count(),
        'overdue_tasks': [{'name': t.title, 'date': _day(t.due_date), 'status': t.status} for t in overdue_tasks[:LIST_LIMIT]],
        'overdue_task_count': overdue_tasks.count(),
    }


def _cost(project):
    CostSnapshot = _model('project_control.CostSnapshot')
    latest = CostSnapshot.objects.filter(project=project, is_deleted=False).order_by('-period_end').first()
    if not latest:
        return None
    return {'period_end': _day(latest.period_end), 'cpi': latest.cpi, 'spi': latest.spi,
            'eac': _money(latest.eac), 'actual_cost': _money(latest.actual_cost), 'earned_value': _money(latest.earned_value)}


def _changes(project):
    ChangeEvent = _model('project_control.ChangeEvent')
    rows = list(ChangeEvent.objects.filter(project=project, is_deleted=False, status__in=OPEN_CHANGE)
                .order_by('-detected_at')[:50])
    rows.sort(key=lambda c: SEVERITY_ORDER.get(str(c.severity).lower(), 9))
    return {'open_count': len(rows),
            'items': [{'name': c.summary, 'severity': c.severity, 'status': c.status,
                       'amount': _money(c.delta_amount), 'currency': c.delta_currency or '',
                       'date': _day(c.detected_at.date() if c.detected_at else None)} for c in rows[:LIST_LIMIT]]}


def _orders(project):
    PurchaseOrder = _model('procurement.PurchaseOrder')
    open_rows = PurchaseOrder.objects.filter(enterprise_project=project, status__in=OPEN_PO).order_by('-created_at')
    total = {}
    for po in open_rows:
        total[po.currency or ''] = total.get(po.currency or '', 0) + float(po.total_amount or 0)
    return {'open_count': open_rows.count(), 'open_value': [{'currency': k, 'amount': round(v, 2)} for k, v in total.items()],
            'items': [{'id': str(po.pk), 'name': f'{po.po_number} {po.title or ""}'.strip(), 'status': po.status,
                       'amount': _money(po.total_amount), 'currency': po.currency or '',
                       'url': f'/procurement/orders/{po.pk}'} for po in open_rows[:LIST_LIMIT]]}


def _requisitions(project):
    PurchaseRequisition = _model('procurement.PurchaseRequisition')
    rows = PurchaseRequisition.objects.filter(enterprise_project=project, status__in=OPEN_PR).order_by('-created_at')
    return {'open_count': rows.count(),
            'items': [{'id': str(pr.pk), 'name': f'{pr.pr_number} {pr.title or ""}'.strip(), 'status': pr.status,
                       'amount': _money(pr.total_price), 'currency': pr.currency or '',
                       'url': f'/procurement/requisitions/{pr.pk}'} for pr in rows[:LIST_LIMIT]]}


def _documents(project):
    ProjectDocument = _model('project_control.ProjectDocument')
    rows = ProjectDocument.objects.filter(project=project, is_deleted=False).order_by('-created_at')
    return {'count': rows.count(),
            'items': [{'id': str(d.pk), 'name': d.title or d.original_filename, 'kind': d.kind} for d in rows[:LIST_LIMIT]]}


def _register(project):
    """The live engineering register (Phase 2) in short: progress, SPI, late and held deliverables."""
    from apps.project_control.register_service import attach_server_files, register_summary
    data = attach_server_files(register_summary(project), project)
    if not data['rows']:
        return None
    s = data['summary']
    flagged = [r for r in data['rows'] if r['late'] or r['on_hold']]
    return {**{key: s[key] for key in ('planned', 'actual', 'spi', 'in_scope', 'issued', 'complete', 'late', 'holds',
                                       'due_soon', 'dated')},
            'kom_date': data['info']['kom_date'],
            'server': data.get('server'),
            'file_findings': [{'doc_id': r['doc_id'], 'findings': r['file_findings']} for r in data['rows'] if r.get('file_findings')][:8],
            'disciplines': s['disciplines'],
            'flagged': [{'doc_id': r['doc_id'], 'name': r['title'], 'status': r['status_label'], 'rev': r['rev'],
                         'responsible': r['responsible'], 'planned_finish': r['planned_finish'], 'late': r['late'],
                         'blocked_by': r['blocked_by']} for r in flagged[:8]]}


def _health(snapshot):
    """Traffic-light flags people can read at a glance: (state, reason)."""
    flags = {}
    overview, schedule, cost = snapshot.get('overview') or {}, snapshot.get('schedule'), snapshot.get('cost')
    late = overview.get('days_left') is not None and overview['days_left'] < 0 and (overview.get('progress') or 0) < 100
    overdue = (schedule or {}).get('overdue_milestone_count', 0) + (schedule or {}).get('overdue_task_count', 0)
    spi = (cost or {}).get('spi')
    if overview.get('status') in ('completed', 'cancelled'):
        flags['schedule'] = ('green', str(overview['status']).capitalize())
    elif late:
        flags['schedule'] = ('red', f"Past its end date with {overview.get('progress') or 0}% progress")
    elif overdue or (spi is not None and spi < 0.9):
        flags['schedule'] = ('amber', f'{overdue} overdue item(s)' if overdue else f'SPI {spi:.2f}')
    elif schedule or overview.get('end_date'):
        flags['schedule'] = ('green', 'On track')
    used, cpi = overview.get('budget_used_percent'), (cost or {}).get('cpi')
    if (used is not None and used > 100) or (cpi is not None and cpi < 0.9):
        flags['cost'] = ('red', f'{used}% of budget spent' if used is not None and used > 100 else f'CPI {cpi:.2f}')
    elif (used is not None and used > 90) or (cpi is not None and cpi < 1):
        flags['cost'] = ('amber', f'{used}% of budget spent' if used is not None else f'CPI {cpi:.2f}')
    elif used is not None or cpi is not None:
        flags['cost'] = ('green', 'Within budget')
    register = snapshot.get('register')
    if register and register.get('spi') is not None:
        spi_e = register['spi']
        state = 'red' if spi_e < 0.9 else ('amber' if spi_e < 0.95 or register['late'] else 'green')
        flags['engineering'] = (state, f"SPI {spi_e:.2f}, {register['late']} late, {register['holds']} on hold")
    elif register:
        flags['engineering'] = ('amber', 'Register has no planned dates yet')
    changes = (snapshot.get('changes') or {}).get('open_count')
    if changes:
        flags['changes'] = ('amber', f'{changes} open change event(s)')
    return {key: {'state': state, 'reason': reason} for key, (state, reason) in flags.items()}


def project_snapshot(user, project):
    """Everything this person may see about the linked project, grouped by section."""
    today = timezone.localdate() if timezone.is_aware(timezone.now()) else date.today()
    snapshot = {'overview': _overview(project, today), 'as_of': today.isoformat()}
    snapshot['schedule'] = _section(_schedule, project, today)
    snapshot['cost'] = _section(_cost, project)
    snapshot['changes'] = _section(_changes, project)
    snapshot['documents'] = _section(_documents, project)
    snapshot['register'] = _section(_register, project)
    if _allowed(user, 'procurement') or _allowed(user, 'procurement_orders'):
        snapshot['orders'] = _section(_orders, project)
    if _allowed(user, 'procurement') or _allowed(user, 'procurement_requisitions'):
        snapshot['requisitions'] = _section(_requisitions, project)
    snapshot['health'] = _health(snapshot)
    return snapshot


def snapshot_text(snapshot):
    """Compact, plain-text version for the chat context (records numbered so answers can cite them)."""
    o = snapshot['overview']
    money = lambda v, c: f"{v:,.0f} {c}".strip() if v is not None else 'n/a'
    lines = [f"LINKED RADAI PROJECT (live records as of {snapshot['as_of']}; read-only):",
             f"[P1] {o['name']} ({o['code'] or 'no code'}), status {o['status']}, progress {o['progress']}%, "
             f"{o['start_date'] or '?'} to {o['end_date'] or '?'}"
             + (f" ({o['days_left']} days left)" if o['days_left'] is not None else '')
             + f", client {o['client'] or 'n/a'}, budget {money(o['budget'], o['currency'])}, spent {money(o['spent'], o['currency'])}"
             + (f" ({o['budget_used_percent']}% used)" if o['budget_used_percent'] is not None else '') + '.']
    for key, value in (snapshot.get('health') or {}).items():
        lines.append(f"Health {key}: {value['state']} - {value['reason']}.")
    ref = 1
    def add(prefix, title, items, fmt):
        nonlocal ref
        if not items:
            return
        if title:
            lines.append(title)
        for item in items:
            ref += 1
            lines.append(f"[{prefix}{ref}] {fmt(item)}")
    schedule = snapshot.get('schedule') or {}
    if schedule:
        lines.append(f"Schedule: {schedule['open_tasks']} open tasks ({schedule['blocked_tasks']} blocked), "
                     f"{schedule['overdue_task_count']} overdue tasks, {schedule['overdue_milestone_count']} overdue milestones.")
        add('M', 'Overdue milestones:', schedule['overdue_milestones'], lambda m: f"{m['name']} due {m['date']}")
        add('M', 'Next milestones:', schedule['upcoming_milestones'], lambda m: f"{m['name']} due {m['date']}")
        add('T', 'Overdue tasks:', schedule['overdue_tasks'], lambda t: f"{t['name']} due {t['date']} ({t['status']})")
    cost = snapshot.get('cost')
    if cost:
        lines.append(f"Earned value ({cost['period_end']}): CPI {cost['cpi']}, SPI {cost['spi']}, EAC {cost['eac']}.")
    changes = snapshot.get('changes') or {}
    if changes:
        lines.append(f"Open change events: {changes['open_count']}.")
        add('C', 'Change events:', changes['items'],
            lambda c: f"{c['name']} - severity {c['severity']}, {c['status']}, {money(c['amount'], c['currency'])}")
    for key, title in (('orders', 'Open purchase orders'), ('requisitions', 'Open purchase requisitions')):
        block = snapshot.get(key)
        if block:
            lines.append(f"{title}: {block['open_count']}.")
            add('R', None, block['items'], lambda r: f"{r['name']} - {r['status']}, {money(r['amount'], r['currency'])}")
    register = snapshot.get('register')
    if register:
        lines.append(f"Engineering register: {register['in_scope']} deliverables in scope, {register['issued']} issued, "
                     f"planned {register['planned']}%, actual {register['actual']}%, SPI {register['spi']}, "
                     f"{register['late']} late, {register['holds']} on hold, {register['due_soon']} due in 14 days"
                     + (f", KOM {register['kom_date']}" if register['kom_date'] else '') + '.')
        for d in register['disciplines']:
            lines.append(f"  {d['discipline']}: actual {d['actual']}% vs planned {d['planned']}%" + (f", {d['late']} late" if d['late'] else ''))
        if register.get('server'):
            lines.append(f"R: folder {register['server']['folder']}: {register['server']['files']} files, "
                         f"{register['server']['findings']} register/file mismatches.")
            add('F', 'Register vs R: files:', register['file_findings'], lambda r: f"{r['doc_id']}: {'; '.join(r['findings'])}")
        add('E', 'Late or held deliverables:', register['flagged'],
            lambda r: f"{r['doc_id']} {r['name']} - {r['status']} Rev {r['rev'] or '-'}, {r['responsible'] or 'no owner'}"
            + (f", late (planned finish {r['planned_finish']})" if r['late'] else '')
            + (f", waiting for {', '.join(r['blocked_by'])}" if r['blocked_by'] else ''))
    docs = snapshot.get('documents') or {}
    if docs:
        add('D', f"Project documents ({docs['count']}):", docs['items'], lambda d: f"{d['name']} ({d['kind']})")
    for key in ('orders', 'requisitions'):
        if key not in snapshot:
            lines.append(f"({key.title()} are not shown: this person has no read access to procurement.)")
    return '\n'.join(lines)


def setup_suggestions(workspace, project):
    """Owner-only: the project's team not yet in the AI project, and its documents not yet added as knowledge."""
    from apps.core.ai_workspace_models import AIWorkspaceDocument, AIWorkspaceMember
    from apps.core.project_models import ProjectMember
    present = set(AIWorkspaceMember.objects.filter(workspace=workspace).values_list('user_id', flat=True))
    present.add(workspace.owner_id)
    people = []
    for member in (ProjectMember.objects.filter(project=project, is_active=True, user__is_active=True)
                   .select_related('user').order_by('role', 'user__email')):
        if member.user_id in present:
            continue
        people.append({'user_id': member.user_id, 'email': member.user.email, 'role': member.role,
                       'name': (member.user.get_full_name() or member.user.email).strip()})
    documents = []
    try:
        ProjectDocument = _model('project_control.ProjectDocument')
        known = set(AIWorkspaceDocument.objects.filter(workspace=workspace, archived_at__isnull=True)
                    .values_list('name', flat=True))
        for doc in ProjectDocument.objects.filter(project=project, is_deleted=False).exclude(file='').order_by('-created_at')[:20]:
            name = doc.original_filename or doc.title
            if name and name not in known:
                documents.append({'id': str(doc.pk), 'name': name, 'kind': doc.kind, 'size': doc.size_bytes})
    except Exception as exc:  # noqa: BLE001
        logger.warning('RADAI project link: documents unavailable (%s)', type(exc).__name__)
    return {'people': people[:20], 'documents': documents}
