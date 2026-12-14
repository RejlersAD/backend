"""Charge every managed-key AI call to the enterprise project it serves, and stop it when the budget is used up.

All RADAI modules call providers through apps.core.ai_consumer_clients (lazy_provider_client). That client calls
before_call() and after_call() here. Which project a call is for comes from a per-request context set by
ProjectChargingMiddleware (URL kwargs, ?project=, form field, or the X-RADAI-Project header) or explicitly by code
with `charging(project=...)`. Calls with no project are recorded as unassigned. Code that already charges its own
calls (RAD Intelligence chat, line-list jobs) wraps them in `suppressed()` so nothing is counted twice.
Nothing here ever breaks an AI call except BudgetExceeded, which is the intended hard stop.
"""
import logging
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

_CONTEXT = ContextVar('radai_ai_charging', default=None)


@contextmanager
def charging(**values):
    """Set (or extend) who/what AI calls in this block are charged to: project, project_id, user, source."""
    token = _CONTEXT.set({**(_CONTEXT.get() or {}), **values})
    try:
        yield
    finally:
        _CONTEXT.reset(token)


@contextmanager
def suppressed():
    """AI calls in this block are charged by their caller already."""
    with charging(suppress=True):
        yield


def current():
    return _CONTEXT.get() or {}


def _project(ctx):
    project = ctx.get('project')
    if project is not None:
        return project
    project_id = ctx.get('project_id')
    if not project_id:
        return None
    from apps.core.project_models import Project
    project = Project.objects.filter(pk=project_id, is_deleted=False).first()
    if project is not None:
        ctx['project'] = project  # cache for the rest of the request
    return project


def _user(ctx):
    user = ctx.get('user')
    if user is None and ctx.get('request') is not None:
        user = getattr(ctx['request'], 'user', None)  # DRF sets this once it has authenticated the request
    return user if getattr(user, 'is_authenticated', False) else None


def before_call(provider):
    """Hard stop before spending: raises BudgetExceeded when the project's (or unassigned) budget is used up."""
    ctx = current()
    if ctx.get('suppress'):
        return
    from .services import gate
    gate(_user(ctx), _project(ctx))


def usage_of(provider, result):
    """(input_tokens, output_tokens, model) from an OpenAI, Anthropic or Gemini response (or stream chunk)."""
    model = str(getattr(result, 'model', '') or getattr(result, 'model_version', '') or '')
    usage = getattr(result, 'usage', None)
    if usage is not None and not isinstance(usage, (int, float)):
        in_t = getattr(usage, 'input_tokens', None) or getattr(usage, 'prompt_tokens', None) or 0
        out_t = getattr(usage, 'output_tokens', None) or getattr(usage, 'completion_tokens', None) or 0
        return int(in_t or 0), int(out_t or 0), model
    from apps.pid_checker_v2.services.token_accounting import read_gemini_usage
    return (*read_gemini_usage(result), model)


def after_call(provider, model, result):
    """Charge one finished call (never raises)."""
    ctx = current()
    if ctx.get('suppress'):
        return
    try:
        in_t, out_t, reported = usage_of(provider, result)
        if not in_t and not out_t:
            return
        from apps.pid_checker_v2.services.token_accounting import compute_cost_usd, read_cache_usage
        name = str(model or reported or '')
        cost = compute_cost_usd(provider, name, in_t, out_t, *read_cache_usage(result))
        from .services import record
        record(project=_project(ctx), user=_user(ctx), provider=provider, model=name,
               usage={'input_tokens': in_t, 'output_tokens': out_t, 'cost_usd': str(cost)},
               source=str(ctx.get('source') or 'ai-module')[:40])
    except Exception:  # noqa: BLE001 - accounting must never break an AI call
        logger.exception('AI spend could not be recorded for a %s call', provider)
