"""Primavera P6 schedule (.xer) -> engineering register: read the schedule, match it to deliverables, propose dates.

A P6 engineering schedule usually models each deliverable as a WBS node whose activities are its issue steps
(Issued for Company Review, Company Comments, Issue for Approval, Company Approval, Issue for Design...). Other
schedules put one activity per deliverable. Both are handled:

* WBS nodes whose activities are mostly issue steps become one schedule item named after the WBS node;
  every other activity is a schedule item of its own.
* Items are matched to register rows by Doc ID when the schedule carries it (activity ID, name or WBS code), and
  otherwise by meaning: engineering abbreviations are expanded (MR, TBE, GA, P&ID, MTO...), words are compared
  as stems, the title's character similarity is added, and the WBS discipline must agree with the row's.
  Each item and each row is used at most once, best matches first.
* For a matched row the schedule proposes planned start (earliest activity), planned finish (the IFR step, as
  the register counts a deliverable late when it is not issued for review by then), the actual issue date and a
  status that only ever moves forward. Nothing is written until a person applies the rows they accept.
"""
import re
from datetime import datetime
from functools import lru_cache
from difflib import SequenceMatcher

from django.conf import settings
from django.db import transaction
from rest_framework.exceptions import ValidationError

from .register_models import EARNED, OUT_OF_SCOPE, EngineeringDeliverable

MAX_XER_BYTES = getattr(settings, 'REGISTER_XER_MAX_BYTES', 25 * 1024 * 1024)
MIN_SCORE = getattr(settings, 'REGISTER_XER_MIN_SCORE', 0.6)       # below this a pair is not proposed
AUTO_SELECT_SCORE = getattr(settings, 'REGISTER_XER_AUTO_SELECT', 0.75)  # pre-ticked in the review at or above this
APPLY_FIELDS = ('planned_start', 'planned_finish', 'actual_issue', 'status')
SKIP_TASK_TYPES = {'TT_WBS', 'TT_LOE'}

# Issue steps, most advanced first: the register status a completed step stands for.
STEP_STATUS = (
    ('ifc', re.compile(r'issued? for (design|construction)|\b(ifc|afc|ifd|afd)\b', re.I)),
    ('ifa', re.compile(r'issued? for approval|\bifa\b', re.I)),
    ('ifr', re.compile(r'(issued?|submi\w*) for (company |client )?review|\bifr\b', re.I)),
)
STEP_WORDS = re.compile(r'\b(issue|issued|approval|approve|comments?|review|rfq|receipt|reciept|quotes?|offer|'
                        r'prepar\w*|draft|ifr|ifa|ifc|ifd|afc|idc|submi\w*|incorporat\w*|response)\b', re.I)

# Register discipline -> words that name it in a WBS path.
DISCIPLINE_WORDS = {
    'Process': ('process',), 'Mechanical': ('mechanical', 'static', 'rotating'), 'Piping': ('piping',),
    'Electrical': ('electrical',), 'Instrumentation': ('instrument', 'control', 'telecom'),
    'Civil & Structural': ('civil', 'structural', 'building'), 'HSE': ('hse', 'safety', 'loss prevention'),
    'Pipeline': ('pipeline',), 'Corrosion & Integrity': ('corrosion', 'integrity', 'cathodic', 'painting'),
}
ABBREVIATIONS = {
    'mr': 'material requisition', 'mrs': 'material requisition', 'tbe': 'technical bid evaluation',
    'ga': 'general arrangement', 'gas': 'general arrangement', 'mto': 'material take off', 'bom': 'bill material',
    'boq': 'bill quantity', 'boms': 'bill material', 'boqs': 'bill quantity', 'p&id': 'pid', 'p&ids': 'pid',
    'pfd': 'process flow diagram', 'pfds': 'process flow diagram', 'spec': 'specification',
    'specs': 'specification', 'calc': 'calculation', 'calcs': 'calculation', 'f&g': 'fire gas',
    'dwg': 'drawing', 'dwgs': 'drawing', 'vdr': 'vendor document review', 'vdrs': 'vendor document review',
    'datasheet': 'data sheet', 'datasheets': 'data sheet', 'telcom': 'telecom', 'o&m': 'operating maintenance',
    'hazop': 'hazop', 'sow': 'scope work', 'lv': 'low voltage', 'mv': 'medium voltage', 'hv': 'high voltage',
}
STOP = {'for', 'of', 'and', 'the', 'to', 'in', 'on', 'with', 'a', 'an', 'if', 'any', 'all', 'new', 'feed', 'by'}
# Document types (as stems): two titles naming different types are different deliverables (a list is not a layout).
DOC_TYPES = {
    'list': 'list', 'index': 'list', 'register': 'list', 'schedule': 'list',
    'layout': 'drawing', 'drawing': 'drawing', 'plan': 'drawing', 'arrangement': 'drawing', 'detail': 'drawing',
    'diagram': 'diagram', 'pid': 'diagram', 'sheet': 'datasheet', 'calculation': 'calculation', 'sizing': 'calculation',
    'specification': 'specification', 'report': 'report', 'study': 'report', 'requisition': 'requisition',
    'evaluation': 'evaluation', 'philosophy': 'philosophy', 'basis': 'basis', 'take': 'mto', 'bill': 'mto',
    'model': 'model', 'procedure': 'procedure', 'quotation': 'quotation', 'quote': 'quotation', 'manual': 'manual', 'survey': 'survey', 'workshop': 'workshop',
}
# Words that say what kind of document or discipline it is, not what it is about.
GENERIC = set(DOC_TYPES) | {'design', 'review', 'general', 'data', 'material', 'technical', 'bid', 'off', 'quantity',
                            'piping', 'electrical', 'instrument', 'instrumentation', 'process', 'mechanical', 'civil',
                            'structural', 'project', 'final', 'other', 'misc', 'typical', 'document', 'update',
                            'equipment', 'package', 'system', 'budgetary'}


# ---------------------------------------------------------------- reading the file
def parse_xer(raw):
    """{table: [row dict]} from the bytes of a P6 XER export (%T table, %F fields, %R rows)."""
    for encoding in ('utf-8', 'cp1252'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes nearly anything
        raise ValidationError({'file': 'This file could not be read as a Primavera P6 .xer export.'})
    tables, fields, table = {}, {}, None
    for line in text.splitlines():
        parts = line.split('\t')
        if parts[0] == '%T' and len(parts) > 1:
            table = parts[1].strip()
            tables.setdefault(table, [])
        elif parts[0] == '%F' and table:
            fields[table] = [name.strip() for name in parts[1:]]
        elif parts[0] == '%R' and table in fields:
            tables[table].append(dict(zip(fields[table], parts[1:])))
    if not tables.get('TASK'):
        raise ValidationError({'file': 'No activities (TASK table) were found: export the schedule from Primavera P6 as .xer.'})
    return tables


def _date(value):
    text = str(value or '').strip()
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _step(name):
    for status, pattern in STEP_STATUS:
        if pattern.search(name):
            return status
    return None


def schedule_items(tables):
    """Deliverable-sized items of the schedule: issue-step WBS nodes grouped, other activities on their own."""
    wbs = {row.get('wbs_id'): row for row in tables.get('PROJWBS', [])}

    def path(wbs_id):
        names, seen = [], set()
        while wbs_id in wbs and wbs_id not in seen and wbs[wbs_id].get('proj_node_flag') != 'Y':
            seen.add(wbs_id)
            names.append(' '.join(wbs[wbs_id].get('wbs_name', '').split()))
            wbs_id = wbs[wbs_id].get('parent_wbs_id')
        return list(reversed(names))

    by_wbs = {}
    for task in tables['TASK']:
        if task.get('task_type') in SKIP_TASK_TYPES:
            continue
        by_wbs.setdefault(task.get('wbs_id'), []).append(task)
    items = []
    for wbs_id, tasks in by_wbs.items():
        trail = path(wbs_id)
        stepped = len(tasks) >= 2 and trail and sum(bool(STEP_WORDS.search(t.get('task_name', ''))) for t in tasks) >= 0.6 * len(tasks)
        groups = [(trail[-1], trail[:-1], tasks)] if stepped else [(' '.join(t.get('task_name', '').split()), trail, [t]) for t in tasks]
        for name, parents, members in groups:
            if name:
                items.append(_item(name, parents, members, wbs.get(wbs_id, {})))
    return items


def _item(name, parents, tasks, wbs_row):
    steps = []
    for task in tasks:
        steps.append({
            'code': task.get('task_code', ''), 'name': ' '.join(task.get('task_name', '').split()),
            'step': _step(task.get('task_name', '')), 'status': task.get('status_code', ''),
            'start': _date(task.get('target_start_date')) or _date(task.get('early_start_date')),
            'finish': _date(task.get('target_end_date')) or _date(task.get('early_end_date')),
            'actual_start': _date(task.get('act_start_date')), 'actual_finish': _date(task.get('act_end_date')),
        })
    return {'name': name, 'path': parents, 'steps': steps,
            'ids': ' '.join([wbs_row.get('wbs_short_name', ''), name] + [s['code'] + ' ' + s['name'] for s in steps])}


# ---------------------------------------------------------------- matching
def _stem(word):
    for suffix in ('ies', 'ses', 's'):  # plurals only: 'drawings' -> 'drawing', never 'draw'
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[:-len(suffix)] + {'ies': 'y', 'ses': 's'}.get(suffix, '')
    return word


@lru_cache(maxsize=4096)
def _words(text):
    tokens = re.findall(r"[a-z0-9]+(?:&[a-z0-9]+)?", str(text).lower().replace('/', ' '))
    expanded = ' '.join(ABBREVIATIONS.get(token, token) for token in tokens)
    return tuple(_stem(word) for word in expanded.split() if word not in STOP)


def _disciplines_in(path):
    text = ' '.join(path).lower()
    return {name for name, words in DISCIPLINE_WORDS.items() if any(word in text for word in words)}


def similarity(row, item):
    """(score 0-1, reasons) for a register row and a schedule item, by meaning and discipline."""
    a, b = _words(row['title']), _words(item['name'])
    if not a or not b:
        return 0.0, []
    shared = set(a) & set(b)
    matcher = SequenceMatcher(None, ' '.join(a), ' '.join(b))
    if not (shared - GENERIC) and (matcher.quick_ratio() < 0.85 or matcher.ratio() < 0.85):
        return 0.0, []  # nothing in common about the subject (e.g. lighting layouts vs demolition layouts)
    dice = 2 * len(shared) / (len(set(a)) + len(set(b)))
    chars = matcher.ratio()
    score = 0.65 * dice + 0.35 * chars
    reasons = [f"title words agree: {', '.join(sorted(shared)[:5])}"] if shared else []
    types_a = {DOC_TYPES[w] for w in a if w in DOC_TYPES}
    types_b = {DOC_TYPES[w] for w in b if w in DOC_TYPES}
    if types_a and types_b and not types_a & types_b:
        score -= 0.25
        reasons.append('document types differ')
    numbers_a = {w for w in a if w.isdigit()}
    numbers_b = {w for w in b if w.isdigit()}
    if numbers_a and numbers_b and numbers_a != numbers_b:
        return 0.0, []  # 30% model review is not the 50% one
    found = _disciplines_in(item['path'])
    if row['discipline'] in found:
        score += 0.1
        reasons.append(f"WBS is under {row['discipline']}")
    elif found:
        score -= 0.2
        reasons.append(f"WBS discipline differs ({', '.join(sorted(found))})")
    return max(0.0, min(1.0, score)), reasons


def match(rows, items):
    """[(row, item, score, method, reasons)], each row and item used at most once, strongest first."""
    by_id = {row['doc_id']: row for row in rows}
    id_pattern = re.compile(r'\b(' + '|'.join(re.escape(doc) for doc in sorted(by_id, key=len, reverse=True)) + r')\b', re.I) if by_id else None
    pairs = []
    for index, item in enumerate(items):
        found = {hit.upper() for hit in id_pattern.findall(item['ids'])} if id_pattern else set()
        if len(found) == 1:
            pairs.append((1.0, index, next(iter(found)), 'doc_id', ['Doc ID found in the schedule']))
            continue
        for row in rows:
            score, reasons = similarity(row, item)
            if score >= MIN_SCORE:
                pairs.append((round(score, 3), index, row['doc_id'], 'meaning', reasons))
    pairs.sort(key=lambda pair: (-pair[0], pair[3] != 'doc_id'))
    used_items, used_rows, result = set(), set(), []
    for score, index, doc_id, method, reasons in pairs:
        if index in used_items or doc_id in used_rows:
            continue
        used_items.add(index)
        used_rows.add(doc_id)
        result.append((by_id[doc_id], items[index], score, method, reasons))
    return result, used_items


# ---------------------------------------------------------------- proposals
def proposal(row, item):
    """What the schedule says for this row: {field: value} (only fields the schedule can tell)."""
    steps = item['steps']
    starts = [s['start'] for s in steps if s['start']]
    finishes = [s['finish'] for s in steps if s['finish']]
    review = [s for s in steps if s['step'] == 'ifr']
    issue = review[0] if review else (steps[0] if len(steps) == 1 else None)
    out = {}
    if starts:
        out['planned_start'] = min(starts)
    finish = (issue and issue['finish']) or (max(finishes) if finishes else None)
    if finish:
        out['planned_finish'] = finish
    if issue and issue['status'] == 'TK_Complete' and issue['actual_finish']:
        out['actual_issue'] = issue['actual_finish']
    done = [s['step'] for s in steps if s['status'] == 'TK_Complete' and s['step']]
    status = next((code for code, _pattern in STEP_STATUS if code in done), None)
    if not status and any(s['status'] in ('TK_Active', 'TK_Complete') for s in steps):
        status = 'in_progress'
    if status and row['status'] not in OUT_OF_SCOPE and row['status'] != 'on_hold' \
            and EARNED.get(status, 0) > EARNED.get(row['status'], 0):
        out['status'] = status
    return out


def _label(score, method):
    if method == 'doc_id' or score >= 0.8:
        return 'high'
    return 'medium' if score >= 0.65 else 'low'


def preview(project, upload):
    """Read an uploaded .xer and propose register changes. Writes nothing."""
    if not upload.name.lower().endswith('.xer'):
        raise ValidationError({'file': 'Choose a Primavera P6 schedule exported as .xer.'})
    if upload.size > MAX_XER_BYTES:
        raise ValidationError({'file': f'The schedule is larger than {MAX_XER_BYTES // (1024 * 1024)} MB.'})
    rows = [{'doc_id': r.doc_id, 'title': r.title, 'discipline': r.discipline, 'status': r.status,
             'planned_start': r.planned_start, 'planned_finish': r.planned_finish, 'actual_issue': r.actual_issue}
            for r in EngineeringDeliverable.objects.filter(project=project, is_deleted=False).order_by('doc_id')]
    if not rows:
        raise ValidationError({'detail': 'Start the register first, then bring in the schedule.'})
    tables = parse_xer(upload.read())
    items = schedule_items(tables)
    pairs, used = match(rows, items)
    matches = []
    for row, item, score, method, reasons in pairs:
        changes = {}
        for field, value in proposal(row, item).items():
            if row[field] != value:
                old = row[field]
                changes[field] = {'from': old.isoformat() if hasattr(old, 'isoformat') else (old or None),
                                  'to': value.isoformat() if hasattr(value, 'isoformat') else value}
        confidence = _label(score, method)
        matches.append({
            'doc_id': row['doc_id'], 'title': row['title'], 'discipline': row['discipline'],
            'activity': {'name': item['name'], 'path': ' > '.join(item['path'][-2:]),
                         'codes': [s['code'] for s in item['steps']][:6], 'steps': len(item['steps'])},
            'score': score, 'method': method, 'confidence': confidence, 'reasons': reasons, 'changes': changes,
            'selected': bool(changes) and (method == 'doc_id' or score >= AUTO_SELECT_SCORE),
        })
    matches.sort(key=lambda m: (not m['changes'], -m['score']))
    project_row = (tables.get('PROJECT') or [{}])[0]
    data_date = _date(project_row.get('last_recalc_date'))
    matched_ids = {m['doc_id'] for m in matches}
    leftover = [items[i] for i in range(len(items)) if i not in used]
    return {
        'file': upload.name[:255],
        'schedule': {'project': project_row.get('proj_short_name', ''),
                     'data_date': data_date.isoformat() if data_date else None,
                     'activities': sum(len(i['steps']) for i in items), 'items': len(items)},
        'matches': matches,
        'summary': {'matched': len(matches), 'with_changes': sum(1 for m in matches if m['changes']),
                    'by_doc_id': sum(1 for m in matches if m['method'] == 'doc_id'),
                    'rows_unmatched': len(rows) - len(matched_ids), 'items_unmatched': len(leftover)},
        'unmatched_rows': [{'doc_id': r['doc_id'], 'title': r['title']} for r in rows if r['doc_id'] not in matched_ids][:200],
        'unmatched_items': [{'name': i['name'], 'path': ' > '.join(i['path'][-2:])} for i in leftover][:200],
    }


def apply(project, rows, user):
    """Apply the accepted rows: [{doc_id, planned_start?, planned_finish?, actual_issue?, status?}]."""
    from .register_service import update_row
    if not isinstance(rows, list) or not rows:
        raise ValidationError({'rows': 'Choose at least one deliverable to update.'})
    if len(rows) > 2000:
        raise ValidationError({'rows': 'Too many rows in one update.'})
    changed, all_changes = 0, {}
    with transaction.atomic():
        for entry in rows:
            if not isinstance(entry, dict) or not entry.get('doc_id'):
                raise ValidationError({'rows': 'Each row needs a doc_id.'})
            data = {field: entry[field] for field in APPLY_FIELDS if field in entry}
            if not data:
                continue
            try:
                row, changes = update_row(project, str(entry['doc_id']).upper()[:20], data, user)
            except ValidationError as exc:
                raise ValidationError({'rows': f"{entry['doc_id']}: {exc.detail}"})
            if changes:
                changed += 1
                all_changes[row.doc_id] = changes
    return {'updated': changed, 'unchanged': len(rows) - changed, 'changes': all_changes}
