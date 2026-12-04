"""Free AI sources for RADAI Intelligence general chat.

General chat's "Free" choice rotates across every free source an administrator has set up, so normal
chat costs nothing while any free allowance is left:

- Gemini free tier   GEMINI_FREE_API_KEY  (a key from a Google project without billing)
- Groq free tier     GROQ_API_KEY         (OpenAI-compatible)
- OpenRouter         OPENROUTER_API_KEY   (its ":free" models only; OpenAI-compatible)
- Local Ollama       models enabled for RADAI Intelligence in the Model Hub (no key)

Groq and OpenRouter keys are managed on Administration > AI API keys (stored encrypted, like the paid keys);
until one is saved there the server environment variable is used, and disabling the provider there stops it.
The Gemini free key lives in the server environment. Each source's current free models are read from the
provider and cached; *_FREE_MODELS settings override the list, then the model set in Provider settings.
A source that reports a limit is skipped for a while. When every free source fails, the caller falls
back to paid Gemini Flash.
"""
import itertools
import logging
import os
import re

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

FREE_CHOICE = {'provider': 'free', 'model_id': 'free', 'label': 'Free (RADAI rotates free sources)'}
MODELS_PER_SOURCE = 2
CATALOG_SECONDS = 3600
LIMIT_PAUSE_SECONDS = 15 * 60  # skip a source this long after it reports its free limit
UNAVAILABLE_PAUSE_SECONDS = 2 * 60

# source id -> how to reach it. 'engine' is the radai_chat provider that speaks its API.
SOURCES = {
    'gemini-free': {'label': 'Gemini (free tier)', 'engine': 'gemini', 'key': 'GEMINI_FREE_API_KEY',
                    'models': 'GEMINI_FREE_MODELS', 'default_models': ('gemini-2.5-flash', 'gemini-2.5-flash-lite')},
    'groq': {'label': 'Groq (free tier)', 'engine': 'openai', 'key': 'GROQ_API_KEY', 'models': 'GROQ_FREE_MODELS',
             'base_url': 'https://api.groq.com/openai/v1',
             'default_models': ('llama-3.3-70b-versatile', 'openai/gpt-oss-120b')},
    'openrouter': {'label': 'OpenRouter (free models)', 'engine': 'openai', 'key': 'OPENROUTER_API_KEY',
                   'models': 'OPENROUTER_FREE_MODELS', 'base_url': 'https://openrouter.ai/api/v1',
                   'default_models': ('deepseek/deepseek-chat-v3-0324:free', 'meta-llama/llama-3.3-70b-instruct:free')},
}
_rotation = itertools.count()


def _setting(name):
    return str(getattr(settings, name, None) or os.environ.get(name, '') or '').strip()


def _managed(source):
    """(key, default model) from the AI API keys page, or None when the page has never managed this source."""
    from .ai_credentials import FREE_PROVIDERS, resolve_provider_credential
    if source not in FREE_PROVIDERS:
        return None
    try:
        key, metadata = resolve_provider_credential(source, fallback=None)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry falls back to the environment key
        logger.warning('RADAI free chat: saved %s key unavailable (%s)', source, type(exc).__name__)
        return None
    return None if not metadata['managed'] else (key or '', metadata.get('model') or '')


def source_key(source):
    managed = _managed(source)
    return managed[0] if managed is not None else _setting(SOURCES[source]['key'])


def _listed_models(source, key):
    """The source's current free chat models, newest/most capable first where the API says so."""
    import requests
    spec = SOURCES[source]
    if source == 'gemini-free':
        from google import genai
        client = genai.Client(api_key=key, http_options={'api_version': 'v1beta'})
        names = []
        for row in client.models.list(config={'page_size': 200}):
            name = (getattr(row, 'name', '') or '').removeprefix('models/')
            if (re.match(r'^gemini-[\d.]+-flash(-lite)?$', name)
                    and 'generateContent' in (getattr(row, 'supported_actions', None) or [])):
                names.append(name)
        version = lambda name: float(re.search(r'gemini-([\d.]+)', name).group(1).rstrip('.') or 0)
        return sorted(names, key=lambda name: (-version(name), 'lite' in name))
    response = requests.get(f"{spec['base_url']}/models", headers={'Authorization': f'Bearer {key}'}, timeout=15)
    response.raise_for_status()
    rows = response.json().get('data') or []
    if source == 'openrouter':
        rows = [row for row in rows if str(row.get('id', '')).endswith(':free')
                and 'text' in ((row.get('architecture') or {}).get('output_modalities') or ['text'])]
        rows.sort(key=lambda row: -(row.get('context_length') or 0))
        return [row['id'] for row in rows]
    skip = ('whisper', 'guard', 'tts', 'distil', 'prompt-guard', 'playai', 'compound')
    rows = [row for row in rows if row.get('active', True) and not any(word in str(row.get('id')) for word in skip)]
    rows.sort(key=lambda row: -(row.get('context_window') or 0))
    return [row['id'] for row in rows]


def source_models(source):
    """Models used for one source: the *_FREE_MODELS setting, else the provider's list, else defaults."""
    spec = SOURCES[source]
    configured = [name.strip() for name in _setting(spec['models']).split(',') if name.strip()]
    if configured:
        return configured[:MODELS_PER_SOURCE]
    chosen = (_managed(source) or ('', ''))[1]
    if chosen:
        return [chosen]
    key = f'radai:free-chat-models:{source}'
    names = cache.get(key)
    if names is None:
        try:
            names = _listed_models(source, source_key(source))[:MODELS_PER_SOURCE]
            cache.set(key, names, CATALOG_SECONDS)
        except Exception as exc:  # noqa: BLE001 - a listing failure must not stop free chat
            logger.warning('RADAI free chat: %s model list unavailable (%s)', source, type(exc).__name__)
            names = []
            cache.set(key, names, 300)
    return names or list(spec['default_models'][:MODELS_PER_SOURCE])


def _paused(row):
    return bool(cache.get(f"radai:free-chat-pause:{row['provider']}"))


def free_rows(real=()):
    """Every configured free source's models, as chat-model rows. Self-hosted Ollama rows come from `real`."""
    rows = []
    for source, spec in SOURCES.items():
        if not source_key(source):
            continue
        for model_id in source_models(source):
            rows.append({'provider': source, 'model_id': model_id, 'label': f"{spec['label']} · {model_id}",
                         'free': True})
    rows += [dict(row, free=True) for row in real if row['provider'] == 'ollama']
    return rows


def rotated(rows):
    """Free rows to try, starting at the next source in turn and leaving paused sources to the end."""
    if not rows:
        return []
    sources = list(dict.fromkeys(row['provider'] for row in rows))
    start = next(_rotation) % len(sources)
    order = sources[start:] + sources[:start]
    ordered = [row for source in order for row in rows if row['provider'] == source]
    return [row for row in ordered if not _paused(row)] + [row for row in ordered if _paused(row)]


def note_failure(row, reason):
    """Pause a free source after a limit (or outage) so the next requests go to the others first."""
    if not row.get('free') or row['provider'] == 'ollama':
        return
    seconds = LIMIT_PAUSE_SECONDS if reason in ('limit', 'credentials') else UNAVAILABLE_PAUSE_SECONDS
    cache.set(f"radai:free-chat-pause:{row['provider']}", reason, seconds)


def engine_options(row):
    """(engine, api_key, base_url) for answer_question, or None when the row is not a free cloud source."""
    spec = SOURCES.get(row['provider'])
    if not spec:
        return None
    return spec['engine'], source_key(row['provider']), spec.get('base_url')


def usage_provider(row):
    return {'gemini-free': 'google', 'ollama': 'local'}.get(row['provider'], 'other')
