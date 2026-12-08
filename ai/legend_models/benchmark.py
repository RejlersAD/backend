"""One test for every model family, applied the same way to a new model and to the one in use.

Training metrics are measured on data the model generated for itself, so they cannot decide a release.
evaluate() returns {check: 0..1}; score() turns the checks into the single number the gate uses.
"""
from __future__ import annotations

import io
import json
import random
from pathlib import Path

from . import config

GOLDEN = json.loads((Path(__file__).parent / 'golden.json').read_text(encoding='utf-8'))
SEED = 20261208  # never the training seed


def _tags(model, entries, per_scheme=300):
    """Share of fresh generated tags whose every segment is labelled right, per numbering scheme."""
    from .models.numbering import _sample_value
    rng, checks, routed = random.Random(SEED), {}, []
    for entry in entries:
        field_map, right = entry.get('field_map', {}), 0
        for _ in range(per_scheme):
            chosen = [s for s in entry['scheme']['segments'] if not s.get('optional') or rng.random() < 0.5]
            answer = model.predict_tag(entry['scheme']['separator'].join(_sample_value(s, rng) for s in chosen))
            right += answer['fields'] == [field_map.get(s['field_key'], s['field_key']) for s in chosen]
            if 'scheme' in answer:
                routed.append(answer['scheme'] == entry['key'])
        checks[f'tags_{entry["key"]}'] = right / per_scheme
    if routed:
        checks['scheme_choice'] = sum(routed) / len(routed)
    return checks


def _glyphs(model, grid):
    """The legend's own symbols, redrawn the way they differ on a drawing. None of these variants is trained on."""
    from PIL import Image, ImageFilter
    from .models.symbols import extract_symbol_pairs, open_glyph

    def moved(im):
        space = int(max(im.size) * 0.4)
        canvas = Image.new('L', (im.width + space, im.height + space), 255)
        canvas.paste(im, (space // 3, space // 2))
        return canvas

    variants = {
        'turned_7': lambda im: im.rotate(7, fillcolor=255, expand=True),
        'turned_minus_3': lambda im: im.rotate(-3, fillcolor=255, expand=True),
        'moved': moved,
        'thicker_lines': lambda im: im.filter(ImageFilter.MinFilter(3)),
        'half_size': lambda im: im.resize((max(im.width // 2, 8), max(im.height // 2, 8)), Image.BILINEAR),
    }
    pairs = [(open_glyph(image.data), text) for image, text in extract_symbol_pairs(grid)]
    if len({text for _, text in pairs}) < 2:
        return {}  # one symbol is always "right": nothing to measure
    checks = {}
    for name, change in variants.items():
        right = 0
        for image, text in pairs:
            buffer = io.BytesIO()
            change(image).save(buffer, 'PNG')
            right += model.predict_symbol(buffer.getvalue())['description'] == text
        checks[name] = right / len(pairs)
    return checks


def evaluate(model, key, grid=None, schemes=None) -> dict[str, float]:
    if model.format_type == config.FORMAT_COMBINED:
        checks = _tags(model, schemes)
    elif model.format_type == config.FORMAT_NUMBERING:
        from .models.numbering import parse_numbering_scheme
        checks = _tags(model, [{'key': key, 'scheme': parse_numbering_scheme(grid)}])
    elif model.format_type == config.FORMAT_SYMBOLS:
        checks = _glyphs(model, grid)
    elif model.format_type == config.FORMAT_MATRIX:
        from .models.matrix import holdout, parse_matrix
        _, _, combos, valid = holdout(parse_matrix(grid), config.MODEL_PARAMS[config.FORMAT_MATRIX])
        checks = {'letter_combinations': float(model.pipeline.score(combos, valid))}
    else:
        checks = {}
    if key in GOLDEN:
        rows = GOLDEN[key]
        checks['real_formats'] = sum(model.predict_tag(row['tag'])['fields'] == row['fields'] for row in rows) / len(rows)
    return {name: round(value, 4) for name, value in checks.items()}


def score(format_type: str, checks: dict[str, float]) -> float | None:
    """Numbering models are as good as their worst check; symbol variants are averaged."""
    if not checks:
        return None
    values = list(checks.values())
    return round(sum(values) / len(values) if format_type == config.FORMAT_SYMBOLS else min(values), 4)


def decide(format_type: str, new: dict, current: dict | None) -> tuple[str, str]:
    """('promote' | 'keep' | 'block', reason). `new` and `current` are check results of the same test."""
    gate = config.GATES[format_type]
    new_score, current_score = score(format_type, new), score(format_type, current or {})
    if new_score is None:
        return 'block', 'nothing to measure (needs at least two symbols)'
    approved = current_score is not None and current_score >= gate['minimum']
    worse = [name for name, value in (current or {}).items() if name in new and new[name] < value - gate['allowed_drop']]
    if new_score >= gate['minimum']:
        if current_score is None:
            return 'promote', f'first approved model, {new_score:.2f}'
        if new_score > current_score + config.MIN_GAIN and not worse:
            return 'promote', f'{new_score:.2f}, was {current_score:.2f}'
    if approved:
        return 'keep', f'{current_score:.2f} in use, new {new_score:.2f}' + (f', worse on {", ".join(worse)}' if worse else '')
    if new_score >= gate['minimum']:
        return 'block', f'worse than the current model on {", ".join(worse)}' if worse else 'no real gain over the current model'
    return 'block', f'{new_score:.2f} is below the minimum {gate["minimum"]:.2f}'
