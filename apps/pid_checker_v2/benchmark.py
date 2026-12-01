"""Phase 0 accuracy benchmark: score each P&ID extraction engine, and pairs of engines, against a golden set.

Golden set = a JSON manifest of cases. Each case is one P&ID PDF plus the engineer-verified lists for it, in the
project's normal Excel formats (read by the same parsers the P&ID checker already uses):

    {"name": "Pilot golden set", "cases": [
        {"id": "phase2-new", "pdf": "P&ID.pdf",
         "line_list": "Line_list.xlsx", "equipment_list": "Equipment_List.xlsx",
         "instrument_index": "Instrument_Index.xlsx", "verified_by": "A. Engineer", "notes": ""}]}

Paths are relative to the manifest. A case may give any of the three lists; only those are scored.

Engines (all existing code, nothing re-implemented here):
    radai_text      - line tags from the drawing's text layer, then OCR (line_tag_extractor); line list only
    vision:<p>      - AI vision extractors for line / equipment / instrument tags, p = gemini | claude | openai

Scores per case, deliverable and engine: found, true / false positives, missed, precision (nothing invented),
recall (nothing missed), F1, and cost. For every pair of engines the reconciliation is scored too:
    agreed  (found by both = auto-accepted)  -> precision of what would be accepted without review
    union   (found by either)                -> recall if a reviewer resolves every disagreement
    review  (found by only one)              -> share of rows a person must look at
"""
from __future__ import annotations

import json
import time
from decimal import Decimal
from itertools import combinations
from pathlib import Path

DELIVERABLES = {
    # deliverable: (manifest key, parser, vision extractor, engines that support it)
    'line': ('line_list', 'parse_line_list', 'extract_line_tags_via_vision'),
    'equipment': ('equipment_list', 'parse_equipment_list', 'extract_equipment_tags_via_vision'),
    'instrument': ('instrument_index', 'parse_instrument_index', 'extract_instrument_tags_via_vision'),
}
PARSER_MODULES = {'parse_line_list': 'line_list_parser', 'parse_equipment_list': 'equipment_list_parser',
                  'parse_instrument_index': 'instrument_index_parser'}
EXTRACTOR_MODULES = {'extract_line_tags_via_vision': 'vision_extractor',
                     'extract_equipment_tags_via_vision': 'equipment_vision_extractor',
                     'extract_instrument_tags_via_vision': 'instrument_vision_extractor'}


def normalize(tag) -> str:
    """The P&ID checker's shared tag key, applied to both sides (golden and extracted)."""
    from apps.pid_verification_v2.services.comparison_engine import normalize_tag
    return normalize_tag(tag) if tag else ''


def _service(name):
    import importlib
    return importlib.import_module(f'apps.pid_checker_v2.services.{name}')


# ---------------------------------------------------------------- golden set
def load_manifest(path):
    path = Path(path)
    data = json.loads(path.read_text(encoding='utf-8'))
    cases = []
    for case in data.get('cases', []):
        resolved = {'id': case['id'], 'pdf': path.parent / case['pdf'], 'verified_by': case.get('verified_by', ''),
                    'notes': case.get('notes', ''), 'lists': {}}
        for deliverable, (key, _parser, _extractor) in DELIVERABLES.items():
            if case.get(key):
                resolved['lists'][deliverable] = path.parent / case[key]
        cases.append(resolved)
    return {'name': data.get('name', path.stem), 'cases': cases}


def golden_tags(deliverable, file_path) -> set[str]:
    _key, parser, _extractor = DELIVERABLES[deliverable]
    parsed = getattr(_service(PARSER_MODULES[parser]), parser)(Path(file_path).read_bytes(), Path(file_path).name)
    return {normalize(row.get('tag')) for row in parsed.get('rows', []) if normalize(row.get('tag'))}


# ---------------------------------------------------------------- engines
def run_engine(engine, deliverable, pdf_bytes):
    """{'tags': set, 'cost_usd': Decimal, 'seconds': float, 'error': str}."""
    started = time.monotonic()
    try:
        if engine == 'radai_text':
            if deliverable != 'line':
                return None  # the text/OCR engine only reads line tags
            tags = {normalize(t.tag) for t in _service('line_tag_extractor').extract_line_tags(pdf_bytes)}
            cost = Decimal('0')
        elif engine.startswith('vision:'):
            provider = engine.split(':', 1)[1]
            _key, _parser, extractor = DELIVERABLES[deliverable]
            from apps.core.ai_consumer_clients import provider_api_key
            api_key = provider_api_key(provider)
            if not api_key:
                return {'tags': set(), 'cost_usd': Decimal('0'), 'seconds': 0.0,
                        'error': f'No working {provider} key (AI Keys & Budgets)'}
            result = getattr(_service(EXTRACTOR_MODULES[extractor]), extractor)(pdf_bytes, provider, api_key)
            tags = {normalize(t.get('tag')) for t in result.get('tags', []) if normalize(t.get('tag'))}
            cost = Decimal(str((result.get('token_usage') or {}).get('total_cost_usd')
                               or (result.get('token_usage') or {}).get('cost_usd') or 0))
        else:
            raise ValueError(f'Unknown engine {engine}')
        return {'tags': {t for t in tags if t}, 'cost_usd': cost, 'seconds': round(time.monotonic() - started, 1), 'error': ''}
    except Exception as exc:  # noqa: BLE001 - one failing engine must not stop the benchmark
        return {'tags': set(), 'cost_usd': Decimal('0'), 'seconds': round(time.monotonic() - started, 1),
                'error': f'{type(exc).__name__}: {str(exc)[:200]}'}


# ---------------------------------------------------------------- scoring (pure, unit-tested)
def score(found: set[str], golden: set[str]) -> dict:
    tp = len(found & golden)
    precision = tp / len(found) if found else None
    recall = tp / len(golden) if golden else None
    f1 = (2 * precision * recall / (precision + recall)) if precision and recall else 0.0
    return {'golden': len(golden), 'found': len(found), 'true_positive': tp, 'false_positive': len(found - golden),
            'missed': len(golden - found), 'precision': _r(precision), 'recall': _r(recall), 'f1': _r(f1),
            'missed_sample': sorted(golden - found)[:15], 'invented_sample': sorted(found - golden)[:15]}


def score_pair(a: set[str], b: set[str], golden: set[str]) -> dict:
    agreed, union = a & b, a | b
    return {'agreed': score(agreed, golden), 'union': score(union, golden),
            'review_share': _r(len(union - agreed) / len(union)) if union else None}


def _r(value):
    return None if value is None else round(value, 4)


# ---------------------------------------------------------------- run
def run(manifest_path, engines, deliverables=None, log=print):
    manifest = load_manifest(manifest_path)
    report = {'name': manifest['name'], 'engines': engines, 'started_at': time.strftime('%Y-%m-%d %H:%M'), 'cases': []}
    for case in manifest['cases']:
        pdf_bytes = Path(case['pdf']).read_bytes()
        case_report = {'id': case['id'], 'verified_by': case['verified_by'], 'deliverables': {}}
        for deliverable, list_path in case['lists'].items():
            if deliverables and deliverable not in deliverables:
                continue
            golden = golden_tags(deliverable, list_path)
            results = {}
            for engine in engines:
                log(f'  {case["id"]} · {deliverable} · {engine} …')
                outcome = run_engine(engine, deliverable, pdf_bytes)
                if outcome is not None:
                    results[engine] = outcome
            engine_scores = {name: {**score(r['tags'], golden), 'cost_usd': str(r['cost_usd']), 'seconds': r['seconds'],
                                    'error': r['error']} for name, r in results.items()}
            usable = [name for name, r in results.items() if not r['error']]
            pairs = {f'{a} + {b}': score_pair(results[a]['tags'], results[b]['tags'], golden)
                     for a, b in combinations(usable, 2)}
            case_report['deliverables'][deliverable] = {'golden': len(golden), 'engines': engine_scores, 'pairs': pairs}
        report['cases'].append(case_report)
    report['totals'] = totals(report)
    return report


def totals(report):
    """Micro-averaged scores per deliverable and engine / pair across all cases."""
    sums = {}
    for case in report['cases']:
        for deliverable, block in case['deliverables'].items():
            for name, s in block['engines'].items():
                slot = sums.setdefault(deliverable, {}).setdefault(name, {'tp': 0, 'found': 0, 'golden': 0, 'cost': Decimal('0')})
                slot['tp'] += s['true_positive']; slot['found'] += s['found']; slot['golden'] += s['golden']
                slot['cost'] += Decimal(s['cost_usd'])
            for name, p in block['pairs'].items():
                slot = sums.setdefault(deliverable, {}).setdefault(name, {'tp': 0, 'found': 0, 'golden': 0, 'cost': Decimal('0'),
                                                                         'union_tp': 0, 'review': []})
                slot['tp'] += p['agreed']['true_positive']; slot['found'] += p['agreed']['found']
                slot['golden'] += p['agreed']['golden']; slot['union_tp'] += p['union']['true_positive']
                slot['review'].append(p['review_share'] or 0)
    out = {}
    for deliverable, rows in sums.items():
        for name, s in rows.items():
            row = {'precision': _r(s['tp'] / s['found']) if s['found'] else None,
                   'recall': _r(s['tp'] / s['golden']) if s['golden'] else None, 'cost_usd': str(s['cost'])}
            if 'union_tp' in s:
                row = {'agreed_precision': row['precision'], 'agreed_recall': row['recall'],
                       'union_recall': _r(s['union_tp'] / s['golden']) if s['golden'] else None,
                       'review_share': _r(sum(s['review']) / len(s['review'])) if s['review'] else None}
            out.setdefault(deliverable, {})[name] = row
    return out


def write_excel(report, path):
    import openpyxl
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = 'Summary'
    sheet.append(['Deliverable', 'Engine / pair', 'Precision', 'Recall', 'Union recall', 'Review share', 'Cost USD'])
    for deliverable, rows in report['totals'].items():
        for name, row in rows.items():
            sheet.append([deliverable, name, row.get('precision', row.get('agreed_precision')),
                          row.get('recall', row.get('agreed_recall')), row.get('union_recall'), row.get('review_share'),
                          float(row['cost_usd']) if 'cost_usd' in row else None])
    detail = book.create_sheet('Per case')
    detail.append(['Case', 'Deliverable', 'Engine', 'Golden', 'Found', 'TP', 'Invented', 'Missed', 'Precision', 'Recall',
                   'F1', 'Cost USD', 'Seconds', 'Error', 'Missed (sample)', 'Invented (sample)'])
    for case in report['cases']:
        for deliverable, block in case['deliverables'].items():
            for name, s in block['engines'].items():
                detail.append([case['id'], deliverable, name, s['golden'], s['found'], s['true_positive'], s['false_positive'],
                               s['missed'], s['precision'], s['recall'], s['f1'], float(s['cost_usd']), s['seconds'],
                               s['error'], ', '.join(s['missed_sample']), ', '.join(s['invented_sample'])])
    book.save(path)
