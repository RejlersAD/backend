"""Extra AI budget: teams ask for it, budget managers add it.

Extra raises this month's cap for this month only, and the total cap (when there is one) by the same amount, so
the extra can always be spent. Everything is an entry in the budget change log (AIBudgetChange.after['event']):

  requested  amount
  extra      amount, month (YYYY-MM), request (the request it answers, or None)
  declined   request
"""
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.project_models import Project
from . import services
from .models import AIBudgetChange, ProjectAIBudget
from .permissions import require_budget_manager

CLOSING = ('extra', 'declined')


def open_requests(project=None):
    rows = AIBudgetChange.objects.filter(project__isnull=False, project__is_deleted=False)
    if project is not None:
        rows = rows.filter(project=project)
    answered = set(rows.filter(after__event__in=CLOSING).values_list('after__request', flat=True))
    return [row for row in rows.filter(after__event='requested').select_related('project', 'actor') if row.pk not in answered]


def request_data(row):
    return {'id': row.pk, 'project': row.project_id, 'project_code': row.project_code, 'project_name': row.project.name,
            'amount_usd': row.after['amount'], 'reason': row.reason, 'at': row.created_at,
            'by': (row.actor.get_full_name() if row.actor else '') or row.actor_email}


def team_state(project):
    """What every member of the AI project may know: is AI paused, can they ask, is a request waiting."""
    if project is None:
        return None
    info = services.status(project)
    waiting = open_requests(project)
    return {'paused': info['state'] == 'exhausted', 'can_ask': info['enabled'] and info['remaining_usd'] is not None,
            'request': {key: value for key, value in request_data(waiting[0]).items()
                        if key in ('amount_usd', 'by', 'at')} if waiting else None}


def _clean(data, what):
    from .views import amount
    value, reason = amount(data, 'amount_usd'), str(data.get('reason') or '').strip()
    if not value:
        raise ValidationError({'amount_usd': 'Enter an amount above 0.'})
    return value, _reason(reason, what)


def _reason(reason, what):
    if len(reason) < 5:
        raise ValidationError({'reason': f'{what} (at least 5 characters).'})
    return reason[:2000]


def _log(project, user, after, reason, before=None):
    return AIBudgetChange.objects.create(project=project, project_code=project.code, actor=user, actor_email=user.email or '',
                                         before=before or {}, after=after, reason=reason)


def _limited(project, lock=False):
    """The project's budget, when there is a cap that extra can raise."""
    rows = ProjectAIBudget.objects.select_for_update() if lock else ProjectAIBudget.objects
    budget = rows.filter(project=project).first()
    if not budget or not budget.enabled or (budget.total_usd is None and budget.monthly_usd is None):
        raise ValidationError({'detail': 'This project has no enforced AI cap, so it does not need extra budget.'})
    return budget


def _take_request(project, request_id):
    from .views import Conflict
    row = next((row for row in open_requests(project) if row.pk == request_id), None)
    if row is None:
        raise Conflict('This request has already been answered. Reload the page.')
    return row


def _tell(user, title, message):
    if user and user.is_active:
        services.notify([user], title, message, action_url='/radai-intelligence')


class AskExtraView(APIView):
    """Anyone on the AI project asks for extra budget. One request at a time per project."""
    permission_classes = [IsAuthenticated]

    def post(self, request, workspace_id):
        from apps.core.ai_workspace_views import workspace_for
        workspace, _role = workspace_for(request.user, workspace_id)
        if not workspace.enterprise_project_id:
            raise ValidationError({'detail': 'Link this project to a project number first.'})
        value, reason = _clean(request.data, 'Say what the extra budget is for')
        with transaction.atomic():
            project = get_object_or_404(Project.objects.select_for_update(), pk=workspace.enterprise_project_id, is_deleted=False)
            _limited(project)
            if open_requests(project):
                raise ValidationError({'detail': 'A request for this project is already waiting for an answer.'})
            row = _log(project, request.user, {'event': 'requested', 'amount': str(value)}, reason)
            name = request.user.get_full_name() or request.user.email
            transaction.on_commit(lambda: services.notify(
                services.managers(), f'Extra AI budget requested: {project.code}',
                f'{name} asks for ${value} extra for {project.code} {project.name}: {reason}'))
        return Response(request_data(row), status=201)


class AddExtraView(APIView):
    """Budget managers add extra budget, on their own initiative or in answer to a request."""
    permission_classes = [IsAuthenticated]

    def post(self, request, project_id):
        from .views import MAX_BUDGET_USD, check_revision, snapshot
        require_budget_manager(request.user)
        value, reason = _clean(request.data, 'Give a reason; it is kept in the audit trail')
        with transaction.atomic():
            project = get_object_or_404(Project.objects.select_for_update(), pk=project_id, is_deleted=False)
            asked = _take_request(project, request.data['request']) if request.data.get('request') else None
            budget = _limited(project, lock=True)
            check_revision(request.data, budget)
            before = snapshot(budget)
            if budget.total_usd is not None:
                budget.total_usd += value
                if budget.total_usd > MAX_BUDGET_USD:
                    raise ValidationError({'amount_usd': 'The total budget cannot exceed 10,000,000.'})
            budget.revision += 1
            budget.updated_by = request.user
            budget.save()
            _log(project, request.user, {**snapshot(budget), 'event': 'extra', 'amount': str(value),
                                         'month': services.month_key(), 'request': asked.pk if asked else None}, reason, before)
            services.rearm_alerts(project)
            if asked:
                transaction.on_commit(lambda: _tell(asked.actor, f'Extra AI budget approved: {project.code}',
                                                    f'${value} extra was added to the AI budget of {project.code}. {reason}'))
        return Response({**services.status(project), 'can_manage': True})


class DeclineExtraView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, project_id, request_id):
        require_budget_manager(request.user)
        reason = _reason(str(request.data.get('reason') or '').strip(), 'Tell the requester why')
        with transaction.atomic():
            project = get_object_or_404(Project.objects.select_for_update(), pk=project_id, is_deleted=False)
            asked = _take_request(project, request_id)
            _log(project, request.user, {'event': 'declined', 'request': asked.pk, 'amount': asked.after['amount']}, reason)
            transaction.on_commit(lambda: _tell(asked.actor, f'Extra AI budget declined: {project.code}', reason))
        return Response({'id': asked.pk, 'project': project.pk})
