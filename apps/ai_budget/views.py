"""AI budgets and project-dedicated API keys (mounted at /api/v1/ai-budgets/)."""
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, Max, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.project_models import Project
from . import services
from .models import AIBudgetChange, AISpend, ProjectAIBudget, ProjectProviderKey
from .extra import open_requests, request_data
from .permissions import can_manage_budgets, can_view_project_budget, is_platform_admin, require_budget_manager

MAX_BUDGET_USD = Decimal('10000000')
FORECAST_FROM_DAY = 4  # earlier in the month there is too little use to estimate the month end from


class Conflict(APIException):
    status_code = 409
    default_detail = 'Someone else changed this budget. Reload and try again.'


def amount(data, field):
    value = data.get(field)
    if value in (None, ''):
        return None
    try:
        parsed = Decimal(str(value)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        raise ValidationError({field: 'Enter an amount in US dollars, e.g. 250 or 99.50.'})
    if parsed < 0 or parsed > MAX_BUDGET_USD:
        raise ValidationError({field: 'Enter an amount between 0 and 10,000,000.'})
    return parsed


def snapshot(budget):
    if not budget:
        return {}
    return {'total_usd': str(budget.total_usd) if budget.total_usd is not None else None,
            'monthly_usd': str(budget.monthly_usd) if budget.monthly_usd is not None else None,
            'enabled': budget.enabled, 'notes': budget.notes}


def check_revision(data, budget):
    expected = data.get('expected_revision')
    if expected is not None and int(expected) != (budget.revision if budget else 0):
        raise Conflict()


def _spend_rows(project, limit=25):
    return [{'at': row.created_at, 'source': row.source, 'provider': row.provider, 'model': row.model,
             'user': row.user.email if row.user else '', 'cost_usd': str(row.cost_usd.quantize(Decimal('0.0001'))),
             'tokens': row.tokens_input + row.tokens_output, 'dedicated_key': row.dedicated_key}
            for row in AISpend.objects.filter(project=project).select_related('user')[:limit]]


def _month_breakdown(project):
    """Who and what this month's AI spend of a project went to."""
    rows = AISpend.objects.filter(project=project, created_at__gte=services.month_start())
    return {name: [{'name': row[field] or '', 'calls': row['calls'], 'cost_usd': str(row['cost'].quantize(Decimal('0.01')))}
                   for row in rows.order_by().values(field).annotate(cost=Sum('cost_usd'), calls=Count('id')).order_by('-cost')[:8]]
            for name, field in (('people', 'user__email'), ('features', 'source'), ('models', 'model'))}


def ai_projects():
    """Live RADAI Intelligence projects, by the enterprise project they are linked to (None = not linked)."""
    from apps.core.ai_workspace_models import AIWorkspace
    linked = {}
    for row in AIWorkspace.objects.filter(archived_at__isnull=True).select_related('owner', 'enterprise_project').order_by('name'):
        project = row.enterprise_project
        key = project.pk if project and not project.is_deleted else None
        linked.setdefault(key, []).append({'id': row.pk, 'name': row.name, 'created_at': row.created_at,
                                           'owner': row.owner.get_full_name() or row.owner.email})
    return linked


def _forecast(month_usd):
    """This month's spend if use goes on at the same pace; None in the first days."""
    now, start = timezone.localtime(), services.month_start()
    if now.day < FORECAST_FROM_DAY:
        return None
    following = (start + timezone.timedelta(days=32)).replace(day=1)
    return str((Decimal(month_usd) * Decimal((following - start) / (now - start))).quantize(Decimal('0.01')))


class MyAccessView(APIView):
    """What this person may do: drives the AI API Keys page tabs."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'manage_budgets': can_manage_budgets(request.user),
                         'manage_keys': is_platform_admin(request.user)})


class BudgetListView(APIView):
    """Budgets of the projects in RADAI Intelligence. Other projects appear only when they have a budget
    ('other_budgets'): it is still enforced, so it must stay visible and editable."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not can_manage_budgets(request.user):
            raise PermissionDenied('AI budgets are managed by administrators and AI budget managers.')
        month = AISpend.objects.filter(created_at__gte=services.month_start()).order_by()
        calls = dict(month.values_list('project').annotate(Count('id')))
        last = dict(AISpend.objects.order_by().values_list('project').annotate(Max('created_at')))
        linked = ai_projects()
        unlinked = linked.pop(None, [])

        def rows(projects):
            for project in projects.order_by('code'):
                row = services.status(project)
                yield {**row, 'ai_projects': linked.get(project.pk, []), 'calls_month': calls.get(project.pk, 0),
                       'last_ai_use': last.get(project.pk), 'forecast_month_usd': _forecast(row['spent_month_usd'])}

        projects = Project.objects.filter(is_deleted=False)
        for row in unlinked:
            spent = month.filter(project__isnull=True, ai_workspace_id=row['id']).aggregate(total=Sum('cost_usd'))['total']
            row['spent_month_usd'] = str((spent or Decimal('0')).quantize(Decimal('0.01')))
        unassigned_month = services.spent(unassigned=True, since=services.month_start())
        other_month = (month.filter(project__isnull=False).exclude(project__in=list(linked))
                       .aggregate(total=Sum('cost_usd'))['total'] or Decimal('0'))
        return Response({'results': list(rows(projects.filter(pk__in=list(linked)))),
                         'other_budgets': list(rows(projects.filter(ai_budget__isnull=False).exclude(pk__in=list(linked)))),
                         'requests': [request_data(row) for row in open_requests()], 'unlinked': unlinked, 'other_month_usd': str(other_month.quantize(Decimal('0.01'))),
                         'unassigned_month_usd': str(unassigned_month.quantize(Decimal('0.01'))),
                         'month_start': services.month_start().date().isoformat()})


class BudgetDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, project_id):
        project = get_object_or_404(Project, pk=project_id, is_deleted=False)
        if not can_view_project_budget(request.user, project):
            raise NotFound('Project not found.')
        data = services.status(project)
        data['can_manage'] = can_manage_budgets(request.user)
        if data['can_manage']:
            data['recent_spend'] = _spend_rows(project)
            data['month_by'] = _month_breakdown(project)
            data['history'] = [{'at': row.created_at, 'actor': row.actor_email, 'before': row.before, 'after': row.after,
                                'reason': row.reason} for row in AIBudgetChange.objects.filter(project=project)[:30]]
        return Response(data)

    def put(self, request, project_id):
        require_budget_manager(request.user)
        reason = str(request.data.get('reason') or '').strip()
        if len(reason) < 5:
            raise ValidationError({'reason': 'Give a reason for the change (at least 5 characters); it is kept in the audit trail.'})
        total, monthly = amount(request.data, 'total_usd'), amount(request.data, 'monthly_usd')
        enabled = request.data.get('enabled', True) not in (False, 'false', '0', 0)
        notes = str(request.data.get('notes') or '')[:2000]
        with transaction.atomic():
            project = get_object_or_404(Project.objects.select_for_update(), pk=project_id, is_deleted=False)
            budget = ProjectAIBudget.objects.select_for_update().filter(project=project).first()
            check_revision(request.data, budget)
            before = snapshot(budget)
            if budget is None:
                budget = ProjectAIBudget(project=project, created_by=request.user)
            else:
                budget.revision += 1
            budget.total_usd, budget.monthly_usd, budget.enabled, budget.notes = total, monthly, enabled, notes
            budget.updated_by = request.user
            budget.save()
            AIBudgetChange.objects.create(project=project, project_code=project.code, actor=request.user,
                                          actor_email=request.user.email or '', before=before, after=snapshot(budget),
                                          reason=reason[:2000])
            services.rearm_alerts(project)
        return Response({**services.status(project), 'can_manage': True})


class WorkspaceBudgetView(APIView):
    """Budget of the enterprise project an AI project is linked to (for its members in RAD Intelligence)."""
    permission_classes = [IsAuthenticated]

    def get(self, request, workspace_id):
        from apps.core.ai_workspace_views import workspace_for
        workspace, _role = workspace_for(request.user, workspace_id)
        if not workspace.enterprise_project_id:
            return Response({'linked': False})
        project = workspace.enterprise_project
        if not can_view_project_budget(request.user, project) and not workspace.owner_id == request.user.pk:
            return Response({'linked': True, 'visible': False})
        return Response({'linked': True, 'visible': True, **services.status(project)})


class DedicatedKeyView(APIView):
    """Administrators: restrict a provider credential to specific projects (empty list = all projects)."""
    permission_classes = [IsAuthenticated]

    def _admin(self, request):
        if not is_platform_admin(request.user):
            raise PermissionDenied('Only administrators manage API keys.')

    def get(self, request):
        self._admin(request)
        from apps.core.ai_credential_models import AIProviderCredential
        rows = []
        for credential in AIProviderCredential.objects.all().order_by('provider', 'label'):
            assignment = ProjectProviderKey.objects.filter(credential=credential).first()
            projects = list(assignment.projects.values('id', 'code', 'name')) if assignment else []
            rows.append({'credential': str(credential.pk), 'provider': credential.provider, 'label': credential.label,
                         'enabled': credential.enabled, 'projects': projects})
        return Response({'results': rows})

    def put(self, request, credential_id):
        self._admin(request)
        from apps.core.ai_credential_models import AIProviderConfiguration, AIProviderCredential
        project_ids = request.data.get('project_ids')
        if not isinstance(project_ids, list) or len(project_ids) > 500 or not all(isinstance(v, int) for v in project_ids):
            raise ValidationError({'project_ids': 'Give a list of project IDs (empty = all projects).'})
        reason = str(request.data.get('reason') or '').strip()
        if len(reason) < 5:
            raise ValidationError({'reason': 'Give a reason for the change; it is kept in the audit trail.'})
        with transaction.atomic():
            credential = get_object_or_404(AIProviderCredential.objects.select_for_update(), pk=credential_id)
            if project_ids and AIProviderConfiguration.objects.filter(selected_credential=credential).exists():
                raise ValidationError({'project_ids': 'This key is the platform key for its provider. Select another '
                                       'platform key first, then restrict this one to projects.'})
            projects = list(Project.objects.filter(pk__in=project_ids, is_deleted=False))
            if len(projects) != len(set(project_ids)):
                raise ValidationError({'project_ids': 'One or more projects do not exist.'})
            # One project key per provider: a project already on another key of this provider is moved only on request.
            clashes = list(ProjectProviderKey.objects.filter(credential__provider=credential.provider, projects__in=projects)
                           .exclude(credential=credential).values_list('projects__code', 'credential__label').distinct())
            clashes = [(code, label) for code, label in clashes if code in {p.code for p in projects}]
            if clashes and request.data.get('move') is not True:
                raise ValidationError({'project_ids': 'Already on another ' + credential.provider + ' project key: '
                                       + ', '.join(f'{code} ({label})' for code, label in clashes)
                                       + '. Confirm moving them to this key.', 'clashes': [code for code, _ in clashes]})
            moved = []
            for other in ProjectProviderKey.objects.filter(credential__provider=credential.provider).exclude(credential=credential):
                leaving = [p for p in projects if other.projects.filter(pk=p.pk).exists()]
                if leaving:
                    other.projects.remove(*leaving)
                    moved += [f'{p.code} from {other.credential.label}' for p in leaving]
            assignment, _ = ProjectProviderKey.objects.get_or_create(credential=credential)
            before = sorted(assignment.projects.values_list('code', flat=True))
            assignment.projects.set(projects)
            assignment.updated_by = request.user
            assignment.save()
            from apps.rbac.utils import create_audit_log
            create_audit_log(user=request.user, action='update', resource_type='AIProviderCredential',
                             resource_id=str(credential.pk), resource_repr=f'Project restriction for {credential.label}'[:200],
                             metadata={'operation': 'restrict_to_projects', 'before': before,
                                       'after': sorted(p.code for p in projects), 'moved': moved, 'reason': reason[:500]})
        return Response({'credential': str(credential.pk), 'projects': [{'id': p.id, 'code': p.code, 'name': p.name} for p in projects]})
