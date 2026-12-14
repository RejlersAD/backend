"""Decision support for API keys and live key utilisation (mounted under /api/v1/ai-budgets/)."""
from decimal import Decimal

from django.core.cache import cache  # noqa: F401  (cool-down state lives in the cache)
from django.db.models import Count, Max, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.project_models import Project
from . import services
from .models import AISpend, ProjectProviderKey
from .extra import team_state
from .permissions import can_view_project_budget, is_platform_admin
from .views import ai_projects

PROVIDERS = (('anthropic', 'Claude'), ('openai', 'OpenAI'), ('gemini', 'Gemini'))
REFRESH_SECONDS = 30  # soft-coded: how often the live utilisation panel refreshes


def _q(value, places='0.01'):
    return str((value or Decimal('0')).quantize(Decimal(places)))


def _month_usage_by_project():
    rows = (AISpend.objects.filter(created_at__gte=services.month_start(), project__isnull=False)
            .values('project').annotate(cost=Sum('cost_usd'), calls=Count('id')))
    last = AISpend.objects.filter(project__isnull=False).values('project').annotate(at=Max('created_at'))
    return {row['project']: row for row in rows}, {row['project']: row['at'] for row in last}


class DedicatedKeyCandidatesView(APIView):
    """Administrators: the RADAI Intelligence projects (and any project already on this key, so that saving never
    drops one unseen), with what helps decide whether they should use this key."""
    permission_classes = [IsAuthenticated]

    def get(self, request, credential_id):
        if not is_platform_admin(request.user):
            raise PermissionDenied('Only administrators manage API keys.')
        from apps.core.ai_credential_models import AIProviderConfiguration, AIProviderCredential
        credential = get_object_or_404(AIProviderCredential, pk=credential_id)
        assigned = set(ProjectProviderKey.objects.filter(credential=credential).values_list('projects', flat=True))
        others = {}
        for assignment in (ProjectProviderKey.objects.filter(credential__provider=credential.provider)
                           .exclude(credential=credential).select_related('credential')):
            for project_id in assignment.projects.values_list('id', flat=True):
                others[project_id] = {'id': str(assignment.credential_id), 'label': assignment.credential.label}
        usage, last = _month_usage_by_project()
        linked = ai_projects()
        offered = {pk for pk in {*linked, *assigned} if pk}
        rows = []
        for project in Project.objects.filter(is_deleted=False, pk__in=offered).order_by('code'):
            budget = services.status(project)
            month = usage.get(project.pk, {})
            rows.append({
                'id': project.pk, 'code': project.code, 'name': project.name,
                'ai_projects': [row['name'] for row in linked.get(project.pk, [])], 'client': project.client_name or '',
                'status': project.status, 'assigned': project.pk in assigned, 'other_key': others.get(project.pk),
                'budget_state': budget['state'], 'remaining_usd': budget['remaining_usd'],
                'spent_month_usd': _q(month.get('cost')), 'ai_calls_month': month.get('calls', 0),
                'last_ai_use': last.get(project.pk),
            })
        return Response({
            'credential': {'id': str(credential.pk), 'label': credential.label, 'provider': credential.provider,
                           'enabled': credential.enabled, 'last_test_status': credential.last_test_status,
                           'last_tested_at': credential.last_tested_at,
                           'is_platform': AIProviderConfiguration.objects.filter(selected_credential=credential).exists()},
            'projects': rows,
        })


class WorkspaceUtilisationView(APIView):
    """Live AI key utilisation for a RAD Intelligence project: which key each provider uses (never the key itself),
    whether it can answer right now, this month's usage and the budget. Members of the AI project may see it."""
    permission_classes = [IsAuthenticated]

    def get(self, request, workspace_id):
        from apps.core.ai_credential_models import AIProviderConfiguration
        from apps.core.ai_credentials import get_provider_configuration
        from apps.core.ai_workspace_views import model_cooldown, provider_cooldown, workspace_for
        workspace, _role = workspace_for(request.user, workspace_id)
        project = workspace.enterprise_project if workspace.enterprise_project_id else None
        dedicated = {row.credential.provider: row.credential for row in ProjectProviderKey.objects.filter(
            projects=project, credential__enabled=True).select_related('credential')} if project else {}
        spend = AISpend.objects.filter(project=project) if project else AISpend.objects.filter(ai_workspace_id=workspace.pk)
        month = spend.filter(created_at__gte=services.month_start())
        by_provider = {row['provider']: row for row in month.values('provider').annotate(
            cost=Sum('cost_usd'), calls=Count('id'), tokens_in=Sum('tokens_input'), tokens_out=Sum('tokens_output'),
            last=Max('created_at'))}
        providers = []
        for provider, name in PROVIDERS:
            key = dedicated.get(provider)
            config = AIProviderConfiguration.objects.filter(provider=provider).select_related('selected_credential').first()
            try:
                ready = bool(get_provider_configuration(provider).get('ready'))
            except Exception:  # noqa: BLE001 - an unreadable configuration shows as not configured
                ready = False
            credential = key or (config.selected_credential if config else None)
            cooldown = None if key else provider_cooldown(provider)
            busy_models = [config.model] if config and config.model and model_cooldown(provider, config.model) else []
            if key:
                state = 'project_key'
            elif cooldown:
                state = cooldown['reason']  # credit / limit / credentials
            elif ready and config and config.enabled:
                state = 'busy' if busy_models else 'ready'
            else:
                state = 'not_configured'
            usage = by_provider.get(provider, {})
            from django.core.cache import cache as _cache
            last_error = None if key else _cache.get(f'radai:provider-last-error:{provider}')
            providers.append({
                'last_error': last_error,
                'provider': provider, 'name': name, 'state': state,
                'key_source': 'project' if key else ('platform' if ready else 'none'),
                'key_label': key.label if key else ('Platform key' if ready else ''),
                'model': (config.model if config else '') or '', 'busy_models': busy_models,
                'retry_at': cooldown['until'] if cooldown else None,
                'last_test_status': credential.last_test_status if credential else '',
                'last_tested_at': credential.last_tested_at if credential else None,
                'calls_month': usage.get('calls', 0),
                'tokens_month': int(usage.get('tokens_in') or 0) + int(usage.get('tokens_out') or 0),
                'cost_month_usd': _q(usage.get('cost'), '0.0001'), 'last_call_at': usage.get('last'),
            })
        recent = [{'at': row.created_at, 'provider': row.provider, 'model': row.model, 'source': row.source,
                   'cost_usd': _q(row.cost_usd, '0.0001'), 'tokens': row.tokens_input + row.tokens_output,
                   'project_key': row.dedicated_key} for row in spend[:8]]
        by_source = month.values('source').annotate(cost=Sum('cost_usd'), calls=Count('id')).order_by('-cost')[:6]
        # Same rule as the project budget card it replaces: budget viewers, and the AI project's owner.
        budget = (services.status(project) if project and (can_view_project_budget(request.user, project)
                                                           or workspace.owner_id == request.user.pk) else None)
        return Response({
            'generated_at': timezone.now(), 'refresh_seconds': REFRESH_SECONDS,
            'scope': 'project' if project else 'ai_project',
            'project': {'code': project.code, 'name': project.name} if project else None,
            'providers': providers, 'recent': recent,
            'by_source': [{'source': row['source'], 'calls': row['calls'], 'cost_usd': _q(row['cost'], '0.0001')} for row in by_source],
            'month_cost_usd': _q(month.aggregate(total=Sum('cost_usd'))['total']), 'month_calls': month.count(),
            'budget': budget, 'extra': team_state(project),
        })
