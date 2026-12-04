"""Stored form of an opportunity analysis report's `evidence_debug`.

Large tenders produce thousands of claims, so the report stores each value once:
  * chunk text stays in the chunk rows; the report keeps {id, chars} references;
  * a claim omits what its source group holds (file name, ids, folder), an excerpt equal to
    its text, a location repeated as source_location, and default status and date;
  * claim texts and rule reasons are kept in value tables (`evidence_values`) and referenced;
  * a source group omits fields that still have their default value.
`load_evidence_debug` restores the full form every reader expects; reports stored in the
older inline form pass through unchanged.
"""

# claim field -> field of the source group that holds the same value
_GROUP_FIELDS = {'name': 'source_name', 'source_name': 'source_name', 'source_id': 'source_id',
                 'file_id': 'file_id', 'folder': 'folder'}
_CLAIM_DEFAULTS = {'status': 'likely', 'date': ''}
_INTERNED = ('text', 'reason')
_GROUP_DEFAULTS = {'document_discovered': True, 'evidence_extracted': 0, 'evidence_rejected': 0,
                   'evidence_verified': 0, 'parse_reason': '', 'file_id': None, 'folder': None,
                   'sections_identified': (), 'extracted': (), 'rejected': (), 'chunks': ()}


class StoredForm:
    """Builds the stored form of one report's evidence_debug."""

    def __init__(self):
        self.values = {field: [] for field in _INTERNED}
        self._index = {field: {} for field in _INTERNED}

    def _ref(self, field, value):
        index = self._index[field].get(value)
        if index is None:
            index = self._index[field][value] = len(self.values[field])
            self.values[field].append(value)
        return index

    def claim(self, claim, group):
        stored = {key: value for key, value in claim.items()
                  if not (key in _GROUP_FIELDS and _GROUP_FIELDS[key] in group and value == group[_GROUP_FIELDS[key]])
                  and not (key in _CLAIM_DEFAULTS and value == _CLAIM_DEFAULTS[key])}
        if stored.get('excerpt') == stored.get('text'):
            stored.pop('excerpt', None)
        if stored.get('source_location') == stored.get('location'):
            stored.pop('source_location', None)
        for field in _INTERNED:
            if isinstance(stored.get(field), str):
                stored[f'{field}_ref'] = self._ref(field, stored.pop(field))
        return stored

    @staticmethod
    def group(group):
        stored = {}
        for key, value in group.items():
            if key in _GROUP_DEFAULTS:
                default = _GROUP_DEFAULTS[key]
                if (list(value) == list(default)) if isinstance(default, tuple) else (value == default):
                    continue
            stored[key] = value
        if stored.get('evidence_unresolved') == group.get('evidence_extracted', 0):
            stored.pop('evidence_unresolved', None)
        return stored


def _expand_group(group):
    full = {key: list(value) if isinstance(value, tuple) else value for key, value in _GROUP_DEFAULTS.items()}
    full.update(group)
    full.setdefault('evidence_unresolved', full['evidence_extracted'])
    return full


def _expand_claim(claim, group, values):
    full = {key: group[field] for key, field in _GROUP_FIELDS.items() if group.get(field) is not None}
    full.update(_CLAIM_DEFAULTS)
    full.update(claim)
    for field in _INTERNED:
        reference = full.pop(f'{field}_ref', None)
        table = values.get(field) or []
        if isinstance(reference, int) and 0 <= reference < len(table):
            full[field] = table[reference]
    full.setdefault('excerpt', full.get('text', ''))
    if 'location' in full:
        full.setdefault('source_location', full['location'])
    return full


def _chunk_rows(diagnostics):
    wanted = [chunk['id'] for source in diagnostics for chunk in source.get('chunks', [])
              if isinstance(chunk, dict) and 'id' in chunk and 'text' not in chunk]
    if not wanted:
        return {}
    from ..analysis_models import OpportunityAnalysisChunk

    return {pk: (location, text) for pk, location, text in
            OpportunityAnalysisChunk.objects.filter(pk__in=wanted).values_list('pk', 'location', 'text')}


def load_evidence_debug(compiled, chunk_text=True):
    """Full `evidence_debug` rows (claims expanded; chunk location and text loaded by id when asked)."""
    compiled = compiled or {}
    diagnostics = compiled.get('evidence_debug') or []
    values = compiled.get('evidence_values')
    compact = isinstance(values, dict)
    chunks = _chunk_rows(diagnostics) if chunk_text else {}
    if not compact and not chunks:
        return diagnostics
    rows = []
    for source in diagnostics:
        row = _expand_group(source) if compact else dict(source)
        if compact:
            row['extracted'] = [_expand_claim(claim, row, values) for claim in source.get('extracted', [])]
        if chunks:
            row['chunks'] = [
                {'location': chunks.get(chunk['id'], ('', ''))[0], **chunk, 'text': chunks.get(chunk['id'], ('', ''))[1]}
                if isinstance(chunk, dict) and 'id' in chunk and 'text' not in chunk else chunk
                for chunk in row.get('chunks', [])]
        rows.append(row)
    return rows
