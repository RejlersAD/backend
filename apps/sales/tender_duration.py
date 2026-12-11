"""Extract source-backed overall and package completion periods during tender intake."""
import re

from proposal_engine.precedence import sort_key, source_rank
from proposal_engine.quality import duration_months


_PACKAGE_NEAR_DURATION = re.compile(r'\b(?:project|package|scope)(?:\s+(?:no\.?|number))?\s*[:#-]?\s*(P\d{4,6}[A-Z]?)\b', re.I)


def duration_evidence(item, match):
    path = item.get('source_path') or item['source']
    rank = item.get('rank') or source_rank(path, item['text'])
    location = item.get('location') or 'Document text'
    before = item['text'][:match.start()]
    clauses = re.findall(r'(?im)^\s*(?:clause\s+)?(\d+(?:\.\d+)+)\s+(?=\S)', before)
    titles = re.findall(r'(?im)^\s*TITLE:\s*([^\n|]+)', before)
    if clauses and 'clause' not in location.casefold():
        location = f'{location}, clause {clauses[-1]}'
    elif titles:
        location = f'{location}, {titles[-1].strip().rstrip(".")}'
    return {'value': ' '.join(match[1].split()), 'source': path, 'location': location,
            'authority': rank['label'], 'precedence': rank, 'excerpt': ' '.join(match[0].split())}


def completion_period(pool, pattern, is_package):
    overall, packages = [], []
    seen = set()
    for item in pool:
        for match in re.finditer(pattern, item['text'], re.I):
            record = duration_evidence(item, match)
            key = (record['source'], record['location'], record['value'])
            if key in seen:
                continue
            seen.add(key)
            context = item['text'][max(0, match.start() - 65):match.end()]
            code = _PACKAGE_NEAR_DURATION.search(context)
            if code and not re.search(r'\boverall\b|\bfor all\b', match[0], re.I):
                record['package_code'] = code[1].upper()
            (packages if is_package(item) or 'package_code' in record else overall).append(record)
    selected = governing_period(overall) or {'value': None, 'source': ''}
    if overall or packages:
        return {**selected, 'candidates': overall, 'package_values': packages}
    return None


def governing_period(records):
    if not records:
        return None
    ordered = sorted(records, key=lambda item: sort_key(item['precedence']))
    winner = ordered[0]
    highest = sort_key(winner['precedence'])
    values = {duration_months(row['value']) for row in ordered if sort_key(row['precedence']) == highest}
    if len(values) > 1:
        return {'value': None, 'source': '', 'conflict': True}
    older = next((row['value'] for row in ordered if duration_months(row['value']) not in values), None)
    return dict(winner, **({'supersedes': older} if older else {}))
