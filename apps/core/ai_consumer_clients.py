"""Explicit operation-scoped clients for existing AI consumers.

Constructing a client does not query the database or open a provider connection.
Each SDK operation resolves the current registry credential, including when the
consumer keeps its client for the lifetime of a worker process. This module does
not patch SDKs, Django settings, or process environment variables.
"""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import os
import threading

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from . import ai_credentials


_ALIASES = {'claude': 'anthropic', 'google': 'gemini'}
_ENVIRONMENT_KEYS = {
    'openai': ('OPENAI_API_KEY',),
    'anthropic': ('ANTHROPIC_API_KEY', 'CLAUDE_API_KEY'),
    'gemini': ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GENERATIVEAI_API_KEY'),
}
_PRIVATE_CALL = ContextVar('ai_consumer_private_call', default=False)
_PROJECT_KEYS = ContextVar('ai_consumer_project_keys', default=None)
_FILTER_LOCK = threading.Lock()


class _PrivateCallFilter(logging.Filter):
    def filter(self, record):
        return not _PRIVATE_CALL.get()


_PRIVATE_FILTER = _PrivateCallFilter()


@contextmanager
def _private_provider_logs():
    # Filters use context-local state; concurrent non-AI requests are unaffected.
    with _FILTER_LOCK:
        for name in (
            'openai', 'openai._base_client', 'openai._legacy_response', 'openai._response',
            'anthropic', 'anthropic._base_client', 'anthropic._legacy_response', 'anthropic._response',
            'anthropic.lib.credentials._auth', 'anthropic.lib.credentials._providers',
            'httpx', 'httpx2', 'httpcore', 'httpcore.connection', 'httpcore.http11',
            'httpcore.http2', 'httpcore.proxy', 'httpcore.socks', 'google.genai',
            'google.genai._api_client', 'google.genai.models', 'google.auth',
            'google.auth._default', 'google.auth.transport.requests',
        ):
            logger = logging.getLogger(name)
            if _PRIVATE_FILTER not in logger.filters:
                logger.addFilter(_PRIVATE_FILTER)
    token = _PRIVATE_CALL.set(True)
    try:
        yield
    finally:
        _PRIVATE_CALL.reset(token)


class AIProviderOperationError(RuntimeError):
    """An allowlisted diagnostic without provider bodies, requests, or keys."""
    def __init__(self, error):
        status = getattr(error, 'status_code', None) or getattr(error, 'code', None)
        self.status_code = status if isinstance(status, int) and 400 <= status <= 599 else None
        self.code = {
            400: 'request_rejected', 401: 'authentication_failed', 403: 'permission_denied',
            404: 'model_unavailable', 429: 'rate_limit',
        }.get(self.status_code, 'provider_unavailable')
        if type(error).__name__ in {'APITimeoutError', 'TimeoutError', 'ReadTimeout'}:
            self.code = 'provider_timeout'
        # A yes/no flag only (no provider text kept): lets chat skip an account that has run out of credit.
        self.out_of_credit = any(word in str(error).lower() for word in (
            'credit balance', 'no credits', 'insufficient_quota', 'credit_balance', 'purchase credits'))
        # Safe diagnostics: provider error bodies never contain credentials —
        # log type + truncated message so 400s are debuggable without keys.
        import logging
        logging.getLogger(__name__).warning(
            '[AIProvider] %s failed: status=%s type=%s detail=%.300s',
            self.code, self.status_code, type(error).__name__, str(error),
        )
        super().__init__({
            'request_rejected': 'The AI provider rejected this request (400).',
            'authentication_failed': 'The AI provider rejected the configured credentials (401 authentication).',
            'permission_denied': 'The configured AI account cannot perform this request (403 permission denied).',
            'model_unavailable': 'The configured AI model is unavailable (404).',
            'rate_limit': 'The AI provider reached a usage or rate limit (429).',
            'provider_timeout': 'The AI provider request timed out.',
            'provider_unavailable': 'The AI provider is unavailable. Retry later.',
        }[self.code])


def _provider(value):
    return _ALIASES.get(value, value)


@contextmanager
def project_keys(keys):
    """AI calls inside use these project-dedicated keys ({provider: key}); other providers keep the shared key."""
    token = _PROJECT_KEYS.set({_provider(name): key for name, key in (keys or {}).items() if key})
    try:
        yield
    finally:
        _PROJECT_KEYS.reset(token)


def project_key(provider):
    return (_PROJECT_KEYS.get() or {}).get(_provider(provider), '')


@sensitive_variables()
def _legacy_key(provider, fallback):
    value = fallback() if callable(fallback) else fallback
    if value:
        return value
    for name in _ENVIRONMENT_KEYS.get(provider, ()):
        value = os.environ.get(name) or getattr(settings, name, '')
        if value:
            return value
    return ''


@sensitive_variables()
def provider_api_key(provider, fallback=None):
    """Resolve a consumer key; legacy inputs never override managed state."""
    provider = _provider(provider)
    if project_key(provider):
        return project_key(provider)
    return ai_credentials.get_provider_api_key(provider, fallback=lambda: _legacy_key(provider, fallback))


def provider_available(provider, fallback=None):
    """Readiness for existing gates; never place a resolved key in job arguments."""
    if _provider(provider) not in _ENVIRONMENT_KEYS:
        return False
    return bool(provider_api_key(provider, fallback))


def provider_managed(provider):
    if _provider(provider) not in _ENVIRONMENT_KEYS:
        return False
    return ai_credentials.get_provider_configuration(_provider(provider))['managed']


def _close(value):
    close = getattr(value, 'close', None)
    if callable(close):
        try:
            close()
        except Exception:
            # Cleanup must not disclose an SDK error or mask the operation.
            pass


def _charging():
    """AI budget accounting (apps.ai_budget) when installed: every managed-key call is checked and charged."""
    from django.apps import apps
    if not apps.is_installed('apps.ai_budget'):
        return None
    from apps.ai_budget import charging
    return charging


def _charge(meter, result):
    if meter:
        hooks = _charging()
        if hooks:
            hooks.after_call(meter[0], meter[1], result)


def _safe_operation(operation, *args, **kwargs):
    try:
        with _private_provider_logs():
            return operation(*args, **kwargs)
    except ai_credentials.AICredentialUnavailable:
        raise
    except Exception as error:
        raise AIProviderOperationError(error) from None


class _ResultView:
    def __init__(self, result, meter=None):
        self._result = result
        self._meter = meter  # (provider, model) to charge, or None

    def __getattr__(self, name):
        value = getattr(self._result, name)
        if isinstance(value, Iterator):
            return _ResultView(value, self._meter)
        if callable(value):
            if name == 'get_final_message':  # Anthropic stream: the final message carries the usage
                def final(*args, **kwargs):
                    message = _safe_operation(value, *args, **kwargs)
                    _charge(self._meter, message)
                    return message
                return final
            return lambda *args, **kwargs: _safe_operation(value, *args, **kwargs)
        return value

    def __iter__(self):
        iterator = iter(self._result)
        while True:
            try:
                with _private_provider_logs():
                    value = next(iterator)
            except StopIteration:
                return
            except Exception as error:
                raise AIProviderOperationError(error) from None
            yield value


class _LiveResult(_ResultView):
    """Keep the SDK client alive until a stream/context manager is finished."""
    def __init__(self, result, client, meter=None):
        super().__init__(result, meter)
        self._client = client
        self._closed = False

    def __iter__(self):
        last_with_usage = None
        try:
            for value in super().__iter__():
                if getattr(value, 'usage', None) is not None or getattr(value, 'usage_metadata', None) is not None:
                    last_with_usage = value  # OpenAI (include_usage) and Gemini report usage on the last chunks
                yield value
            if last_with_usage is not None:
                _charge(self._meter, last_with_usage)
        except ai_credentials.AICredentialUnavailable:
            raise
        except Exception as error:
            raise AIProviderOperationError(error) from None
        finally:
            self.close()

    def __enter__(self):
        try:
            with _private_provider_logs():
                entered = self._result.__enter__()
            return _ResultView(entered, self._meter)
        except Exception as error:
            self.close()
            raise AIProviderOperationError(error) from None

    def __exit__(self, *args):
        try:
            return _safe_operation(self._result.__exit__, *args)
        finally:
            self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        _close(self._result)
        _close(self._client)


class _Resource:
    def __init__(self, owner, path=()):
        self._owner = owner
        self._path = path

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return _Resource(self._owner, (*self._path, name))

    def __call__(self, *args, **kwargs):
        return self._owner._invoke(self._path, args, kwargs)


class _ProviderClient(_Resource):
    def __init__(self, provider, factory, fallback, options, personal_key=None):
        super().__init__(self)
        self._provider = _provider(provider)
        self._factory = factory
        self._fallback = fallback
        self._options = options
        self._closed = False
        self._personal_key = personal_key

    def __bool__(self):
        return not self._closed and bool(
            self._personal_key if self._personal_key is not None
            else provider_api_key(self._provider, self._fallback)
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self._closed = True

    def with_options(self, **options):
        return _ProviderClient(self._provider, self._factory, self._fallback,
                               {**self._options, **options}, personal_key=self._personal_key)

    @sensitive_variables()
    def _invoke(self, path, args, kwargs):
        if self._closed:
            raise RuntimeError('The AI client has been closed.')
        if self._personal_key is not None:
            key, metadata = self._personal_key, {'managed': True}
        elif project_key(self._provider):
            key, metadata = project_key(self._provider), {'managed': True}
        else:
            key, metadata = ai_credentials.resolve_provider_credential(
                self._provider, fallback=lambda: _legacy_key(self._provider, self._fallback),
            )
        if not key:
            raise ai_credentials.AICredentialUnavailable()
        options = {**self._options, 'api_key': key}
        hooks = _charging()
        if hooks:
            hooks.before_call(self._provider)  # BudgetExceeded is the intended hard stop: let it through
        meter = (self._provider, kwargs.get('model') or '')
        if metadata['managed']:
            # Bind managed and explicit personal credentials to official hosts.
            options.pop('http_client', None)
            options.pop('default_headers', None)
            if self._provider == 'openai':
                options.update(base_url='https://api.openai.com/v1', organization='', project='')
            elif self._provider == 'anthropic':
                from anthropic import Omit
                # BUG FIX (real, confirmed in production): passing
                # auth_token='' alongside api_key= is rejected outright by
                # anthropic SDK v2 ("Pass at most one of api_key=,
                # auth_token=, ...") — the ValueError carries no HTTP
                # status, so every Anthropic call (central AND BYOK, since
                # personal keys take this same managed branch) was masked as
                # "The AI provider is unavailable". An empty auth_token adds
                # nothing on any SDK version, so simply never send it; the
                # X-Api-Key header below keeps Bearer auth suppressed.
                options.update(base_url='https://api.anthropic.com',
                               default_headers={'Authorization': Omit(), 'X-Api-Key': key})
            elif self._provider == 'gemini':
                # Keep the caller's other HTTP options (such as api_version); only the endpoint is pinned.
                options.update(vertexai=False, http_options={**(options.get('http_options') or {}),
                                                             'base_url': 'https://generativelanguage.googleapis.com'})
        client = None
        try:
            with _private_provider_logs():
                client = self._factory(**options)
                target = client
                for name in path:
                    target = getattr(target, name)
                result = target(*args, **kwargs)
            if isinstance(result, Iterator) or (hasattr(result, '__enter__') and hasattr(result, '__exit__')):
                return _LiveResult(result, client, meter)
            _close(client)
            _charge(meter, result)
            return result
        except ai_credentials.AICredentialUnavailable:
            _close(client)
            raise
        except Exception as error:
            _close(client)
            raise AIProviderOperationError(error) from None


def lazy_provider_client(provider, factory, *, api_key=None, **options):
    """Explicit SDK-compatible proxy; no database or network work at import."""
    return _ProviderClient(provider, factory, api_key, options)


@sensitive_variables()
def personal_provider_client(provider, factory, *, api_key, **options):
    """Explicit BYOK only: no registry/environment fallback, same private boundary."""
    provider = _provider(provider)
    if provider not in ('openai', 'anthropic'):
        raise ValueError('Personal credentials support OpenAI or Anthropic.')
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError('A personal API key is required for BYOK.')
    return _ProviderClient(provider, factory, None, options, personal_key=api_key.strip())
