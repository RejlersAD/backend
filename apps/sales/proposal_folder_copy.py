"""Start a bid's Technical Proposal folder from a chosen past bid (DEC-TP-001, Thomas layout).

Rejlers prepares each technical proposal from a previous bid's folder. RADAI copies the chosen
bid's Technical Proposal folder into this opportunity's Proposal folder, restructured into the
Sales Proposal Engineering layout (one document per topic, `proposal_engine.topics`), as 0043
subfolders. The copy still carries the past bid's identification and text; the folder update that
follows each generation replaces them for this bid (identification, drafted chapters, registers).
Reading the past bid needs export access to it; writing needs update access to this proposal.
"""
from __future__ import annotations

import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.exceptions import ValidationError

MAX_CANDIDATES = 50


def folder_source(actor, quote_id):
    """This bid's folder state and the past bids it can start from."""
    from .bid_preparation import visible_deals
    from .models import Deal, OpportunityWorkspaceUpload
    from .proposal_folder_update import PROPOSAL_FOLDER, technical_proposal_files
    from .proposal_workspace_service import _actor, _quote

    quote = _quote(actor, quote_id)
    rows = technical_proposal_files(quote.deal)
    with_proposal_files = OpportunityWorkspaceUpload.objects.filter(
        folder_key=PROPOSAL_FOLDER, status='ready').values('workspace__opportunity_id')
    deals = Deal.objects.filter(pk__in=visible_deals(_actor(actor))).filter(pk__in=with_proposal_files)
    candidates = []
    for deal in deals.exclude(pk=quote.deal_id).order_by('-created_at')[:MAX_CANDIDATES * 4]:
        try:
            files = len(technical_proposal_files(deal))
        except ValidationError:   # more than one Technical Proposal folder: not a clean source
            continue
        if files:
            candidates.append({'deal_id': str(deal.pk), 'deal_code': deal.deal_code, 'deal_name': deal.deal_name,
                               'files': files})
        if len(candidates) >= MAX_CANDIDATES:
            break
    return {'has_folder': bool(rows), 'folder': rows[0][2] if rows else '', 'files': len(rows),
            'candidates': candidates}


def copy_from_bid(actor, quote_id, source_deal_id, request_id):
    """Copy a past bid's Technical Proposal folder (in RADAI) into this bid, in Thomas's layout."""
    from proposal_engine.inputs import refuse

    refuse("A past bid's Technical Proposal folder")
    from .bid_preparation import visible_deals
    from .private_attachments import download_private_file
    from .proposal_folder_update import PROPOSAL_FOLDER, technical_proposal_files
    from .proposal_workspace_service import _actor

    quote = _target(actor, quote_id, request_id)
    source = visible_deals(_actor(actor)).filter(pk=source_deal_id).first()
    if source is None or source.pk == quote.deal_id:
        raise ValidationError({'source': 'Choose a past bid you can open.'})
    rows = technical_proposal_files(source)
    if not rows:
        raise ValidationError({'source': f'{source.deal_code} has no Technical Proposal folder.'})
    with tempfile.TemporaryDirectory(prefix='proposal_copy_') as work:
        source_root = Path(work) / 'source'
        for upload, rel, _ in rows:
            handle, _ = download_private_file(source, actor, PROPOSAL_FOLDER, f'radai-{upload.pk}')
            target = source_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with handle:
                target.write_bytes(handle.read())
        return _store_layout(actor, quote, source_root, Path(work), request_id, source.deal_code,
                             {'source_deal_id': str(source.pk)})


MAX_ZIP_FILES = 2000
MAX_ZIP_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_ZIP_RATIO = 200


def copy_from_zip(actor, quote_id, uploaded, request_id):
    """Copy a past bid's Technical Proposal folder uploaded as a ZIP (e.g. a bid never kept in RADAI)."""
    from proposal_engine.inputs import refuse

    refuse("A past bid's Technical Proposal folder")
    from .proposal_folder_update import ROOT_SEGMENT
    from .zip_import import _safe_path, max_entry_bytes

    quote = _target(actor, quote_id, request_id)
    name = str(getattr(uploaded, 'name', '') or '')
    if not name.casefold().endswith('.zip'):
        raise ValidationError({'file': "Upload the past bid's Technical Proposal folder as a .zip file."})
    with tempfile.TemporaryDirectory(prefix='proposal_zip_') as work:
        source_root = Path(work) / 'source'
        try:
            archive = zipfile.ZipFile(uploaded)
        except zipfile.BadZipFile:
            raise ValidationError({'file': 'The file is not a readable ZIP archive.'}) from None
        with archive:
            entries = [info for info in archive.infolist() if not info.is_dir()]
            if not entries or len(entries) > MAX_ZIP_FILES:
                raise ValidationError({'file': f'The archive must hold between 1 and {MAX_ZIP_FILES} files.'})
            if sum(info.file_size for info in entries) > MAX_ZIP_TOTAL_BYTES:
                raise ValidationError({'file': 'The archive is too large once extracted.'})
            paths = [info.filename.replace('\\', '/') for info in entries]
            # The folder may be zipped from its parent ("03_Proposal/2. Technical Proposal/...").
            segments = [next((i for i, part in enumerate(path.split('/')[:-1]) if ROOT_SEGMENT.search(part)), None)
                        for path in paths]
            found = [i for i in segments if i is not None]
            top = paths[0].split('/')[0]
            common = top + '/' if all('/' in path and path.split('/')[0] == top for path in paths) else ''
            for info, path, index in zip(entries, paths, segments):
                if not _safe_path(path) or info.file_size > max_entry_bytes() or (
                        info.compress_size and info.file_size / info.compress_size > MAX_ZIP_RATIO):
                    raise ValidationError({'file': f'The archive entry {path[:120]} is not allowed.'})
                if found:
                    if index is None:
                        continue   # outside the Technical Proposal folder
                    relative = '/'.join(path.split('/')[index + 1:])
                else:
                    relative = path[len(common):] if common else path
                if not relative or relative.split('/')[-1].startswith(('~$', '.')):
                    continue
                target = source_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(info))
        if not source_root.exists():
            raise ValidationError({'file': 'The archive holds no Technical Proposal files.'})
        return _store_layout(actor, quote, source_root, Path(work), request_id, name, {'zip': name[:200]})


def _target(actor, quote_id, request_id):
    from .proposal_folder_update import technical_proposal_files
    from .proposal_workspace_service import _quote

    if not isinstance(request_id, uuid.UUID):
        raise ValidationError({'request_id': 'Provide a request_id (UUID).'})
    quote = _quote(actor, quote_id, write=True)
    if technical_proposal_files(quote.deal):
        raise ValidationError({'folder': 'This bid already has a Technical Proposal folder.'})
    return quote


def ensure_bid_structure(actor, deal, *, provision_defaults=False):
    """Sales Proposal Engineering's bid folders (03_Proposal / 04_Internal) and the Technical
    Proposal topic folders, created when missing. Returns {name: subfolder id} for the Proposal folders.
    """
    from proposal_engine.config import load_config

    from .private_attachments import create_private_subfolder
    from .proposal_folder_update import PROPOSAL_FOLDER

    layout = load_config(None)['thomas_layout']
    create = create_private_subfolder
    groups = ((PROPOSAL_FOLDER, layout.get('proposal_folders') or [layout['folder']]),
              (INTERNAL_FOLDER, layout.get('internal_folders') or []))
    if provision_defaults:
        from functools import partial

        create = partial(create, provision=True)
        groups = ((PROPOSAL_FOLDER, [layout['folder']]),)
    ids = {}
    for key, names in groups:
        for name in names:
            folder_id = _subfolder_id(actor, deal, key, (name,), create)
            if key == PROPOSAL_FOLDER:
                ids[name] = folder_id
    cache = {}
    for topic in layout.get('topic_folders') or []:
        _subfolder_id(actor, deal, PROPOSAL_FOLDER, (layout['folder'], topic), create, cache)
    return ids


# Source path of files RADAI put in the folder (past-bid copies, template documents): they are
# never treated as company evidence a reviewer uploaded.
LAYOUT_MARK = 'RADAI layout/'


def placed_by_radai(upload):
    """Whether an upload (or the first version of its document) was placed by RADAI."""
    root = upload.document.root_upload if upload.document_id else upload
    return str(root.source_path or '').startswith(LAYOUT_MARK)


INTERNAL_FOLDER = 'internal'


def _subfolder_id(actor, deal, key, parts, create, cache=None):
    """The id of the subfolder chain `parts` in standard folder `key`, created when missing."""
    from .models import OpportunityFolder
    from .private_attachments import SUBFOLDER_PREFIX

    cache = {} if cache is None else cache
    parent = None
    for depth in range(1, len(parts) + 1):
        chain = tuple(parts[:depth])
        if chain not in cache:
            existing = OpportunityFolder.objects.filter(
                workspace__opportunity=deal, folder_key=key, name=chain[-1],
                parent_id=parent[len(SUBFOLDER_PREFIX):] if parent else None).first()
            cache[chain] = (SUBFOLDER_PREFIX + str(existing.pk) if existing else
                            create(deal, actor, key, chain[-1], parent_id=parent)['id'])
        parent = cache[chain]
    return parent


def _upload_tree(actor, quote, out_root, request_id, root_name):
    """Store every file under `out_root` in the Proposal folder's `root_name`, keeping subfolders."""
    from .models import OpportunityWorkspaceUpload
    from .private_attachments import create_private_subfolder, upload_private_file
    from .proposal_folder_update import PROPOSAL_FOLDER

    cache, stored = {}, 0
    for path in sorted(p for p in out_root.rglob('*') if p.is_file()):
        rel = PurePosixPath(path.relative_to(out_root).as_posix())
        folder_id = _subfolder_id(actor, quote.deal, PROPOSAL_FOLDER, (root_name, *rel.parts[:-1]),
                                  create_private_subfolder, cache)
        result, _ = upload_private_file(quote.deal, actor, PROPOSAL_FOLDER,
                                        SimpleUploadedFile(path.name, path.read_bytes()),
                                        uuid.uuid5(request_id, rel.as_posix()), subfolder_id=folder_id)
        OpportunityWorkspaceUpload.objects.filter(pk=result['id'][len('radai-'):]).update(
            source_path=LAYOUT_MARK + rel.as_posix())
        stored += 1
    return stored


def _template(actor, quote):
    """(authored config, letter facts) for documents built from the Rejlers template."""
    from datetime import date

    from django.conf import settings
    from proposal_engine.authored import load_authored_config

    from .proposal_folder_update import new_identification

    authored = load_authored_config(getattr(settings, 'SALES_PROPOSAL_STANDARD_CONFIG', '') or None)
    try:
        values, _ = new_identification(quote, actor)
    except Exception:   # identification is filled again by the folder update after each build
        values = {}
    facts = {'tender_title': values.get('rft_title'), 'client': values.get('client'),
             'rft_number': values.get('rft_number'), 'validity_days': values.get('validity_days'),
             'date': date.today().strftime('%d %B %Y'),
             'revision': str(max(quote.technical_proposal_versions.count() - 1, 0))}
    return authored, facts


def _store_layout(actor, quote, source_root, work, request_id, label, audit):
    """Restructure a past bid's folder into Thomas's layout and store it in this bid."""
    from proposal_engine.config import load_config
    from proposal_engine.topics import restructure, template_document

    from .workflow import _audit

    config = load_config(None)
    layout = config['thomas_layout']
    out_root = work / 'out'
    excluded = [item['match'] for item in config.get('reference_only') or []] + list(layout.get('drop') or [])
    authored, facts = _template(actor, quote)
    created, findings = restructure(
        source_root, out_root, layout, excluded=excluded, variant_markers=config.get('variant_markers') or [],
        fallback=lambda name, target: template_document(name, target, authored, quote.deal.deal_code, facts))
    ensure_bid_structure(actor, quote.deal)
    copied = _upload_tree(actor, quote, out_root, request_id, layout['folder'])
    _audit(quote.deal, actor, 'technical_proposal_folder_copied',
           data={'quote_id': str(quote.pk), 'files': copied, **audit})
    return {'copied': copied, 'source': label, 'folder': layout['folder'], 'documents': created,
            'findings': [{'severity': s, 'code': c, 'message': m} for s, c, m in findings]}


def create_default_folder(actor, quote, request_id):
    """Thomas's Technical Proposal folder from the Rejlers company template (no past bid).

    Used when a bid is generated without a folder: the bid folder structure is created and each
    topic subfolder gets its document with the Rejlers letterhead and chapter headings; the folder
    update after the build fills them for this bid.
    """
    from proposal_engine.config import load_config
    from proposal_engine.topics import default_folder

    from .proposal_folder_update import technical_proposal_files
    from .workflow import _audit

    if technical_proposal_files(quote.deal):
        return None
    layout = load_config(None)['thomas_layout']
    authored, facts = _template(actor, quote)
    with tempfile.TemporaryDirectory(prefix='proposal_default_') as work:
        names = default_folder(Path(work), authored, quote.deal.deal_code, facts)
        ensure_bid_structure(actor, quote.deal)
        _upload_tree(actor, quote, Path(work), request_id, layout['folder'])
    _audit(quote.deal, actor, 'technical_proposal_folder_created',
           data={'quote_id': str(quote.pk), 'files': len(names), 'source': 'rejlers_template'})
    return {'copied': len(names), 'source': 'Rejlers company template', 'folder': layout['folder'],
            'documents': [{'name': name, 'from': 'Rejlers company template', 'chapters': []} for name in names],
            'findings': []}
