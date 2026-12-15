"""RADAI Intelligence model choice and usage totals.

- latest_chat_models(): the newest chat models each configured provider offers (cached), so a
  project owner can choose which ones members may use.
- general_chat_model(): general chat always runs on Gemini Flash, the low-cost model.
- usage_totals(): tokens and estimated cost of saved answers, in US dollars and UAE dirhams.
"""
import hashlib
import logging
import re
from decimal import Decimal

from django.core.cache import cache
from django.db.models import DecimalField, IntegerField, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce

from .ai_consumer_clients import project_keys

logger = logging.getLogger(__name__)

CLOUD_PROVIDERS = ('anthropic', 'openai', 'gemini')
PROVIDER_LABELS = {'anthropic': 'Claude', 'openai': 'OpenAI', 'gemini': 'Gemini'}
CATALOG_CACHE_SECONDS = 3600
PER_PROVIDER = 8
# The UAE dirham is pegged to the US dollar at 3.6725.
AED_PER_USD = Decimal('3.6725')
GENERAL_CHAT_FALLBACK_MODEL = 'gemini-3.8-flash'


def model_label(provider, model_id):
    return f'{PROVIDER_LABELS.get(provider, provider)} ({model_id})'


def general_chat_model(gemini_row):
    """The Gemini Flash row general chat uses: the configured Gemini model if it is a Flash model."""
    model_id = gemini_row['model_id'] if 'flash' in gemini_row['model_id'] else GENERAL_CHAT_FALLBACK_MODEL
    return {'provider': 'gemini', 'model_id': model_id, 'label': f'Gemini Flash ({model_id})'}


# --- Latest models -------------------------------------------------------------------------

_OPENAI_CHAT = re.compile(r'^(gpt-[45]|o[134]\b|o[134]-)')
_OPENAI_SKIP = ('audio', 'realtime', 'transcribe', 'tts', 'search', 'image', 'embedding', 'instruct',
                'codex', 'moderation', 'computer-use', 'deep-research')
_DATED = re.compile(r'-\d{4}-\d{2}-\d{2}$|-\d{8}$')
_GEMINI_SKIP = ('embedding', 'image', 'tts', 'live', 'audio', 'aqa', 'learnlm', 'robotics', 'computer-use', 'native')


def _openai_models():
    import openai
    from .ai_consumer_clients import lazy_provider_client
    client = lazy_provider_client('openai', openai.OpenAI, timeout=20)
    rows = [row for row in client.models.list()
            if _OPENAI_CHAT.match(row.id) and not _DATED.search(row.id) and not any(word in row.id for word in _OPENAI_SKIP)]
    rows.sort(key=lambda row: getattr(row, 'created', 0) or 0, reverse=True)
    return [row.id for row in rows]


def _anthropic_models():
    import anthropic
    from .ai_consumer_clients import project_key
    from .ai_credentials import resolve_provider_credential
    key = project_key('anthropic') or resolve_provider_credential('anthropic')[0]
    client = anthropic.Anthropic(api_key=key, timeout=20)
    try:
        rows = list(client.models.list(limit=100).data)
    finally:
        client.close()
    rows.sort(key=lambda row: str(getattr(row, 'created_at', '') or ''), reverse=True)
    return [row.id for row in rows]


def _gemini_version(name):
    found = re.search(r'gemini-(\d+(?:\.\d+)?)', name)
    return float(found.group(1)) if found else 0.0


def _gemini_models():
    from google import genai
    from .ai_consumer_clients import lazy_provider_client
    client = lazy_provider_client('gemini', genai.Client, http_options={'api_version': 'v1beta'})
    names = []
    for row in client.models.list(config={'page_size': 200}):
        name = (getattr(row, 'name', '') or '').removeprefix('models/')
        actions = getattr(row, 'supported_actions', None) or []
        if (name.startswith('gemini-') and 'generateContent' in actions
                and not any(word in name for word in _GEMINI_SKIP) and not re.search(r'-\d{3}$', name)):
            names.append(name)
    # Newest version first; stable before preview within a version.
    names.sort(key=lambda name: (-_gemini_version(name), 'preview' in name or 'exp' in name, name))
    return names


_LISTERS = {'openai': _openai_models, 'anthropic': _anthropic_models, 'gemini': _gemini_models}


def _catalog_slot(provider, keys):
    """Cache slot of a provider's list: its own per project-dedicated key (hashed), else the shared key's."""
    key = (keys or {}).get(provider)
    return f'{provider}:{hashlib.sha256(key.encode()).hexdigest()[:16]}' if key else provider


def latest_chat_models(ready_rows, keys=None):
    """Newest chat models per ready provider, each provider's configured model kept first.

    `ready_rows` are the organization's configured chat models (one per provider). A provider whose
    model list can't be read still offers its configured model. `keys` are a project's own keys
    ({provider: key}): its chats run on them, so its list is read with them too.
    """
    catalog = []
    for configured in ready_rows:
        provider = configured['provider']
        if provider not in CLOUD_PROVIDERS:
            continue
        slot = _catalog_slot(provider, keys)
        key = f'radai:chat-model-catalog:{slot}'
        ids = cache.get(key)
        if ids is None:
            try:
                with project_keys(keys):
                    ids = _LISTERS[provider]()[:PER_PROVIDER * 2]
                cache.set(key, ids, CATALOG_CACHE_SECONDS)
            except Exception as exc:  # noqa: BLE001 - a provider outage must not hide the others
                logger.warning('RADAI model catalog: %s list unavailable (%s)', provider, type(exc).__name__)
                ids = []
                cache.set(key, ids, 300)  # don't re-ask a failing provider on every chat request
                # Key-free reason, so the Models tab can say why only the configured model is offered.
                from .ai_workspace_views import failure_reason
                cache.set(f'radai:chat-model-catalog-error:{slot}', failure_reason(exc), 300)
        ordered = [configured['model_id']] + [model_id for model_id in ids if model_id != configured['model_id']]
        for index, model_id in enumerate(ordered[:PER_PROVIDER]):
            catalog.append({'provider': provider, 'model_id': model_id, 'label': model_label(provider, model_id),
                            'configured': index == 0})
    return catalog


PROVIDER_NAMES = {'anthropic': 'Claude', 'openai': 'OpenAI', 'gemini': 'Gemini'}


def provider_status(catalog, keys=None):
    """Why each cloud provider does or does not appear in the model list (never any key material).

    state: ready | not_set_up | no_key | disabled | key_disabled | storage | policy
    list_error: when only the configured model is offered because the provider's model list could not be read.
    """
    from .ai_credentials import AICredentialUnavailable, get_provider_configuration
    rows = []
    for provider in CLOUD_PROVIDERS:
        try:
            config = get_provider_configuration(provider)
        except AICredentialUnavailable:
            config = {}
        models = [row for row in catalog if row['provider'] == provider]
        if models:
            state = 'ready'
        elif not config.get('managed'):
            state = 'not_set_up'
        elif not config.get('key_configured'):
            state = 'no_key'
        elif not config.get('enabled'):
            state = 'disabled'
        elif not config.get('encryption_ready'):
            state = 'storage'
        elif not config.get('ready'):
            state = 'key_disabled'
        else:
            state = 'policy'  # set up and ready, but the organization's approved-model list leaves it out
        slot = _catalog_slot(provider, keys)
        listed = cache.get(f'radai:chat-model-catalog:{slot}')
        rows.append({'provider': provider, 'name': PROVIDER_NAMES[provider], 'state': state, 'models': len(models),
                     'configured_model': config.get('model') or '',
                     'list_error': cache.get(f'radai:chat-model-catalog-error:{slot}') if models and not listed else None})
    return rows


# --- Usage totals --------------------------------------------------------------------------

def _money(value):
    usd = Decimal(value or 0)
    return {'usd': str(usd.quantize(Decimal('0.0001'))), 'aed': str((usd * AED_PER_USD).quantize(Decimal('0.0001')))}


def usage_totals(messages):
    """Sum token counts and cost of saved assistant answers (cost is an estimate from list prices)."""
    def number(key, field):
        return Coalesce(Sum(Cast(KeyTextTransform(key, 'token_usage'), field)), 0, output_field=field)
    money = DecimalField(max_digits=20, decimal_places=6)
    totals = messages.filter(role='assistant').aggregate(
        input_tokens=number('input_tokens', IntegerField()),
        output_tokens=number('output_tokens', IntegerField()),
        cost=Coalesce(Sum(Cast(KeyTextTransform('cost_usd', 'token_usage'), money)), Decimal('0'), output_field=money),
    )
    return {'input_tokens': totals['input_tokens'], 'output_tokens': totals['output_tokens'],
            'total_tokens': totals['input_tokens'] + totals['output_tokens'],
            'answers': messages.filter(role='assistant').count(), 'cost': _money(totals['cost'])}
