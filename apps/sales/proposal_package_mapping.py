"""Bind methodology content to the selected package TOR and its actual evidence windows."""
import re
from collections import defaultdict

from proposal_engine.precedence import sort_key, source_rank
from .technical_proposal_authoring import _main_document_rank, package_register


class PackageMappingError(ValueError):
    """A frozen tender citation no longer resolves."""


_DOCUMENT_NUMBER = re.compile(r'(?<!\d)\d{2,4}(?:-\d{2,4}){2,}(?!\d)')
_PROJECT_NUMBER = re.compile(r'\bproject\s+(?:no\.?|number)\s*[:.]?\s*([A-Z]{0,4}\d{3,8}[A-Z]?)\b', re.I)


def _document_number(name):
    """The document number a file name carries ('XY14460B-30-99-93-0601-...' -> '30-99-93-0601'),
    whatever the tender's numbering; None when the name has none."""
    match = _DOCUMENT_NUMBER.search(name)
    return match.group(0) if match else None


def governing_packages(pool, mapped_sources=()):
    documents = defaultdict(list)
    for item in pool:
        if item.get('kind') == 'tender' and not item.get('requirement'):
            documents[item.get('source_path') or item['source']].append(item)
    # Register the full documents first. Windows sharing a page header are still distinct evidence.
    entries = package_register([dict(items[0], text=path) for path, items in documents.items()])
    owners = defaultdict(set)
    for entry in entries:
        if entry['code']:
            for item in entry['items']:
                path = item.get('source_path') or item['source']
                owners[path.rsplit('/', 1)[-1].casefold()].add(entry['key'])
    packages = []
    for entry in entries:
        paths = {item.get('source_path') or item['source'] for item in entry['items']}
        if not entry['code'] and all(len(owners[path.rsplit('/', 1)[-1].casefold()]) == 1
                                     and source_rank(path)['tier'] == 4 for path in paths):
            continue
        best = min(map(_main_document_rank, paths))
        names = {path.rsplit('/', 1)[-1].casefold() for path in paths if _main_document_rank(path) == best}
        external = {name for name in names if owners[name] == {entry['key']}}
        choices = [path for path in documents if (path in paths and _main_document_rank(path) == best)
                   or (path.rsplit('/', 1)[-1].casefold() in external and source_rank(path)['tier'] == 4)]
        authority = min(sort_key(source_rank(path)) for path in choices)
        choices = [path for path in choices if sort_key(source_rank(path)) == authority]
        selected = [path for path in choices if documents[path][0].get('source_key') in mapped_sources]
        reissued = [path for path in choices if source_rank(path)['tier'] == 4]
        numbers = {_document_number(name) for name in names}
        # A newer copy of one TOR need not cancel a differently named SOW in the same folder.
        if len(selected) == 1:
            choices = selected
        elif len(reissued) == 1 and len(numbers) == 1 and None not in numbers:
            # A bulletin re-issued the package document (e.g. P14460 -> P14460B, same 30-99-93-0601).
            choices = reissued
        elif len(names) > 1:
            choices = sorted(path for path in paths if _main_document_rank(path) == best)
        versions = {tuple(i['text'] for i in documents[path]) for path in choices}
        supporting_only = best[1] and (best[0] or all(re.search(
            r'\b(?:procedure|standard|specification|guideline|drawing)s?\b', path.rsplit('/', 1)[-1], re.I)
            for path in choices))
        selected_items = documents[choices[0]] if len(versions) == 1 and not supporting_only else []
        if not entry['code']:
            codes = {hit[1].upper() for item in selected_items
                     if re.fullmatch(r'page\s+1(?:,\s+part\s+\d+)?', item['location'], re.I)
                     for hit in _PROJECT_NUMBER.finditer(item['text'])}
            if len(codes) == 1:
                code = codes.pop()
                entry = dict(entry, key=code, code=code)
        packages.append(dict(entry, items=selected_items, candidate_paths=choices))
    return packages


def resolve_package_notes(notes, packages):
    """Resolve tender-specific draft wording against exact page anchors in the governing source.

    Notes are private revision inputs, never treated as approval or requirement coverage.
    """
    resolved = {}
    sources = {e['items'][0].get('source_key'): e for e in packages if e['items']}
    for source_key, fields in notes.items():
        if source_key not in sources:
            raise PackageMappingError('A mapped document is no longer a governing package source.')
        entry = sources[source_key]
        if set(fields) != {'Project background', 'Project objectives', 'Project scope', 'Deliverables'}:
            raise PackageMappingError('A package mapping requires background, objectives, scope and deliverables.')
        mapped = {}
        for field, rows in fields.items():
            if not rows:
                raise PackageMappingError(f'{field} has no mapped content.')
            blocks = []
            for row in rows:
                text = row['text'].strip()
                refs = []
                for page, phrase in row['anchors']:
                    anchor = ' '.join(phrase.casefold().split())
                    refs_found = [i['id'] for i in entry['items']
                                  if re.fullmatch(rf'page {int(page)}(?:, part \d+)?', i['location'], re.I)
                                  and anchor in ' '.join(i['text'].casefold().split())]
                    if len(anchor) < 3 or not refs_found:
                        raise PackageMappingError(f'{entry["key"]}, {field}, page {page}: source anchor missing ({phrase}).')
                    refs.append(refs_found[0])
                if not text or not refs:
                    raise PackageMappingError(f'{field} requires text and source anchors.')
                blocks.append({'type': 'paragraph', 'text': text, 'citations': list(dict.fromkeys(refs))})
            mapped[field] = blocks
        resolved[entry['key']] = mapped
    return resolved
