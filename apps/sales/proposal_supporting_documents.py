"""Default references in the existing Sales proposal folders (DEC-TP-001/002)."""
from hashlib import sha256
from pathlib import PurePosixPath
import json
import re
import unicodedata
from uuid import uuid4

from django.db import transaction
from rest_framework.exceptions import ValidationError

from .models import Deal, OpportunityWorkspace, OpportunityWorkspaceUpload
from .opportunity_workspace import _actor, require_access


PREFIX = 'sales-proposal-supporting-documents/'
SOURCE_PREFIX = 'RADAI proposal defaults/'
SENSITIVE = {'resources', 'personnel', 'hse'}
CUSTOM_ROLES = {
    'Relevant Project References': 'experience',
    'Project Organization Chart': 'resources',
    'Key Personnel & CVs': 'personnel',
    'Project Schedule': 'schedule',
}


def blob_name(digest):
    return f'{PREFIX}objects/{digest}'


def is_shared_default(upload):
    return (upload.provider == 'radai' and upload.folder_key == 'proposal'
            and bool((upload.result or {}).get('proposal_default'))
            and bool(re.fullmatch(r'[0-9a-f]{64}', upload.sha256 or ''))
            and upload.storage_name == blob_name(upload.sha256))


def _root(upload):
    return upload.document.root_upload if upload.document_id else upload


def _information(upload):
    if upload.folder_key != 'proposal' or not upload.subfolder_id:
        return None
    if (upload.subfolder.parent is None or upload.subfolder.parent.parent_id is not None
            or upload.subfolder.parent.name != '2. Technical Proposal'):
        return None
    root = _root(upload)
    entry = (root.result or {}).get('proposal_default')
    if entry:
        return entry
    if (root.source_path or '').startswith(('RADAI layout/', 'RADAI PDF/', 'Proposal evidence/')):
        return None
    role = CUSTOM_ROLES.get(upload.subfolder.name)
    if upload.subfolder.name == 'Project Execution Plan' and re.search(r'\bhse\b', upload.name, re.I):
        role = 'hse'
    if role and PurePosixPath(upload.name).suffix.casefold() in {'.pdf', '.docx', '.doc', '.pptx', '.ppt', '.xlsx', '.xls'}:
        return {'role': role, 'kind': 'support', 'selected': True}
    return None


def supporting_projection(upload):
    entry = _information(upload)
    if entry is None:
        return {}
    metadata = _root(upload).result or {}
    shared = is_shared_default(upload)
    initially_selected = entry['selected'] or (entry['kind'] == 'declaration' and not shared)
    return {'proposal_support': {'default': shared, 'role': entry['role'],
                                 'formatting_reference': entry['kind'] == 'formatting',
                                 'included': metadata.get('proposal_included', initially_selected)}}


def set_inclusion(deal, actor, file_id, payload):
    from .private_attachments import _file, _identity, _project

    if not isinstance(payload, dict) or set(payload) != {'proposal_included', 'expected_token'} or type(payload['proposal_included']) is not bool:
        raise ValidationError({'proposal_included': 'Provide a selection and the current document version token.'})
    from .document_versions import head_token
    from .workflow import _audit

    with transaction.atomic():
        Deal.objects.select_for_update(no_key=True).get(pk=deal.pk)
        actor = _actor(actor.pk)
        upload = _file(deal, actor, 'proposal', file_id, 'create', 'update')
        _identity(upload)
        entry = _information(upload)
        if (not entry or entry['kind'] == 'formatting' or head_token(upload) != payload['expected_token']
                or (upload.document_id and upload.document.head_upload_id != upload.pk)):
            raise ValidationError({'file': 'Refresh and select the current version of an applicable supporting document.'})
        root = _root(upload)
        root.result = {**(root.result or {}), 'proposal_included': payload['proposal_included']}
        root.save(update_fields=['result'])
        _audit(deal, actor, 'proposal_supporting_document_selection', data={
            'upload_id': str(upload.pk), 'included': payload['proposal_included']})
        return _project(upload, actor)


def catalog(storage):
    """Read immutable imports, retaining earlier slots when the next ZIP omits them."""
    from proposal_engine.inputs import refuse

    # The ZIP-imported defaults were taken from past bid folders; the tailored engine uses the
    # approved Company Evidence Library (company_evidence.catalog_entries) only.
    refuse('Default supporting documents imported from past bids')
    folder = f'{PREFIX}catalog'
    try:
        _, manifests = storage.listdir(folder)
    except FileNotFoundError:
        return {}
    entries = {}
    for name in sorted(manifests):
        if not re.fullmatch(r'[0-9]{20}-[a-f0-9]{32}\.json', name):
            continue
        try:
            with storage.open(f'{folder}/{name}', 'rb') as handle:
                rows = json.load(handle)
        except json.JSONDecodeError:
            continue  # local storage can expose a newly written manifest before save completes
        for entry in rows:
            entries[entry['slot']] = entry | {'release': name}
    return entries


def ensure_defaults(deal, actor, library_only=False):
    """Provision references on first use, reusing the canonical bid folder initializer. With
    `library_only` (tailored builds, DEC-TP-004) only the approved Company Evidence Library is used."""
    from .document_versions import head_token, materialize_document, publish_version, reserve_version
    from .private_attachments import _release_name, _storage
    from .proposal_folder_copy import ensure_bid_structure
    from .models import OpportunityFolder
    from proposal_engine.config import load_config

    from .company_evidence import catalog_entries

    require_access(actor, deal)
    storage, fingerprint = _storage()
    # The ZIP-imported default collection plus the approved Company Evidence Library (DEC-TP-003).
    entries = {**({} if library_only else catalog(storage)), **catalog_entries()}
    if not entries:
        return
    layout = load_config(None)['thomas_layout']
    with transaction.atomic():
        Deal.objects.select_for_update(no_key=True).get(pk=deal.pk)
        actor = _actor(actor.pk)
        require_access(actor, deal)
        workspace, _ = OpportunityWorkspace.objects.get_or_create(opportunity=deal)
        folders = {folder.name: folder for folder in OpportunityFolder.objects.filter(
            workspace=workspace, folder_key='proposal', parent__name=layout['folder'], parent__parent__isnull=True)}
        if not {entry['topic'] for entry in entries.values()} <= folders.keys():
            ensure_bid_structure(actor, deal, provision_defaults=True)
            folders = {folder.name: folder for folder in OpportunityFolder.objects.filter(
                workspace=workspace, folder_key='proposal', parent__name=layout['folder'], parent__parent__isnull=True)}
        roots = {row.result['proposal_default']['slot']: row for row in OpportunityWorkspaceUpload.objects.filter(
            workspace=workspace, folder_key='proposal', source_path__startswith=SOURCE_PREFIX, version_number=1,
            status='ready', result__has_key='proposal_default').select_related('document__head_upload')}
        existing_names = set(OpportunityWorkspaceUpload.objects.filter(workspace=workspace, folder_key='proposal',
            provider='radai', version_number=1, status__in=('ready', 'uploading')).values_list('subfolder_id', 'normalized_name'))
        from types import SimpleNamespace

        for slot, entry in entries.items():
            root = roots.get(slot)
            name = entry['name']
            folder = folders[entry['topic']]
            normalized = sha256(unicodedata.normalize('NFC', name).casefold().encode()).hexdigest()
            prepared = {'sha256': entry['sha256'], 'size': entry['size'], 'storage_encoding': 'identity',
                        'stored_sha256': entry['sha256'], 'stored_size': entry['size']}
            document = None
            if root:
                document = root.document
                head = document.head_upload
                if (not is_shared_default(head) or document.pending_upload_id or head.sha256 == entry['sha256']
                        or entry['release'] <= head.result['proposal_default']['release']):
                    continue
                row = reserve_version(document, head, actor, SimpleNamespace(name=name), uuid4(), prepared, fingerprint,
                                      normalized, head_token(head, document), 'Updated default supporting document')
            else:
                if (folder.pk, normalized) in existing_names:
                    continue  # preserve the opportunity's file, including its independent history
                _release_name(workspace, 'proposal', normalized, folder)
                row = OpportunityWorkspaceUpload(workspace=workspace, subfolder=folder, request_id=uuid4(), actor=None,
                    folder_key='proposal', provider='radai', name=name, normalized_name=normalized,
                    storage_fingerprint=fingerprint, revision_note='Default supporting document', **prepared)
            row.status = 'ready'
            row.mime_type = 'application/pdf'
            row.source_path = f'{SOURCE_PREFIX}{slot}/{name}'
            row.storage_name = blob_name(row.sha256)
            row.result = {'proposal_default': entry}
            row.save()
            if document:
                document.pending_upload = row
                document.save(update_fields=['pending_upload'])
                publish_version(row, document)
            else:
                materialize_document(row)


def _library_entry(upload):
    """The Company Evidence Library entry of a provisioned, unchanged library file (DEC-TP-003)."""
    entry = (upload.result or {}).get('proposal_default') or {}
    return entry if entry.get('kind') == 'library' and is_shared_default(upload) else None


OTHER_BID_CODE = re.compile(r'\bQ-\d{5,7}\b', re.I)


def made_for_another_bid(upload, deal):
    """Whether a file in this bid's folders was made for another bid (RADAI_PROPOSAL_RULES §6), whatever
    its type: pages taken from an archived proposal, any default document imported from past bid
    folders (schedules, project references, charts, questionnaires, extracted company pages), or a file
    named with another opportunity's quote number. Approved Company Evidence Library documents and the
    bid team's own uploads are not."""
    from .proposal_evidence import archived_evidence

    if archived_evidence(upload):
        return True
    entry = (upload.result or {}).get('proposal_default') or (_root(upload).result or {}).get('proposal_default')
    if entry and entry.get('kind') != 'library':
        if is_shared_default(upload):
            return True
        # The same bytes as an imported default are still the other bid's document; a new version
        # the bid team uploaded is this bid's own.
        if upload.document_id and any(is_shared_default(row) for row in
                                      upload.document.revisions.filter(sha256=upload.sha256)):
            return True
    codes = {code.upper() for code in OTHER_BID_CODE.findall(upload.name or '')}
    codes.discard(str(deal.deal_code or '').upper())
    return bool(codes) and Deal.objects.filter(deal_code__in=codes).exclude(pk=deal.pk).exists()


def _library_findings(entry, state, document, key, sections):
    """(include, finding or None) for one provisioned library document."""
    title = entry['library']['title']
    section = sections.get(key, {}).get('title') or key
    if state == 'retired':
        return False, {'severity': 'WARN', 'code': 'STATIC_ASSET_RETIRED', 'section': key,
                       'message': f'{title}: withdrawn from the Company Evidence Library, so it is not enclosed '
                                  f'in {section}.'}
    if state == 'expired':
        return False, {'severity': 'ERROR', 'code': 'STATIC_ASSET_EXPIRED', 'section': key,
                       'message': f'{title}: expired on {document.valid_until.isoformat()} and is not enclosed in '
                                  f'{section}. Approve the renewed document in the Company Evidence Library, or '
                                  f'exclude it from this bid.'}
    if state == 'expiring':
        return True, {'severity': 'WARN', 'code': 'STATIC_ASSET_EXPIRING', 'section': key,
                      'message': f'{title}: expires on {document.valid_until.isoformat()}. Check it is still valid '
                                 f'at submission.'}
    return True, None


def selected_supporting_documents(deal, config, issues=None, *, tailored_state=None):
    """({section key: [uploads]}, governed hashes). `issues`, when a list, receives library findings
    (dicts with severity, code, section, message) for expired, expiring, retired or unplaced documents."""
    from .company_evidence import library_status
    from .document_versions import current_uploads

    roles = {section.get('evidence_role', section['key']): section['key'] for section in config['sections']
             if section['kind'] in {'authored', 'evidence'}}
    sections = {section['key']: section for section in config['sections']}
    uploads = list(current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, status='ready', provider='radai', folder_key='proposal',
        subfolder__parent__name='2. Technical Proposal', subfolder__parent__parent__isnull=True,
    )).select_related('subfolder__parent', 'document__root_upload').order_by('created_at', 'pk'))
    library = library_status([entry for upload in uploads if (entry := _library_entry(upload))])
    mapped, governed_hashes, candidates = {}, set(), []
    for upload in uploads:
        entry = _information(upload)
        if (_root(upload).result or {}).get('proposal_default'):
            governed_hashes.update((_root(upload).sha256, upload.sha256))
        if not entry or not supporting_projection(upload)['proposal_support']['included'] or entry['kind'] == 'formatting':
            continue
        role = entry['role']
        key = roles.get(role) or (roles.get('execution') if role == 'experience' else None)
        if entry.get('roles'):   # a library category: the first of its roles this structure has
            key = next((roles[name] for name in entry['roles'] if name in roles), None)
        current = _library_entry(upload)
        if current:
            state, document = library[current['library']['id']]
            if tailored_state is not None:
                if (document and document.sha256 == upload.sha256 and state in ('valid', 'expiring')
                        and not made_for_another_bid(upload, deal)):
                    candidates.append((upload, current, state))
                continue
            if key is None:
                if issues is not None and state != 'retired':
                    issues.append({'severity': 'INFO', 'code': 'STATIC_ASSET_NOT_PLACED', 'section': None,
                                   'message': f"{current['library']['title']}: the tender's bid structure has no "
                                              f"matching section, so it is not enclosed."})
                continue
            include, issue = _library_findings(current, state, document, key, sections)
            if issue and issues is not None:
                issues.append(issue)
            if not include:
                continue
        if entry['kind'] == 'declaration':
            key = next((row['key'] for row in config['sections'] if row.get('rft')
                        and (row['rft'].get('instructions') or '').strip().casefold().strip('.') not in {'n/a', 'not applicable'}
                        and re.search(role, row['title'], re.I)), None)
        if key:
            mapped.setdefault(key, []).append(upload)
    if tailored_state is not None:
        from .tailored_authoring import place_company_documents

        placed = place_company_documents(config, candidates, tailored_state, issues)
        for key, rows in placed.items():
            mapped.setdefault(key, []).extend(rows)
            for upload in rows:
                entry = _library_entry(upload)
                state, document = library[entry['library']['id']]
                _, issue = _library_findings(entry, state, document, key, sections)
                if issue and issues is not None:
                    issues.append(issue)
    return mapped, governed_hashes


def default_draft_evidence(upload):
    entry = (upload.result or {}).get('proposal_default') or (_root(upload).result or {}).get('proposal_default')
    if entry and entry['kind'] == 'library':
        # Approved once in the Company Evidence Library (DEC-TP-003): no per-bid approval. A file
        # the bid team replaced in its own folder is its own current-bid document.
        if not is_shared_default(upload):
            return {}
        library = entry['library']
        return {'origin': f"Company Evidence Library / {library['title']} (version {library['version']})",
                'source_pages': f"1-{entry['pages']}", 'source_hashes': [entry['sha256']],
                'reuse_status': 'company_reference',
                'library': {'id': library['id'], 'title': library['title'], 'version': library['version']}}
    if entry and entry['kind'] == 'company_reference' and is_shared_default(upload):
        return {'origin': f"Default supporting documents / {entry['source_name']}",
                'source_pages': entry['source_pages'], 'source_hashes': [entry['source_sha256']],
                'reuse_status': 'company_reference'}
    if not entry or (entry['role'] not in SENSITIVE and entry['kind'] != 'declaration'):
        return {}
    if not is_shared_default(upload):
        match = upload.document.revisions.filter(sha256=upload.sha256, storage_name=blob_name(upload.sha256)).first()
        if not match or not is_shared_default(match):
            return {}
        entry = match.result['proposal_default']
    return {'origin': 'Default supporting documents', 'source_pages': f"1-{entry['pages']}",
            'source_hashes': [upload.sha256], 'reuse_status': 'pending_approval'}


def company_personnel_disciplines(records):
    """Reuse disciplines from the pinned company roster without carrying over employee details."""
    from proposal_engine.config import load_config

    profiles = load_config(None)['thomas_layout'].get('supporting_default_disciplines') or {}
    for record in records:
        if disciplines := profiles.get(record['sha256']):
            return disciplines, record['id']
    return [], None
