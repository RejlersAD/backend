"""Resolve an opt-in historical benchmark through the standard assembly plan."""
from collections import defaultdict
from hashlib import file_digest
from pathlib import Path

import yaml


def load_reference(config, quote, reference_pdf):
    manifest = config['standard'].get('reference_manifest')
    if not manifest or not reference_pdf:
        raise ValueError('Reference reproduction requires a configured manifest and the issued reference PDF.')
    path = Path(config['_path']).parent / manifest
    profile = yaml.safe_load(path.read_text(encoding='utf-8'))
    if quote != profile['quote']:
        raise ValueError(f"Reference reproduction requires --quote {profile['quote']}.")
    with Path(reference_pdf).open('rb') as handle:
        if file_digest(handle, 'sha256').hexdigest() != profile['reference_sha256']:
            raise ValueError('Reference PDF does not match the manifest revision.')
    return profile


def apply_reference(profile, plan, inventory, selections):
    """Pin the component revisions and slices; the complete reference is comparison input only."""
    sections = [[entry['key'], entry['number'], entry['parent'], entry['title']] for entry in plan]
    if sections != profile['sections']:
        raise ValueError('Standard section hierarchy or numbering differs from the reference manifest.')
    paths = defaultdict(list)
    for row in inventory['files']:
        # The same component path can be inside a bid archive or a directly supplied folder.
        parts = row['rel'].casefold().split('/')
        for index in range(len(parts)):
            paths['/'.join(parts[index:])].append(row)
    assets = {}
    for key, (path, digest) in profile['assets'].items():
        candidates = [row for row in paths[path.casefold()] if row['sha256'] == digest]
        if digest == profile['reference_sha256'] or len(candidates) != 1:
            raise ValueError(f'Reference component missing, ambiguous or changed: {path}')
        assets[key] = candidates[0]

    entries = {entry['key']: entry for entry in plan}
    for entry in plan:
        entry['components'] = []
    next_page = 1
    actual_order = []
    for row in profile['sequence']:
        section, key = row['section'], row['component']
        if section not in entries:
            raise ValueError(f'Unknown section in reference sequence: {section}.')
        first, last = row['source']
        start, end = row['pages']
        if first < 1 or first > last or start != next_page or end - start != last - first:
            raise ValueError(f'Invalid reference page range for {section}/{key}.')
        if not actual_order or actual_order[-1] != section:
            actual_order.append(section)
        next_page = end + 1
        selected = assets[row['asset']]
        component = {
            'key': key, 'files': [selected], 'pages': f'{first - 1}:{last}',
            'reference_pages': row['pages'], 'frontmatter': bool(row.get('frontmatter')),
            'role': 'submitted' if section in ('cover', 'letter', 'qs') else 'authored',
            'editable': assets.get(row.get('word')),
        }
        entries[section]['components'].append(component)
        if not component['frontmatter']:
            selections[key] = ([selected], [])
    if actual_order != list(entries) or next_page - 1 != profile['reference_pages']:
        raise ValueError('Reference sequence must cover the standard section tree and all reference pages in order.')
