"""Work out which enterprise project a request is for, so its AI calls are charged to that project's budget.

Looked for, in order: URL kwargs (project_id, project_pk, or pk on /api/v1/projects/...), the query string
(?project= / ?project_id=), form fields of the same names (form and multipart posts only: JSON bodies are not
read here), then the X-RADAI-Project header. The module name (from /api/v1/<module>/...) labels the spend.
"""
import re

from .charging import _CONTEXT

PROJECT_KEYS = ('project_id', 'project_pk', 'project')
FORM_TYPES = ('multipart/form-data', 'application/x-www-form-urlencoded')
HEADER = 'HTTP_X_RADAI_PROJECT'


def _int(value):
    value = str(value or '').strip()
    return int(value) if re.fullmatch(r'[1-9][0-9]{0,9}', value) else None


class ProjectChargingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        parts = request.path.strip('/').split('/')
        source = parts[2] if len(parts) > 2 and parts[0] == 'api' else (parts[0] if parts and parts[0] else 'web')
        token = _CONTEXT.set({'request': request, 'source': source[:40]})
        try:
            return self.get_response(request)
        finally:
            _CONTEXT.reset(token)

    def process_view(self, request, view_func, view_args, view_kwargs):
        ctx = _CONTEXT.get()
        if ctx is None:
            return None
        project_id = None
        for key in PROJECT_KEYS:
            project_id = project_id or _int(view_kwargs.get(key))
        if not project_id and request.path.startswith('/api/v1/projects/'):
            project_id = _int(view_kwargs.get('pk'))
        for key in PROJECT_KEYS:
            project_id = project_id or _int(request.GET.get(key))
        if not project_id and request.method in ('POST', 'PUT', 'PATCH') and \
                (request.content_type or '').split(';')[0] in FORM_TYPES:
            for key in PROJECT_KEYS:
                project_id = project_id or _int(request.POST.get(key))
        project_id = project_id or _int(request.META.get(HEADER))
        if project_id:
            ctx['project_id'] = project_id
        return None
