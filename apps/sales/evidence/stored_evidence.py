"""Stored form of an opportunity analysis report's `evidence_debug`.

Large tenders produce thousands of claims, so the report stores each one once, without
copies: chunk text stays in the chunk rows ({id, location, chars} references), and a claim
omits what its source group already holds (file name, ids, folder), an excerpt equal to its
text, and a location repeated as source_location. Rule reasons are kept in one table.
`load_evidence_debug` restores the full form every reader expects; reports stored in the
older inline form pass through unchanged.
"""

# claim field -> field of the source group that holds the same value
_GROUP_FIELDS = {'name': 'source_name', 'source_name': 'source_name', 'source_id': 'source_id',
                 'file_id': 'file_id', 'folder': 'folder'}


def compact_claim(claim, group, reasons):
    """The stored form of one claim; `reasons` is the report's reason table (list, extended here)."""
    stored = {key: value for key, value in claim.items()
              if not (key in _GROUP_FIELDS and _GROUP_FIELDS[key] in group and value == group[_GROUP_FIELDS[key]])}
    if stored.get('excerpt') == stored.get('text'):
        stored.pop('excerpt', None)
    if stored.get('source_location') == stored.get('location'):
        stored.pop('source_location', None)
    reason = stored.pop('reason', None)
    if reason is not None:
        if reason not in reasons:
            reasons.append(reason)
        stored['reason_ref'] = reasons.index(reason)
    return stored


def expand_claim(claim, group, reasons):
    full = {key: group[field] for key, field in _GROUP_FIELDS.items() if field in group}
    full.update(claim)
    reference = full.pop('reason_ref', None)
    if reference is not None and 0 <= reference < len(reasons):
        full['reason'] = reasons[reference]
    full.setdefault('excerpt', full.get('text', ''))
    if 'location' in full:
        full.setdefault('source_location', full['location'])
    return full


def _chunk_text(diagnostics):
    wanted = [chunk['id'] for source in diagnostics for chunk in source.get('chunks', [])
              if isinstance(chunk, dict) and 'id' in chunk and 'text' not in chunk]
    if not wanted:
        return {}
    from ..analysis_models import OpportunityAnalysisChunk

    return dict(OpportunityAnalysisChunk.objects.filter(pk__in=wanted).values_list('pk', 'text'))


def load_evidence_debug(compiled, chunk_text=True):
    """Full `evidence_debug` rows (claims expanded; chunk text loaded by id when asked)."""
    diagnostics = (compiled or {}).get('evidence_debug') or []
    reasons = (compiled or {}).get('evidence_reasons') or []
    compact = 'evidence_reasons' in (compiled or {})
    texts = _chunk_text(diagnostics) if chunk_text else {}
    if not compact and not texts:
        return diagnostics
    rows = []
    for source in diagnostics:
        row = dict(source)
        if compact:
            row['extracted'] = [expand_claim(claim, source, reasons) for claim in source.get('extracted', [])]
        if texts:
            row['chunks'] = [{**chunk, 'text': texts.get(chunk['id'], '')}
                             if isinstance(chunk, dict) and 'id' in chunk and 'text' not in chunk else chunk
                             for chunk in source.get('chunks', [])]
        rows.append(row)
    return rows
