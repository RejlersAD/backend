"""Train every legend model into a staging folder and test it next to the model in use.

Nothing is released or registered here: orchestrate.py does that, and runs this file inside the backend's own
Docker image, so models are trained and tested with the library versions that will load them.

    python -m ai.legend_models.train --out /staging [--only valve line_list]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from pathlib import Path

from . import benchmark, config, formats
from .models import MODEL_REGISTRY
from .models.numbering import CombinedNumberingModel, parse_numbering_scheme
from .workbook import extract_workbook

logger = logging.getLogger('legend_models.train')


def _load(folder: Path):
    meta = json.loads((folder / 'meta.json').read_text(encoding='utf-8'))
    return MODEL_REGISTRY[meta['format_type']].load(folder)


def _schemes(spec: dict, grids: dict) -> list[dict]:
    rows = []
    for source in spec['sources']:
        if 'scheme' in source:  # defined in config, not in a workbook
            scheme = source['scheme']
            rows.append({'key': scheme['key'], 'title': scheme['title'], 'field_map': {},
                         'scheme': {name: scheme[name] for name in ('example', 'separator', 'segments')}})
            continue
        name = Path(source['workbook']).name
        grid = grids.get((name, source['sheet']))
        if grid is None:
            raise ValueError(f"sheet {source['sheet']!r} not found in {name}")
        rows.append({'key': grid.key, 'title': grid.title, 'scheme': parse_numbering_scheme(grid),
                     'field_map': spec.get('field_map', {}).get(grid.title, {})})
    return rows


def train_one(key: str, title: str, fit, format_type: str, out: Path, **test) -> dict:
    """Fit, save, reload from disk and test; then test the model in use the same way."""
    started = time.time()
    model = MODEL_REGISTRY[format_type]()
    training = fit(model)
    folder = out / key / config.EXPORT_DIRNAME
    model.save(folder)
    new = benchmark.evaluate(_load(folder), key, **test)
    current, problem = None, ''
    in_use = config.WORK_DIR / key / config.EXPORT_DIRNAME
    if (in_use / 'meta.json').exists():
        try:
            current = benchmark.evaluate(_load(in_use), key, **test)
        except Exception as exc:  # noqa: BLE001 - a model that cannot answer the test is not an incumbent
            problem = f'{type(exc).__name__}: {exc}'
    decision, reason = benchmark.decide(format_type, new, current)
    return {'key': key, 'title': title, 'format': format_type, 'new': new, 'current': current, 'current_problem': problem,
            'score': benchmark.score(format_type, new), 'current_score': benchmark.score(format_type, current or {}),
            'decision': decision, 'reason': reason, 'seconds': round(time.time() - started, 2),
            'training': {name: value for name, value in training.items() if isinstance(value, (int, float))}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--workbooks', nargs='+', default=config.DEFAULT_WORKBOOKS)
    parser.add_argument('--only', nargs='*', default=None, help='model keys, e.g. valve line_list')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(message)s')

    import sklearn
    grids = {(Path(book).name, grid.title): grid for book in args.workbooks for grid in extract_workbook(book)}
    jobs = []
    for grid in grids.values():
        if config.sheet_enabled(grid.title):
            kind = formats.detect_format(grid).format_type
            jobs.append((grid.key, grid.title, kind, lambda model, g=grid, k=kind: model.fit(g, config.MODEL_PARAMS[k]),
                         lambda g=grid: {'grid': g}))
    for key, spec in config.COMBINED_MODELS.items():
        params = {**config.MODEL_PARAMS[config.FORMAT_NUMBERING], **spec.get('params', {})}
        jobs.append((key, spec['description'], config.FORMAT_COMBINED,
                     lambda model, s=spec, p=params: CombinedNumberingModel.fit_schemes(model, _schemes(s, grids), p),
                     lambda s=spec: {'schemes': _schemes(s, grids)}))

    models, failures = [], []
    for key, title, kind, fit, test in jobs:
        if args.only and key not in args.only:
            continue
        try:
            models.append(train_one(key, title, fit, kind, args.out, **test()))
            logger.info('%-32s %-8s %s', key, models[-1]['decision'], models[-1]['reason'])
        except Exception as exc:  # noqa: BLE001 - one bad sheet must not stop the others
            logger.exception('%s failed', key)
            failures.append({'key': key, 'error': f'{type(exc).__name__}: {exc}'})
    result = {
        'models': models, 'failures': failures,
        'environment': {'python': sys.version.split()[0], 'scikit-learn': sklearn.__version__},
        'workbooks': {Path(book).name: hashlib.sha256(Path(book).read_bytes()).hexdigest() for book in args.workbooks},
    }
    (args.out / 'results.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    return 0 if models and not failures else 1


if __name__ == '__main__':
    sys.exit(main())
