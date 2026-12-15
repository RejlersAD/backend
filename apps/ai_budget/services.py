"""AI budgets in USD per enterprise project: status, the gate before an AI call, spend recording and alerts.

A project may have a total cap, a monthly cap (resets on the 1st), or both; whichever is reached first applies.
Owners and budget managers are notified at the ALERT_THRESHOLDS; at 100% AI calls for the project are refused
until a budget manager raises the budget. Soft-coded via settings:

  AI_BUDGET_WITHOUT_BUDGET = 'allow' | 'block'   projects with no budget set (default allow)
  AI_BUDGET_UNASSIGNED_MONTHLY_USD = None | n    monthly cap for AI use not linked to an enterprise project
  AI_BUDGET_ALERT_THRESHOLDS = [50, 80, 100]
"""
import logging
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import AIBudgetAlert, AIBudgetChange, AISpend, ProjectAIBudget, ProjectProviderKey

logger = logging.getLogger(__name__)
ZERO = Decimal('0')


class BudgetExceeded(APIException):
    status_code = 402
    default_code = 'ai_budget_exceeded'
    default_detail = 'The AI budget for this project is used up.'


def _setting(name, default):
    return getattr(settings, name, default)


def month_start(now=None):
    now = timezone.localtime(now or timezone.now())
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_key():
    return month_start().strftime('%Y-%m')


def extra_this_month(project):
    """Extra budget added for this month only (see extra.py)."""
    rows = AIBudgetChange.objects.filter(project=project, after__event='extra', after__month=month_key())
    return sum((Decimal(after['amount']) for after in rows.values_list('after', flat=True)), ZERO)


def _money(value):
    return None if value is None else Decimal(value).quantize(Decimal('0.01'))


def spent(project=None, since=None, unassigned=False):
    rows = AISpend.objects.filter(project__isnull=True) if unassigned else AISpend.objects.filter(project=project)
    if since:
        rows = rows.filter(created_at__gte=since)
    return rows.aggregate(total=Sum('cost_usd'))['total'] or ZERO


def status(project):
    """Budget, spend and what is left for a project (dict, amounts as strings)."""
    budget = ProjectAIBudget.objects.filter(project=project).first()
    total_spent, month_spent = spent(project), spent(project, since=month_start())
    data = {
        'project': project.pk, 'project_code': project.code, 'project_name': project.name,
        'has_budget': bool(budget), 'enabled': bool(budget and budget.enabled),
        'total_usd': None, 'monthly_usd': None, 'spent_total_usd': str(_money(total_spent)),
        'spent_month_usd': str(_money(month_spent)), 'remaining_total_usd': None, 'remaining_month_usd': None,
        'remaining_usd': None, 'percent_used': None, 'state': 'no_budget', 'revision': budget.revision if budget else 0,
        'extra_month_usd': '0.00', 'month_limit_usd': None,  # the monthly cap plus this month's extra
        'notes': budget.notes if budget else '', 'updated_at': budget.updated_at if budget else None,
    }
    if not budget:
        return data
    used = []
    if budget.total_usd is not None:
        data['total_usd'] = str(_money(budget.total_usd))
        data['remaining_total_usd'] = str(_money(max(budget.total_usd - total_spent, ZERO)))
        used.append(total_spent / budget.total_usd * 100 if budget.total_usd > 0 else Decimal('100'))
    if budget.monthly_usd is not None:
        data['monthly_usd'] = str(_money(budget.monthly_usd))
        extra = extra_this_month(project)
        limit = budget.monthly_usd + extra
        data['extra_month_usd'], data['month_limit_usd'] = str(_money(extra)), str(_money(limit))
        data['remaining_month_usd'] = str(_money(max(limit - month_spent, ZERO)))
        used.append(month_spent / limit * 100 if limit > 0 else Decimal('100'))
    remaining = [Decimal(value) for value in (data['remaining_total_usd'], data['remaining_month_usd']) if value is not None]
    data['remaining_usd'] = str(min(remaining)) if remaining else None
    data['percent_used'] = float(round(max(used), 1)) if used else None
    if not budget.enabled:
        data['state'] = 'not_enforced'
    elif used and max(used) >= 100:
        data['state'] = 'exhausted'
    elif used and max(used) >= min(_setting('AI_BUDGET_ALERT_THRESHOLDS', [50, 80, 100])):
        data['state'] = 'warning'
    else:
        data['state'] = 'ok' if used else 'no_cap'
    return data


def gate(user, project):
    """Raise BudgetExceeded before an AI call when the project (or unassigned use) may not spend more."""
    if project is None:
        cap = _setting('AI_BUDGET_UNASSIGNED_MONTHLY_USD', None)
        if cap is not None and spent(unassigned=True, since=month_start()) >= Decimal(str(cap)):
            raise BudgetExceeded('The monthly AI allowance for use outside projects is used up. '
                                 'Link this work to an enterprise project, or ask an AI budget manager.')
        return
    info = status(project)
    if info['state'] == 'no_budget' and _setting('AI_BUDGET_WITHOUT_BUDGET', 'allow') == 'block':
        raise BudgetExceeded(f'Project {project.code} has no AI budget yet. Ask an AI budget manager to allocate one.')
    if info['state'] == 'exhausted':
        which = []
        if info['remaining_total_usd'] is not None and Decimal(info['remaining_total_usd']) <= 0:
            which.append(f'total budget of ${info["total_usd"]}')
        if info['remaining_month_usd'] is not None and Decimal(info['remaining_month_usd']) <= 0:
            which.append(f'monthly budget of ${info["month_limit_usd"]}')
        raise BudgetExceeded(f'The AI {" and ".join(which) or "budget"} for project {project.code} is used up. '
                             'Ask for extra on the project page in RADAI Intelligence, under AI usage & budget.')


def record(*, project, user, provider, model, usage, source, workspace_id=None, request_id='', dedicated=False):
    """Charge one AI call to its project (cost from the provider usage the call reported)."""
    usage = usage or {}
    try:
        cost = Decimal(str(usage.get('cost_usd') or '0'))
    except Exception:  # noqa: BLE001 - an unreadable cost is recorded as zero, never blocks the answer
        cost = ZERO
    row = AISpend.objects.create(
        project=project, project_code=getattr(project, 'code', '') or '', ai_workspace_id=workspace_id,
        user=user if getattr(user, 'pk', None) else None, source=source[:40], provider=(provider or '')[:32],
        model=(model or '')[:160], tokens_input=int(usage.get('input_tokens') or 0),
        tokens_output=int(usage.get('output_tokens') or 0), cost_usd=cost, dedicated_key=dedicated,
        request_id=str(request_id or '')[:64])
    if project is not None and cost > 0:
        transaction.on_commit(lambda: _alerts(project))
    return row


def _periods(info):
    """(period, percent used, cap) for each cap above zero."""
    caps = [('total', info['spent_total_usd'], info['total_usd']), (month_key(), info['spent_month_usd'], info['month_limit_usd'])]
    return [(period, Decimal(used) / Decimal(cap) * 100, cap) for period, used, cap in caps if cap is not None and Decimal(cap) > 0]


def rearm_alerts(project):
    """After a budget change: announce again the thresholds that spend is now below."""
    for period, percent, _cap in _periods(status(project)):
        AIBudgetAlert.objects.filter(project=project, period=period, threshold__gt=percent).delete()


def _alerts(project):
    """Notify owner and budget managers once per threshold and period."""
    try:
        info = status(project)
        if not info['has_budget'] or not info['enabled']:
            return
        thresholds = sorted(_setting('AI_BUDGET_ALERT_THRESHOLDS', [50, 80, 100]))
        for period, percent, cap in _periods(info):
            crossed = [value for value in thresholds if percent >= value]
            if not crossed:
                continue
            top = crossed[-1]
            try:
                AIBudgetAlert.objects.create(project=project, period=period, threshold=top)
            except IntegrityError:
                continue  # already announced
            _notify(project, top, period, cap)
    except Exception:  # noqa: BLE001 - alerts must never affect the AI call
        logger.exception('AI budget alert failed for project %s', getattr(project, 'pk', None))


def _with_role(*codes):
    from django.contrib.auth import get_user_model
    return set(get_user_model().objects.filter(is_active=True, rbac_profile__roles__code__in=codes,
                                               rbac_profile__roles__is_active=True).distinct())


def managers():
    """Who answers requests for extra budget: AI budget managers, or the administrators when nobody has that role."""
    from django.contrib.auth import get_user_model
    from .permissions import ADMIN_ROLES, BUDGET_MANAGER_ROLE
    return (_with_role(BUDGET_MANAGER_ROLE)
            or _with_role(*ADMIN_ROLES) | set(get_user_model().objects.filter(is_active=True, is_superuser=True)))


def _recipients(project):
    from .permissions import BUDGET_MANAGER_ROLE
    users = {project.owner} if project.owner_id else set()
    users.update(_with_role(BUDGET_MANAGER_ROLE))
    return [user for user in users if user and user.is_active]


def notify(users, title, message, priority='HIGH', action_url='/admin/ai-api-keys?tab=budgets'):
    from apps.notifications.services import NotificationService
    for user in users:
        try:
            NotificationService.create_notification(user, title=title[:255], message=message, category='AI',
                                                    priority=priority, action_url=action_url)
        except Exception:  # noqa: BLE001 - a notification must never undo what it announces
            logger.warning('Could not notify %s: %s', user.pk, title)


def _notify(project, threshold, period, cap):
    label = 'monthly' if period != 'total' else 'total'
    title = (f'AI budget used up: {project.code}' if threshold >= 100 else f'AI budget {threshold}% used: {project.code}')
    message = (f'Project {project.code} {project.name} has used {threshold}% of its {label} AI budget of ${cap}.'
               + (' AI calls for this project are paused until the budget is raised.' if threshold >= 100 else ''))
    notify(_recipients(project), title, message, priority='HIGH' if threshold >= 100 else 'NORMAL')


# --------------------------------------------------------------------------- project-dedicated keys

def dedicated_keys(project):
    """{provider: api_key} of enabled credentials restricted to this project (none for unassigned use)."""
    if project is None:
        return {}
    from apps.core.ai_credentials import decrypt_api_key
    keys = {}
    for assignment in ProjectProviderKey.objects.filter(projects=project, credential__enabled=True).select_related('credential'):
        try:
            keys.setdefault(assignment.credential.provider, decrypt_api_key(assignment.credential.encrypted_key))
        except Exception:  # noqa: BLE001 - an unreadable key is skipped; the platform key applies
            logger.warning('Project-dedicated credential %s could not be read', assignment.credential_id)
    return keys


def is_dedicated(credential):
    assignment = ProjectProviderKey.objects.filter(credential=credential).first()
    return bool(assignment and assignment.projects.exists())
