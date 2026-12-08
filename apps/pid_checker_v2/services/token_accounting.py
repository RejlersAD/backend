"""Token & cost accounting for BYOK AI calls in P&ID Checker V2.

Every OpenAI / Anthropic call in this app funnels through here so we can
capture prompt/completion tokens, compute a USD cost, and persist a
per-run breakdown. Prices are the table at the top of the file.
"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ─── Soft-coded pricing (USD per 1M tokens) ───────────────────────────
# Standard list prices, read on 2026-12-08 from:
#   https://platform.claude.com/docs/en/about-claude/pricing
#   https://developers.openai.com/api/docs/pricing
#   https://ai.google.dev/gemini-api/docs/pricing
# A model name uses its own row, else the longest row it extends ('gpt-5-mini-2025-08-07' -> 'gpt-5-mini').
# 'cached': price of input served from the provider's cache (default: a tenth of input).
# Models marked "retired" are no longer listed by the provider and keep their last known price.
OPENAI_LONG = {'over': 272_000, 'input_x': 2, 'output_x': 1.5}      # the whole request, above this prompt size

MODEL_PRICING_PER_1M: dict[str, dict[str, Any]] = {
    # OpenAI
    'gpt-6.2-astra':         {'input': 8.00,  'output': 40.00, 'cached': 0.40, 'long': OPENAI_LONG},
    'gpt-6.2-sol':           {'input': 2.00,  'output': 10.00, 'cached': 0.10, 'long': OPENAI_LONG},
    'gpt-6.1-sol':           {'input': 2.00,  'output': 10.00, 'cached': 0.10, 'long': OPENAI_LONG},
    'gpt-6.1-terra':         {'input': 1.00,  'output': 5.00,  'cached': 0.05, 'long': OPENAI_LONG},
    'gpt-6-astra':           {'input': 10.00, 'output': 50.00, 'long': OPENAI_LONG},
    'gpt-6-sol':             {'input': 2.00,  'output': 10.00, 'long': OPENAI_LONG},
    'gpt-6-luna':            {'input': 0.10,  'output': 0.50,  'long': OPENAI_LONG},
    'gpt-5.6-sol':           {'input': 5.00,  'output': 30.00, 'long': OPENAI_LONG},
    'gpt-5.6-terra':         {'input': 2.00,  'output': 12.00, 'long': OPENAI_LONG},
    'gpt-5.6-luna':          {'input': 0.20,  'output': 1.20,  'long': OPENAI_LONG},
    'gpt-5.5':               {'input': 5.00,  'output': 30.00, 'long': OPENAI_LONG},
    'gpt-5.5-pro':           {'input': 30.00, 'output': 180.00, 'cached': 30.00, 'long': OPENAI_LONG},
    'gpt-5.4':               {'input': 2.50,  'output': 15.00, 'long': OPENAI_LONG},
    'gpt-5.4-pro':           {'input': 30.00, 'output': 180.00, 'cached': 30.00, 'long': OPENAI_LONG},
    'gpt-5.4-mini':          {'input': 0.75,  'output': 4.50},
    'gpt-5.4-nano':          {'input': 0.20,  'output': 1.25},
    'gpt-5.2':               {'input': 1.75,  'output': 14.00},
    'gpt-5.2-pro':           {'input': 21.00, 'output': 168.00, 'cached': 21.00},
    'gpt-5.1':               {'input': 1.25,  'output': 10.00},
    'gpt-5':                 {'input': 1.25,  'output': 10.00},
    'gpt-5-pro':             {'input': 15.00, 'output': 120.00, 'cached': 15.00},
    'gpt-5-mini':            {'input': 0.25,  'output': 2.00},
    'gpt-5-nano':            {'input': 0.05,  'output': 0.40},
    'gpt-4.1':               {'input': 2.00,  'output': 8.00,  'cached': 0.50},
    'gpt-4.1-mini':          {'input': 0.40,  'output': 1.60,  'cached': 0.10},
    'gpt-4.1-nano':          {'input': 0.10,  'output': 0.40,  'cached': 0.025},  # retired
    'gpt-4o':                {'input': 2.50,  'output': 10.00, 'cached': 1.25},
    'gpt-4o-mini':           {'input': 0.15,  'output': 0.60,  'cached': 0.075},
    'gpt-4-turbo':           {'input': 10.00, 'output': 30.00},  # retired
    'gpt-4-vision-preview':  {'input': 10.00, 'output': 30.00},  # retired
    'o3':                    {'input': 2.00,  'output': 8.00,  'cached': 0.50},
    'o3-pro':                {'input': 20.00, 'output': 80.00, 'cached': 20.00},
    'o4-mini':               {'input': 1.10,  'output': 4.40,  'cached': 0.275},  # retired

    # Anthropic Claude (cache writes cost 1.25x input)
    'claude-fable-5-2':      {'input': 8.00,  'output': 40.00, 'cached': 0.20},
    'claude-mythos-5-2':     {'input': 8.00,  'output': 40.00, 'cached': 0.20},
    'claude-fable-5-1':      {'input': 10.00, 'output': 50.00, 'cached': 0.25},
    'claude-mythos-5-1':     {'input': 10.00, 'output': 50.00, 'cached': 0.25},
    'claude-fable-5':        {'input': 10.00, 'output': 50.00},
    'claude-mythos-5':       {'input': 10.00, 'output': 50.00},
    'claude-opus-5-5':       {'input': 4.00,  'output': 20.00, 'cached': 0.20},
    'claude-opus-5':         {'input': 5.00,  'output': 25.00},
    'claude-opus-4-8':       {'input': 5.00,  'output': 25.00},
    'claude-opus-4-7':       {'input': 5.00,  'output': 25.00},
    'claude-opus-4-6':       {'input': 5.00,  'output': 25.00},
    'claude-opus-4-5':       {'input': 5.00,  'output': 25.00},
    'claude-opus-4':         {'input': 15.00, 'output': 75.00},
    'claude-sonnet-5-5':     {'input': 2.00,  'output': 10.00, 'cached': 0.10},
    'claude-sonnet-5':       {'input': 2.00,  'output': 10.00},
    'claude-sonnet-4':       {'input': 3.00,  'output': 15.00},  # 4, 4.5 and 4.6
    'claude-haiku-5-5':      {'input': 0.10,  'output': 0.50,
                              'long': {'over': 100_000, 'input_x': 5, 'output_x': 5}},
    'claude-haiku-4':        {'input': 1.00,  'output': 5.00},
    'claude-3-5-sonnet-20241022': {'input': 3.00,  'output': 15.00},  # retired
    'claude-3-5-haiku-20241022':  {'input': 0.80,  'output': 4.00},   # retired
    'claude-3-opus-20240229':     {'input': 15.00, 'output': 75.00},  # retired

    # Google Gemini (output includes thinking tokens)
    'gemini-4-carbon':        {'input': 4.00,  'output': 20.00, 'cached': 0.20},
    'gemini-4-argon':         {'input': 4.00,  'output': 20.00, 'cached': 0.20},
    'gemini-4-neon':          {'input': 3.00,  'output': 15.00, 'cached': 0.15},
    'gemini-4-hydrogen':      {'input': 1.50,  'output': 7.50,  'cached': 0.075},
    # Half price through 31 December 2026.
    'gemini-3.8-flash':       {'input': 0.75,  'output': 3.75,  'from': ('2027-01-01', {'input': 1.50, 'output': 7.50})},
    'gemini-3.6-flash':       {'input': 0.75,  'output': 3.75,  'from': ('2027-01-01', {'input': 1.50, 'output': 7.50})},
    'gemini-3.5-flash-lite':  {'input': 0.30,  'output': 2.50},
    'gemini-3.1-flash-lite':  {'input': 0.25,  'output': 1.50},
    'gemini-3.1-pro':         {'input': 2.00,  'output': 12.00, 'long': {'over': 200_000, 'input_x': 2, 'output_x': 1.5}},
    'gemini-3-pro':           {'input': 2.00,  'output': 12.00},
    'gemini-3-flash':         {'input': 0.50,  'output': 3.00},
    'gemini-2.5-pro':         {'input': 1.25,  'output': 10.00},  # retired
    'gemini-2.5-flash':       {'input': 0.30,  'output': 2.50},   # retired
    'gemini-2.5-flash-lite':  {'input': 0.10,  'output': 0.40},
}

# A model with no row (usually a brand-new one): a typical current price for its provider, so a budget
# still counts it. Add a row above when the provider publishes the price.
PROVIDER_DEFAULT_PRICING: dict[str, dict[str, float]] = {
    'openai': {'input': 2.50,  'output': 10.00},
    'claude': {'input': 3.00,  'output': 15.00},
    'anthropic': {'input': 3.00,  'output': 15.00},
    'gemini': {'input': 1.50,  'output': 7.50},
}

PER_MILLION = Decimal('1000000')


# ─── SDK-response readers ─────────────────────────────────────────────
def read_openai_usage(resp: Any) -> tuple[int, int]:
    """Return (input_tokens, output_tokens) from an OpenAI ChatCompletion."""
    usage = getattr(resp, 'usage', None)
    if usage is None:
        return (0, 0)
    return (
        int(getattr(usage, 'prompt_tokens', 0) or 0),
        int(getattr(usage, 'completion_tokens', 0) or 0),
    )


def read_claude_usage(resp: Any) -> tuple[int, int]:
    """Return (input_tokens, output_tokens) from an Anthropic Messages resp."""
    usage = getattr(resp, 'usage', None)
    if usage is None:
        return (0, 0)
    return (
        int(getattr(usage, 'input_tokens', 0) or 0),
        int(getattr(usage, 'output_tokens', 0) or 0),
    )


def _count(source: Any, name: str) -> int:
    value = getattr(source, name, 0)
    return value if isinstance(value, int) and value > 0 else 0


def read_cache_usage(resp: Any) -> tuple[int, int]:
    """Return (tokens read from the provider's cache, tokens written to it) for an OpenAI, Claude or Gemini response."""
    meta = getattr(resp, 'usage_metadata', None)
    if meta is not None and getattr(resp, 'usage', None) is None:
        return _count(meta, 'cached_content_token_count'), 0
    usage = getattr(resp, 'usage', None)
    details = getattr(usage, 'prompt_tokens_details', None) or getattr(usage, 'input_tokens_details', None)
    return (_count(usage, 'cache_read_input_tokens') or _count(details, 'cached_tokens'),
            _count(usage, 'cache_creation_input_tokens') or _count(details, 'cache_write_tokens'))


def read_gemini_usage(resp: Any) -> tuple[int, int]:
    """Return (input_tokens, output_tokens); thinking is billed as output but reported apart from the answer."""
    meta = getattr(resp, 'usage_metadata', None)
    return _count(meta, 'prompt_token_count'), _count(meta, 'candidates_token_count') + _count(meta, 'thoughts_token_count')


def read_claude_thinking_tokens(resp: Any) -> int | None:
    """Return the thinking-token count from an Anthropic Messages resp, or
    None if unavailable (older SDK/API response with no output_tokens_details
    breakdown — never an error, just nothing to report).

    usage.output_tokens is the inclusive total (thinking + visible answer);
    output_tokens_details.thinking_tokens is the portion of that total spent
    on internal reasoning — this is what actually tells us whether a
    thinking budget is being respected in practice, not just the combined
    total read_claude_usage() already reports.
    """
    usage = getattr(resp, 'usage', None)
    if usage is None:
        return None
    details = getattr(usage, 'output_tokens_details', None)
    if details is None:
        return None
    val = getattr(details, 'thinking_tokens', None)
    return int(val) if val is not None else None


# ─── Pricing lookup ───────────────────────────────────────────────────
def price_lookup(provider: str, model_name: str, prompt_tokens: int = 0, on: Optional[date] = None) -> dict[str, float]:
    """Return {'input', 'output', 'cached'} in USD per 1M tokens for a model.

    Lookup order: MODEL_PRICING_PER_1M (exact, then longest known prefix) -> PROVIDER_DEFAULT_PRICING.
    `prompt_tokens` applies a provider's long-prompt price; `on` (default today) a price that changes on a date.
    Never raises.
    """
    name = model_name or ''
    # Longest known prefix: 'gemini-2.5-flash-preview-09' -> 'gemini-2.5-flash'.
    family = name if name in MODEL_PRICING_PER_1M else max(
        (key for key in MODEL_PRICING_PER_1M if name.startswith(key + '-')), key=len, default=None)
    row = MODEL_PRICING_PER_1M[family] if family else PROVIDER_DEFAULT_PRICING.get(provider, {'input': 0.0, 'output': 0.0})
    if 'from' in row and (on or date.today()).isoformat() >= row['from'][0]:
        row = {**row, **row['from'][1]}
    price = {'input': row['input'], 'output': row['output'], 'cached': row.get('cached', row['input'] / 10)}
    long = row.get('long')
    if long and prompt_tokens > long['over']:
        price = {'input': price['input'] * long['input_x'], 'output': price['output'] * long['output_x'],
                 'cached': price['cached'] * long['input_x']}
    return price


def compute_cost_usd(provider: str, model_name: str, input_tokens: int, output_tokens: int,
                     cached_tokens: int = 0, cache_write_tokens: int = 0) -> Decimal:
    """Cost of one call. `input_tokens` is as the provider reports it: Claude leaves cached text out of it,
    OpenAI and Gemini include it."""
    if provider in ('claude', 'anthropic'):
        plain, prompt = input_tokens, input_tokens + cached_tokens + cache_write_tokens
    else:
        plain, prompt = max(input_tokens - cached_tokens - cache_write_tokens, 0), input_tokens
    p = {key: Decimal(str(value)) for key, value in price_lookup(provider, model_name, prompt).items()}
    total = (plain * p['input'] + cached_tokens * p['cached'] + cache_write_tokens * p['input'] * Decimal('1.25')
             + output_tokens * p['output'])
    return (total / PER_MILLION).quantize(Decimal('0.000001'))


# ─── Meter ────────────────────────────────────────────────────────────
class UsageMeter:
    """Accumulator threaded through every AI call in a single logical run."""

    def __init__(self, feature: str = ''):
        self.feature = feature
        self._rows: list[dict[str, Any]] = []

    def add(self, provider: str, model: str, input_tokens: int,
            output_tokens: int, feature: str = '', cached_tokens: int = 0,
            cache_write_tokens: int = 0) -> None:
        if not provider or not model:
            return
        self._rows.append({
            'provider': provider,
            'model': model,
            'input_tokens': int(input_tokens or 0),
            'output_tokens': int(output_tokens or 0),
            'feature': feature or self.feature,
            'cached_tokens': int(cached_tokens or 0),
            'cache_write_tokens': int(cache_write_tokens or 0),
        })

    def summary(self) -> dict[str, Any]:
        by_model: dict[tuple, dict[str, Any]] = {}
        total_in = 0
        total_out = 0
        total_cost = Decimal('0')
        for r in self._rows:
            k = (r['provider'], r['model'])
            slot = by_model.setdefault(k, {
                'provider': r['provider'],
                'model': r['model'],
                'calls': 0,
                'input_tokens': 0,
                'output_tokens': 0,
                'cost_usd': Decimal('0'),
            })
            slot['calls'] += 1
            slot['input_tokens'] += r['input_tokens']
            slot['output_tokens'] += r['output_tokens']
            cost = compute_cost_usd(
                r['provider'], r['model'], r['input_tokens'], r['output_tokens'],
                r['cached_tokens'], r['cache_write_tokens'],
            )
            slot['cost_usd'] += cost
            total_in += r['input_tokens']
            total_out += r['output_tokens']
            total_cost += cost
        return {
            'calls': len(self._rows),
            'input_tokens': total_in,
            'output_tokens': total_out,
            'total_tokens': total_in + total_out,
            'cost_usd': str(total_cost.quantize(Decimal('0.000001'))),
            'by_model': [
                {**v, 'cost_usd': str(v['cost_usd'].quantize(Decimal('0.000001')))}
                for v in by_model.values()
            ],
        }

    def is_empty(self) -> bool:
        return not self._rows
