"""Publication checks for the proposal, MDR, WBS, P6 export and frozen BL0-BID."""
from collections import Counter, defaultdict
from datetime import date, timedelta
import re

from dateutil.relativedelta import relativedelta

from proposal_engine.quality import DURATION, duration_months

from .tender_scope import _deliverables

_PROJECT_CODE = re.compile(r'(?i)^P\d{4,6}[A-Z]?$')


def _normal(text):
    return ' '.join(re.findall(r'\w+', str(text or '').casefold()))


def _package(text, packages):
    value = _normal(text)
    title = re.sub(r'^(?:scope|package) \d+ ', '', value)
    matches = [row['code'] for row in packages if _normal(row['code']) in value.split()
               or _normal(row['title']) == title]
    return matches[0] if len(matches) == 1 else None


def package_ids(nodes, packages, activity_nodes=None):
    """Package identity follows the WBS ancestry of a work activity."""
    by_id = {row['id']: row for row in nodes}
    ids = set()
    for node_id in (by_id if activity_nodes is None else activity_nodes):
        visited = set()
        while node_id in by_id and node_id not in visited:
            node = by_id[node_id]
            code = _package(node['code'], packages) or _package(node['name'], packages)
            if not code and _PROJECT_CODE.fullmatch(str(node['code'])):
                code = node['code'].upper()  # preserve an unexpected package for the exact-set comparison
            if code:
                ids.add(code)
                break
            visited.add(node_id)
            node_id = node['parent']
    return ids


def _xer_basis(data, packages):
    tables = defaultdict(list)
    table, columns = '', []
    for line in data.decode('cp1252', errors='replace').splitlines():
        row = line.split('\t')
        if row[0] == '%T':
            table = row[1]
        elif row[0] == '%F':
            columns = row[1:]
        elif row[0] == '%R' and table in {'PROJECT', 'PROJWBS', 'TASK'}:
            tables[table].append(dict(zip(columns, row[1:])))
    if len(tables['PROJECT']) != 1:
        return None, None, set()
    project = tables['PROJECT'][0]
    nodes = [{'id': row['wbs_id'], 'parent': row.get('parent_wbs_id'),
              'name': row['wbs_name'], 'code': row['wbs_short_name']} for row in tables['PROJWBS']]
    tasks = {row['wbs_id'] for row in tables['TASK']}
    return date.fromisoformat(project['plan_start_date'][:10]), date.fromisoformat(
        project['plan_end_date'][:10]), package_ids(nodes, packages, tasks)


def _end(start, duration):
    if not start or duration_months(duration) is None:
        return None
    match = DURATION.search(duration)
    unit = match[2].casefold().rstrip('s')
    value = float(match[1])
    if unit == 'month':
        return start + relativedelta(months=int(value)) if value.is_integer() else None
    if unit == 'year':
        return start + relativedelta(years=int(value)) if value.is_integer() else None
    return start + timedelta(days=value * (7 if unit == 'week' else 1))


def appendix_mdr_match(sections, mdr, packages):
    appendix = defaultdict(Counter)
    for group in _deliverables(sections):
        code = _package(group['package'], packages)
        if code is None:
            return False
        appendix[code].update(_normal(item['title']) for item in group['items'])
    expected = {row['code'] for row in packages}
    return set(appendix) == expected == set(mdr) and all(appendix[code] and appendix[code] == mdr[code]
                                                        for code in expected)


def _mdr_for(version, packages, nodes):
    by_code = {row['code']: row['id'] for row in nodes}
    mdr = defaultdict(Counter)
    generation = version.source_generation
    for row in (generation.eddr if generation else []):
        text = row.get('deliverable_name') or row.get('title') or row.get('name')
        direct = _package(row.get('package_code') or row.get('package'), packages)
        codes = {direct} if direct else package_ids(nodes, packages, [by_code.get(row.get('wbs_code'))])
        if not text or len(codes) != 1:
            return {}
        mdr[codes.pop()][_normal(text)] += 1
    return mdr


def bid_plan_evidence(content, project, version, snapshot):
    """Check the actual export and the exact schedule rows that will be frozen in BL0."""
    from apps.planning_intelligence.services.schedule_exports import generate_schedule_export
    from apps.planning_intelligence.services.schedule_export_contract import ScheduleExportError

    meta = content.get('build_meta') or {}
    basis = meta['tender_basis']
    packages = basis['packages']
    duration = basis['overall_duration']['value']
    expected = {row['code'] for row in packages}
    blockers = []
    acceptance = meta.get('acceptance') or {}
    if not acceptance.get('passed') or len(expected) != basis['package_count']:
        blockers.append('proposal_tender_package_or_duration_unverified')
    if version is None:
        return blockers + ['p6_schedule_missing', 'bl0_basis_missing', 'mdr_unverified'], None
    nodes = snapshot['wbs']
    if package_ids(nodes, packages) != expected:
        blockers.append('wbs_package_mismatch')
    mdr = _mdr_for(version, packages, nodes)
    if not appendix_mdr_match(content.get('sections') or [], mdr, packages):
        blockers.append('appendix_ii_mdr_mismatch')
    expected_finish = _end(project.effective_date, duration)
    activities = snapshot['activities']
    starts = [row['planned_start'] for row in activities if row['planned_start']]
    finishes = [row['planned_finish'] for row in activities if row['planned_finish']]
    if (expected_finish is None or project.duration_months != duration_months(duration)
            or not starts or not finishes or min(starts) != project.effective_date.isoformat()
            or max(finishes) != expected_finish.isoformat()
            or package_ids(nodes, packages, [row['wbs_node'] for row in activities]) != expected):
        blockers.append('bl0_basis_duration_or_packages_mismatch')
    try:
        data, _, _ = generate_schedule_export(version, 'xer')
        start, finish, p6_packages = _xer_basis(data, packages)
        if expected_finish is None or start != project.effective_date or finish != expected_finish:
            blockers.append('p6_duration_mismatch')
        if p6_packages != expected:
            blockers.append('p6_package_mismatch')
    except (ScheduleExportError, ValueError, KeyError):
        blockers.append('p6_export_unverified')
    return blockers, {'duration': duration, 'package_ids': sorted(expected),
                      'start': project.effective_date, 'finish': expected_finish} if not blockers else None
