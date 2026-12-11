"""Persisted tender scope per proposal (DEC-TP-002).

A generation derives the tender's facts, completion period, scope packages, disciplines and
deliverables. They are recorded here as an immutable `QuoteTenderScope`, keyed by content hash,
with the build's frozen source selection, so Planning and later checks read one stable object
instead of a proposal version. Nothing here calls the AI service or reads tender files.
"""
from __future__ import annotations

import hashlib
import json
import re

from django.db.models import Max

from proposal_engine.quality import duration_days, duration_months
from proposal_engine.registers import deliverable_packages

SCHEMA = 'tender_scope_v1'
MAX_EVIDENCE = 5
FACT_KEYS = ('value', 'source', 'location', 'authority', 'supersedes', 'precedence', 'excerpt', 'candidates',
             'package_values', 'conflict')


class TenderScopeIncomplete(ValueError):
    pass


def tender_package_basis(facts, provenance, register, config):
    """Load the validated package and duration contract before proposal authoring starts."""
    from .deterministic_authoring import _package_title
    from .tender_duration import governing_period

    period = provenance.get('completion_period') or {}
    expected = (config.get('required_package_counts') or {}).get(facts.get('rft_number'))
    if not expected:
        declaration = re.search(r'\bfor all (?:the\s*)?(\d+)\s+(?:projects|packages)\b',
                                period.get('excerpt', ''), re.I)
        expected = int(declaration[1]) if declaration else None
    if expected is None:
        return None
    packages = []
    errors = []
    for number, entry in enumerate(register, 1):
        code = entry.get('code')
        if not code or not entry['items']:
            errors.append(f'Scope {number} requires a project number and governing TOR/SOW')
            continue
        title, citation, resolved = _package_title(entry, number)
        if not resolved:
            errors.append(f'Scope {number} ({code}) requires a title from its governing TOR/SOW')
            continue
        title_item = next(item for item in entry['items'] if item['id'] == citation)
        paths = {item.get('source_path') or item['source'] for item in entry['items']}
        candidates = [row for row in period.get('package_values', [])
                      if row['source'] in paths or row.get('package_code') == code]
        entry['resolved_title'] = (title, citation, True)
        packages.append({'number': number, 'code': code, 'title': title,
                         'tor': [{'source': path, 'location': title_item['location'] if path in {
                             title_item.get('source_path') or title_item['source']} else 'Governing TOR/SOW'}
                                 for path in sorted(paths)],
                         'duration': governing_period(candidates), 'duration_candidates': candidates})
    if len(register) != expected or len({item['code'] for item in packages}) != expected:
        errors.append(f'Expected {expected} unique resolved packages, found {len(packages)}')
    if errors:
        raise TenderScopeIncomplete('. '.join(errors))
    if not duration_months(period.get('value')):
        facts['completion_period'] = '[Insert governing overall completion period]'
        provenance['completion_period'] = {**period, 'value': facts['completion_period']}
    return {'package_count': expected, 'packages': packages,
            'overall_duration': provenance['completion_period'], 'letter_addressee': provenance['contact_person']}


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def _disciplines(pool, config):
    """Disciplines the primary tender text mentions (configured patterns), with evidence."""
    patterns = (config.get('deterministic') or {}).get('disciplines') or {}
    primary = [item for item in pool if item.get('kind') == 'tender' and item.get('primary')]
    found = []
    for name, pattern in patterns.items():
        hits = [item for item in primary if re.search(pattern, item.get('text') or '', re.I)]
        if hits:
            found.append({'name': name, 'excerpts': len(hits), 'evidence': [item['id'] for item in hits[:MAX_EVIDENCE]],
                          'sources': sorted({item.get('source') or '' for item in hits} - {''})[:MAX_EVIDENCE]})
    return found


def _deliverables(sections):
    """Drafted Appendix II deliverables by package, each item with its discipline group."""
    blocks = [block for section in sections for block in section.get('blocks') or []]
    packages = []
    for package in deliverable_packages(blocks):
        discipline, items = '', []
        for row in package['rows']:
            if row['kind'] == 'group':
                discipline = row['title']
                continue
            items.append({'title': row['title'], 'discipline': discipline, 'remarks': row['remarks']})
        packages.append({'package': package['title'], 'items': items})
    return packages


def build_scope(*, facts, provenance, pool, config, sections, requirements, truncated, precedence):
    """The scope content of one generation (JSON). `facts` may carry the drafted scope packages."""
    period = provenance.get('completion_period') or {}
    cached = facts.get('_scope_packages')
    packages = None
    if cached and isinstance(cached, (list, tuple)) and len(cached) == 2:
        packages = [{'title': str(item.get('title') or ''), 'key': str(item.get('key') or ''),
                     'citations': list(item.get('citations') or [])[:MAX_EVIDENCE]}
                    for item in cached[1] or [] if str(item.get('title') or '').strip()]
    return {
        'schema': SCHEMA,
        'facts': {name: {key: entry[key] for key in FACT_KEYS if key in entry}
                  for name, entry in provenance.items() if isinstance(entry, dict)},
        'completion_period': {'text': period['value'], 'days': duration_days(period['value']),
                              'source': period.get('source') or '', 'location': period.get('location') or '',
                              'authority': period.get('authority') or '',
                              'months': str(months) if (months := duration_months(period['value'])) else None}
        if period.get('value') else None,
        'bid_basis': facts.get('_tender_basis'),
        'scope_packages': packages or [],
        'scope_packages_derived': packages is not None,
        'disciplines': _disciplines(pool, config),
        'deliverables': _deliverables(sections),
        'deliverable_register': facts.get('_deliverable_audit') or {},
        'requirements': {'primary': len(requirements), 'truncated': bool(truncated),
                         'superseded': len(precedence.get('superseded') or []),
                         'bulletins': precedence.get('bulletins') or []},
    }


def record_scope(quote, actor, job, version, content):
    """Store the scope (inside the caller's transaction, proposal row locked). Idempotent by hash.

    A section rebuild does not derive the scope packages again; they are taken from the latest
    scope of the same tender snapshot.
    """
    from .models import QuoteTenderScope

    if not content.get('scope_packages_derived'):
        prior = (QuoteTenderScope.objects.filter(quote=quote, source_snapshot=job.source_snapshot)
                 .order_by('-version').first())
        if prior and prior.content.get('scope_packages_derived'):
            content = dict(content, scope_packages=prior.content['scope_packages'], scope_packages_derived=True)
    scope_hash = _hash({'content': content, 'source_keys': list(job.source_keys),
                        'source_snapshot': job.source_snapshot})
    existing = QuoteTenderScope.objects.filter(quote=quote, scope_hash=scope_hash).first()
    if existing:
        return existing
    number = (QuoteTenderScope.objects.filter(quote=quote).aggregate(value=Max('version'))['value'] or 0) + 1
    scope = QuoteTenderScope.objects.create(
        quote=quote, version=number, scope_hash=scope_hash, source_snapshot=job.source_snapshot,
        source_keys=list(job.source_keys), content=content, build_job=job, proposal_version=version,
        created_by=actor)
    # Phase 2: a new scope on a Go opportunity sets up (or adds to) its Planning project.
    from .planning_setup import queue_setup
    queue_setup(quote, actor, scope)
    return scope


def latest_scope(quote):
    """The current tender scope of a proposal, or None. Callers enforce access."""
    return quote.tender_scopes.order_by('-version').first()


def _serialize(row, full=False):
    data = {'version': row.version, 'scope_hash': row.scope_hash, 'source_snapshot': row.source_snapshot,
            'proposal_version': row.proposal_version.version if row.proposal_version_id else None,
            'created_at': row.created_at.isoformat()}
    if full:
        data.update(source_keys=row.source_keys, content=row.content)
    return data


def scope_projection(actor, quote_id):
    """GET quotes/{id}/workspace/tender-scope/: the latest scope in full and the scope history."""
    from .proposal_workspace_service import _quote

    from .planning_setup import planning_projection

    quote = _quote(actor, quote_id)
    rows = list(quote.tender_scopes.select_related('proposal_version').order_by('-version')[:50])
    return {'quote_id': str(quote.pk), 'scope': _serialize(rows[0], full=True) if rows else None,
            'history': [_serialize(row) for row in rows], 'planning': planning_projection(quote)}
