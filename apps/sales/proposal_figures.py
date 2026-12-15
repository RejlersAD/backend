"""Tender figures in the Method Statement / Execution section (DEC-TP-001, Thomas gap 4).

At generation the selected tender documents are searched for COMPANY-issued figures
(proposal_engine.figures). Each chosen figure is rendered once, exactly as issued, and kept as a
private PNG in the opportunity's Internal folder under ``Proposal figures/``, so reviewer edits
re-render the proposal without tender access. The PNGs are kept in private storage outside the
opportunity folders (like the proposal's Word master), so no extracted image appears among the
bid's documents. A version stores only references (file id, tender file, page, caption);
removing a figure is a normal reviewer edit. Figures stored by earlier builds as Internal files
(``radai-`` ids) still render.
"""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path, PurePosixPath

from django.core.files.base import ContentFile

FIGURE_FOLDER = 'internal'          # earlier builds only
FIGURE_PREFIX = 'Proposal figures/'
STORE_ID = 'figure:'
MAX_TENDER_FILE_BYTES = 80 * 1024 * 1024
MAX_SCANNED_FILES = 200


def _tender_uploads(deal, sources, suffix='.pdf'):
    from .models import OpportunityWorkspaceUpload

    wanted = {}
    for source in sources:
        key = str(source.get('source_key') or '')
        rel = source.get('source_path') or source.get('source_name') or ''
        if key.startswith('upload:') and rel.casefold().endswith(suffix):
            wanted[key.removeprefix('upload:')] = (key, rel)
    uploads = OpportunityWorkspaceUpload.objects.filter(
        pk__in=list(wanted), workspace__opportunity=deal, provider='radai', status='ready')
    return [(upload, *wanted[str(upload.pk)]) for upload in uploads]


def tender_figures(quote, actor, sources, packages):
    """Choose, render and store the tender figures. Returns (figures, findings).

    figures: [{'id', 'file_id', 'source', 'source_key', 'page', 'caption', ...}] in selection order.
    """
    from proposal_engine.figures import DRAWING_FILE, extract_figures, render_figure, scan_images, select_figures
    from proposal_engine.precedence import sort_key, source_rank

    from .private_attachments import download_private_file
    from .technical_proposal_authoring import finding

    deal, findings, candidates, files = quote.deal, [], [], {}
    with tempfile.TemporaryDirectory(prefix='proposal_figures_') as work:
        scanned = 0
        for upload, key, rel in _tender_uploads(deal, sources):
            name = PurePosixPath(rel.replace('\\', '/')).name
            images = scan_images(rel)
            if not (images or DRAWING_FILE.search(name)) or upload.size > MAX_TENDER_FILE_BYTES:
                continue
            if scanned >= MAX_SCANNED_FILES:
                findings.append(finding('INFO', 'TENDER_FIGURES_PARTIAL',
                                        f'Only the first {MAX_SCANNED_FILES} tender drawings and scope documents '
                                        f'were searched for figures.'))
                break
            scanned += 1
            handle, _ = download_private_file(deal, actor, upload.folder_key, f'radai-{upload.pk}')
            path = Path(work) / f'{upload.pk}.pdf'
            with handle:
                path.write_bytes(handle.read())
            try:
                found = extract_figures(path, rel, images=images)
            except Exception:   # a damaged PDF must not stop the proposal build
                findings.append(finding('WARN', 'TENDER_FIGURE_SCAN_FAILED', f'{name}: could not be searched for figures'))
                continue
            for figure in found:
                figure['source_key'] = key
            files[key] = path
            candidates += found
        chosen = select_figures(candidates, authority=lambda figure: sort_key(source_rank(figure['source'])))
        stored = []
        for figure in chosen:
            png = Path(work) / 'png' / f"{figure['id']}.png"
            if render_figure(files[figure['source_key']], figure, png) is None:
                continue
            figure['file_id'] = _store(quote, actor, figure, png.read_bytes())
            stored.append(figure)
    if stored:
        findings.append(finding('INFO', 'TENDER_FIGURES_USED',
                                f'{len(stored)} figure(s) from the tender documents are shown in the method statement, '
                                f'as issued, with their source; review their placement and captions.'))
    else:
        findings.append(finding('INFO', 'NO_TENDER_FIGURES',
                                'No captioned figure, plot plan, layout or drawing sheet was found in the selected '
                                'tender documents; the method statement uses text only.'))
    return stored, findings


def _store_dir(deal):
    return f'proposal-figures/{deal.pk}/'


def _store(quote, actor, figure, data):
    """The figure's PNG in private storage (not an opportunity document); reused when unchanged."""
    from .private_attachments import _storage

    storage, _ = _storage()
    digest = hashlib.sha256(data).hexdigest()
    name = f"{_store_dir(quote.deal)}{figure['id']}-{digest[:16]}.png"
    if not storage.exists(name):
        name = storage.save(name, ContentFile(data))
    return STORE_ID + name


def figure_images(deal, blocks_by_section, directory):
    """{figure_id: local PNG path} for the figure blocks of a render (no tender access)."""
    from .models import OpportunityWorkspaceUpload
    from .private_attachments import _storage
    from .proposal_evidence import materialize

    wanted, stored = {}, {}
    for blocks in blocks_by_section:
        for block in blocks or []:
            file_id = str(block.get('file_id') or '') if block.get('type') == 'figure' else ''
            if file_id.startswith('radai-'):
                wanted[file_id.removeprefix('radai-')] = block['figure_id']
            elif file_id.startswith(STORE_ID + _store_dir(deal)):   # only this opportunity's figures
                stored[file_id.removeprefix(STORE_ID)] = block['figure_id']
    paths = {}
    if stored:
        storage, _ = _storage()
        for name, figure_id in stored.items():
            if '..' in name or not storage.exists(name):
                continue
            target = Path(directory) / 'figures' / PurePosixPath(name).name
            target.parent.mkdir(parents=True, exist_ok=True)
            with storage.open(name, 'rb') as source:
                target.write_bytes(source.read())
            paths[figure_id] = target
    if wanted:
        uploads = OpportunityWorkspaceUpload.objects.filter(
            pk__in=list(wanted), workspace__opportunity=deal, folder_key=FIGURE_FOLDER, provider='radai',
            status='ready', source_path__startswith=FIGURE_PREFIX)
        for upload in uploads:
            paths[wanted[str(upload.pk)]] = materialize([upload], Path(directory) / 'figures' / str(upload.pk))[0]
    return paths


def with_images(drafted, images):
    """A copy of the render input whose figure blocks carry their local image path."""
    out = {}
    for key, value in drafted.items():
        entry = dict(value)
        if any(block.get('type') == 'figure' for block in entry.get('blocks') or []):
            entry['blocks'] = [dict(block, image_path=str(images[block['figure_id']]))
                               if block.get('type') == 'figure' and block.get('figure_id') in images else block
                               for block in entry['blocks']]
        out[key] = entry
    return out
