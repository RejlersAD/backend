"""Safe entry points for other apps: everything here is a no-op when apps.ai_budget is not installed
(e.g. isolated test configurations), so callers never need to know whether budgets are active."""
from django.apps import apps


def active():
    return apps.is_installed('apps.ai_budget')


def gate(user, project):
    if active():
        from .services import gate as _gate
        _gate(user, project)


def dedicated_keys(project):
    if not active():
        return {}
    from .services import dedicated_keys as _keys
    return _keys(project)


def record(**kwargs):
    if active():
        from .services import record as _record
        return _record(**kwargs)
    return None


def is_dedicated(credential):
    if not active():
        return False
    from .services import is_dedicated as _is
    return _is(credential)


def suppress_request_charging():
    """The rest of this request's AI calls are charged by the caller itself (e.g. RAD Intelligence chat)."""
    if active():
        from .charging import _CONTEXT
        ctx = _CONTEXT.get()
        if ctx is not None:
            ctx['suppress'] = True


def suppressed():
    """Context manager: AI calls inside are charged by the caller itself (e.g. background line-list jobs)."""
    from contextlib import nullcontext
    if not active():
        return nullcontext()
    from .charging import suppressed as _suppressed
    return _suppressed()
