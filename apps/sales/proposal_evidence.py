"""Company evidence enclosed in a Technical Proposal's evidence sections (DEC-TP-001).

Reviewers upload the evidence a section needs (project references, organisation charts, CVs,
subcontractor lists) from the proposal's Evidence review. Files are private RADAI documents filed in
the section's topic folder of Proposal / 2. Technical Proposal (Sales Proposal Engineering
structure, `thomas_layout.evidence_folders`), and existing storage, versioning and access rules
apply. Each keeps ``Proposal evidence/<section>/<name>`` as its source path, which ties it to its
section; the folder update never edits it. The next build encloses them as that section of the PDF.
Evidence uploaded before this layout stays in the Internal folder and is still enclosed.
"""
from __future__ import annotations

import re
import shutil
from functools import lru_cache
from pathlib import Path

from django.db import transaction
from rest_framework.exceptions import ValidationError

EVIDENCE_FOLDER = 'proposal'
LEGACY_EVIDENCE_FOLDER = 'internal'
EVIDENCE_PREFIX = 'Proposal evidence/'
ARCHIVE_MARKER = '/Historical reference/'
EVIDENCE_TYPES = ('.pdf', '.docx', '.doc', '.pptx', '.ppt', '.xlsx', '.xls')
MAX_EVIDENCE_FILES = 20


def is_company_evidence(folder_key, source_path):
    """Company evidence enclosed in a proposal section (analysed and selectable like the tender
    documents, although it sits in the Technical Proposal folder)."""
    return folder_key in (EVIDENCE_FOLDER, LEGACY_EVIDENCE_FOLDER) and str(source_path or '').startswith(EVIDENCE_PREFIX)


def accepts_evidence(section):
    """Evidence sections, and authored sections that list documents a reviewer may enclose."""
    return section['kind'] == 'evidence' or (section['kind'] in {'authored', 'letter'} and bool(section.get('evidence')))


def archive_provenance(source_path):
    path = str(source_path or '')
    if not path.startswith(EVIDENCE_PREFIX) or ARCHIVE_MARKER not in path:
        return None
    parts = path.split(ARCHIVE_MARKER, 1)[1].split('/', 3)
    if len(parts) != 4:
        return None
    origin, parents, source_pages, _ = parts
    return {'origin': origin, 'source_pages': source_pages, 'source_hashes': parents.split(','),
            'reuse_status': 'pending_approval'}


def archived_evidence(upload):
    return archive_provenance(upload.source_path)


def attachment_record(upload):
    from .proposal_supporting_documents import default_draft_evidence, supporting_projection

    return {'id': f'radai-{upload.pk}', 'name': upload.name, 'sha256': upload.sha256, 'bytes': upload.size,
            **supporting_projection(upload), **(archived_evidence(upload) or default_draft_evidence(upload))}


def evidence_section_keys(cfg):
    return [section['key'] for section in cfg['sections'] if accepts_evidence(section)]


def replacing_section_keys(cfg):
    """Authored sections whose uploaded document replaces the drafted text (signed statements)."""
    return [section['key'] for section in cfg['sections']
            if accepts_evidence(section) and section.get('evidence_mode') == 'replace']


def _evidence_config(quote):
    from .proposal_engine_service import version_config

    latest = quote.technical_proposal_versions.order_by('-version').first()
    return version_config(latest.content if latest else None)


def _evidence_section(quote, section_key):
    cfg = _evidence_config(quote)
    section = next((item for item in cfg['sections'] if item['key'] == section_key), None)
    if section is None or not accepts_evidence(section):
        raise ValidationError({'section_key': 'Choose a proposal section that takes company evidence.'})
    return section, cfg


def _uploads(deal, section_key):
    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload

    return current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', folder_key__in=(EVIDENCE_FOLDER, LEGACY_EVIDENCE_FOLDER),
        status='ready', source_path__startswith=f'{EVIDENCE_PREFIX}{section_key}/',
    )).order_by('created_at', 'pk')


def _item(upload):
    from .proposal_supporting_documents import default_draft_evidence, supporting_projection

    return {'id': f'radai-{upload.pk}', 'name': upload.name, 'size': upload.size,
            'uploaded_at': upload.created_at.isoformat(),
            'uploaded_by': (upload.actor.get_full_name() or upload.actor.username) if upload.actor else None,
            **supporting_projection(upload), **(archived_evidence(upload) or default_draft_evidence(upload))}


def list_evidence(actor, quote_id, section_key):
    from .proposal_workspace_service import _quote

    from .proposal_company_templates import TEMPLATE_IDS, apply_templates

    quote = _quote(actor, quote_id)
    section, cfg = _evidence_section(quote, section_key)
    assigned = {row.pk for row in _uploads(quote.deal, section_key)}
    evidence = {section_key: evidence_uploads(quote.deal, cfg)[section_key]}
    manifest = {section_key: [attachment_record(upload) for upload in evidence[section_key]]}
    apply_templates(cfg, evidence, manifest)   # as the build encloses them
    uploads = iter(evidence[section_key])
    files = []
    for record in manifest[section_key]:
        if record['id'] in TEMPLATE_IDS:
            files.append({**record, 'size': record['bytes'], 'folder': 'Company template'})
            continue
        upload = next(uploads)
        files.append(_item(upload) if upload.pk in assigned else
                     dict(_item(upload), folder=upload.subfolder.name if upload.subfolder else 'Linked evidence'))
    return {'section_key': section_key, 'required': list(section.get('evidence') or []),
            'accepted_types': list(EVIDENCE_TYPES), 'files': files}


def add_evidence(actor, quote_id, section_key, uploaded, request_id, *, archive=None):
    from .models import OpportunityWorkspaceUpload
    from .private_attachments import upload_private_file
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id, write=True)
    section, _ = _evidence_section(quote, section_key)
    name = str(getattr(uploaded, 'name', '') or '')
    if not name.lower().endswith(EVIDENCE_TYPES):
        raise ValidationError({'file': 'Upload a PDF, Word, PowerPoint or Excel file.'})
    if _uploads(quote.deal, section_key).count() >= MAX_EVIDENCE_FILES:
        raise ValidationError({'file': f'A section can enclose at most {MAX_EVIDENCE_FILES} evidence files.'})
    source_path = f'{EVIDENCE_PREFIX}{section_key}/{name}'
    if archive:
        origin, parents, pages = archive
        if (not name.casefold().endswith('.pdf') or not re.fullmatch(r'[A-Za-z0-9 ._-]{1,70}', origin)
                or not re.fullmatch(r'[0-9a-f]{64}(?:,[0-9a-f]{64}){0,2}', parents)
                or not re.fullmatch(r'\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*', pages)):
            raise ValidationError({'evidence': 'Historical evidence needs a verified PDF origin, hashes and page ranges.'})
        source_path = f'{EVIDENCE_PREFIX}{section_key}{ARCHIVE_MARKER}{origin}/{parents}/{pages}/{name}'
    # The provenance is assigned when the immutable evidence upload is first registered.
    with transaction.atomic():
        result, created = upload_private_file(quote.deal, actor, EVIDENCE_FOLDER, uploaded, request_id,
                                              subfolder_id=evidence_folder(actor, quote.deal,
                                                                           section.get('evidence_role', section_key), name))
        row = OpportunityWorkspaceUpload.objects.get(pk=result['id'][len('radai-'):])
        if created:
            OpportunityWorkspaceUpload.objects.filter(pk=row.pk).update(source_path=source_path)
        elif row.source_path != source_path:
            raise ValidationError({'evidence': 'The upload already exists with different provenance.'})
    return list_evidence(actor, quote_id, section_key), created


def remove_evidence(actor, quote_id, section_key, file_id):
    from .private_attachments import delete_private_file
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id, write=True)
    _evidence_section(quote, section_key)
    upload = _uploads(quote.deal, section_key).filter(pk=str(file_id).removeprefix('radai-')).first()
    if upload is None:
        raise ValidationError({'file': 'This evidence file is not enclosed in the section.'})
    delete_private_file(quote.deal, actor, upload.folder_key, file_id)
    return list_evidence(actor, quote_id, section_key)


def include_evidence(actor, quote_id, section_key, request_id):
    """Prepare a section's evidence for the next build ("Add evidence to the PDF").

    Evidence still in the Internal folder (uploaded before the Sales Proposal Engineering
    structure) is moved to the section's topic folder of 2. Technical Proposal, and the document
    analysis is refreshed so the evidence joins the tender document selection; the selection
    picks it up automatically once the analysis is complete.
    """
    import uuid

    from django.core.files.uploadedfile import SimpleUploadedFile

    from .models import OpportunityWorkspaceUpload
    from .opportunity_analysis import request_analysis
    from .private_attachments import _identity, _read, delete_private_file, upload_private_file
    from .proposal_workspace_service import _quote

    if not isinstance(request_id, uuid.UUID):
        raise ValidationError({'request_id': 'Provide a request_id (UUID).'})
    quote = _quote(actor, quote_id, write=True)
    section, _ = _evidence_section(quote, section_key)
    deal = quote.deal
    moved = 0
    legacy = list(_uploads(deal, section_key).filter(folder_key=LEGACY_EVIDENCE_FOLDER))
    if legacy:
        for upload in legacy:
            folder = evidence_folder(actor, deal, section.get('evidence_role', section_key), upload.name)
            with _read(upload, _identity(upload)) as source:
                data = source.read()
            with transaction.atomic():
                result, _ = upload_private_file(deal, actor, EVIDENCE_FOLDER, SimpleUploadedFile(upload.name, data),
                                                uuid.uuid5(request_id, str(upload.pk)), subfolder_id=folder)
                OpportunityWorkspaceUpload.objects.filter(pk=result['id'][len('radai-'):]).update(
                    source_path=upload.source_path)
                delete_private_file(deal, actor, LEGACY_EVIDENCE_FOLDER, f'radai-{upload.pk}')
            moved += 1
    analysis = request_analysis(deal, actor)
    return {'moved': moved, 'files': list_evidence(actor, quote_id, section_key)['files'],
            'analysis': {'status': analysis.get('status'), 'stale': analysis.get('stale')}}


def evidence_folder(actor, deal, section_key, name=''):
    """The subfolder id of the evidence's topic folder in 2. Technical Proposal (created when missing):
    an org chart goes to Project Organization Chart, other files to their section's folder."""
    import re

    from proposal_engine.config import load_config

    from .private_attachments import create_private_subfolder
    from .proposal_folder_copy import _subfolder_id, ensure_bid_structure

    layout = load_config(None)['thomas_layout']
    topic = next((route['folder'] for route in layout.get('evidence_routes') or [] if re.search(route['match'], name)),
                 None) or (layout.get('evidence_folders') or {}).get(section_key) or layout.get('evidence_default')         or 'Appendices'
    ensure_bid_structure(actor, deal)
    return _subfolder_id(actor, deal, EVIDENCE_FOLDER, (layout['folder'], topic), create_private_subfolder)


def folder_evidence(deal, section_key, *, use_managed=False):
    """Company documents a reviewer uploaded straight into the section's topic folders of
    2. Technical Proposal (e.g. the project organization chart), never files RADAI placed there."""
    from proposal_engine.config import load_config

    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload
    from .proposal_folder_copy import placed_by_radai
    from .proposal_folder_update import PDF_MARK
    from .proposal_supporting_documents import supporting_projection

    layout = load_config(None)['thomas_layout']
    folders = (layout.get('evidence_sources') or {}).get(section_key) or []
    if not folders:
        return []
    uploads = current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', folder_key=EVIDENCE_FOLDER, status='ready',
        subfolder__name__in=folders, subfolder__parent__name=layout['folder'],
        subfolder__parent__parent__isnull=True,
    )).select_related('document__root_upload', 'subfolder__parent', 'actor').order_by('created_at', 'pk')
    return [upload for upload in uploads
            if upload.name.lower().endswith(EVIDENCE_TYPES) and not placed_by_radai(upload)
            and _uses_folder_evidence(supporting_projection(upload), use_managed)
            and not str(upload.source_path or '').startswith((EVIDENCE_PREFIX, PDF_MARK))]


def _uses_folder_evidence(projection, use_managed):
    support = projection.get('proposal_support')
    return not support or (not use_managed and not support['default'] and support['included'])


OFFICE_EXTENSIONS = {'.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.rtf', '.odt', '.odp', '.ods'}


def _base_name(name):
    """'FEED Experience List .pptx' -> 'feed experience list' (case and spacing ignored)."""
    return ' '.join(Path(str(name or '')).stem.split()).casefold()


# A PDF saved under the Office file's Windows short (8.3) name: 'ORGCHA~1.DOC.pdf' for
# 'Org. Chart Q-000001.docx'. Prefix: the name's first characters, spaces and dots removed.
SHORT_NAME_PDF = re.compile(r'^(?P<prefix>[A-Z0-9_\-$!#%&@^`{}\']{1,6})~\d{1,6}\.(?P<ext>[A-Z]{3})\.pdf$', re.I)
_SHORT_NAME_DROPPED = re.compile(r'[\s.]')


def _short_name_key(name):
    """('ORGCHARTQ-000001', 'DOC') for 'Org. Chart Q-000001.docx': the parts an 8.3 name keeps."""
    path = Path(str(name or ''))
    return _SHORT_NAME_DROPPED.sub('', path.stem).upper(), path.suffix[1:4].upper()


def without_office_duplicates(uploads):
    """(printed, skipped): an Office file is skipped only when the same section also holds its PDF:
    a PDF with the same base file name ('Experience.pptx' + 'Experience.pdf'), or one saved under
    the Office file's Windows short name ('ORGCHA~1.DOC.pdf'), when exactly one Office file in
    the section fits that short name. Every other file is kept."""
    uploads = list(uploads)
    office = [upload for upload in uploads if Path(upload.name).suffix.lower() in OFFICE_EXTENSIONS]
    pdfs = [upload for upload in uploads if Path(upload.name).suffix.lower() == '.pdf']
    pdf_names = {_base_name(upload.name) for upload in pdfs}
    duplicates = {id(upload) for upload in office if _base_name(upload.name) in pdf_names}
    for pdf in pdfs:
        match = SHORT_NAME_PDF.match(Path(pdf.name).name)
        if not match:
            continue
        prefix, extension = match.group('prefix').upper(), match.group('ext').upper()
        fits = [upload for upload in office
                if _short_name_key(upload.name)[1] == extension and _short_name_key(upload.name)[0].startswith(prefix)]
        if len(fits) == 1:   # ambiguous short names leave every file in place
            duplicates.add(id(fits[0]))
    printed = [upload for upload in uploads if id(upload) not in duplicates]
    skipped = [upload for upload in uploads if id(upload) in duplicates]
    return printed, skipped


def evidence_uploads(deal, cfg, skipped=None, issues=None, *, tailored_state=None):
    """Current evidence documents per section, for a build: uploaded in the section, then those
    uploaded straight into its topic folders. An Office file whose PDF version is also there is
    left out (the PDF is printed); pass `skipped` (a dict) to receive those per section, and
    `issues` (a list) to receive Company Evidence Library findings (DEC-TP-003)."""
    use_managed = bool(cfg.get('rft_driven'))

    @lru_cache(maxsize=None)
    def current(key):
        return list(_uploads(deal, key).select_related('actor', 'subfolder')) + folder_evidence(
            deal, key, use_managed=use_managed)

    from .proposal_supporting_documents import selected_supporting_documents

    managed, governed_hashes = selected_supporting_documents(
        deal, cfg, issues, tailored_state=tailored_state) if use_managed else ({}, set())
    sections = [item for item in cfg['sections'] if accepts_evidence(item) or item['key'] in managed]
    roles = {item.get('evidence_role', item['key']) for item in sections}
    result = {}
    archive_parents = {parent for section in sections for doc in current(section['key'])
                       if (status := archived_evidence(doc)) for parent in status['source_hashes']}
    for section in sections:
        key = section['key']
        role = section.get('evidence_role', key)
        uploads = current(key) if key == role else list(_uploads(deal, key))
        if role == 'resources' and 'personnel' in roles:
            uploads = [row for row in uploads if not _personnel_document(row.name)
                       and not re.match(r'^(?:toc|table of contents)\b|^toc_', row.name, re.I)]
        if role == 'personnel':
            uploads += [row for row in current('resources') if _personnel_document(row.name)]
        if role == 'execution':
            for fallback in ('experience', 'subcontractors'):
                if fallback not in roles:
                    uploads += current(fallback)
        # Submission-order tenders: the outline has no library roles, so a governed company
        # document is enclosed only where a reviewer explicitly put it (e.g. an HSE folder).
        explicit = f'{EVIDENCE_PREFIX}{key}/' if cfg.get('submission_form') and tailored_state is None else None
        uploads = [row for row in uploads
                   if (row.sha256 not in governed_hashes
                       or (explicit and str(row.source_path or '').startswith(explicit)))
                   and (row.sha256 not in archive_parents or archived_evidence(row))]
        unique = list({row.sha256: row for row in [*uploads, *managed.get(key, [])]}.values())
        printed, duplicates = without_office_duplicates(unique)
        result[key] = printed
        if duplicates and skipped is not None:
            skipped[key] = duplicates
    # A submission the tender asks for twice (rft_structure: `shared_from`) is uploaded once, at the
    # item that owns it, and printed in full in both places.
    for section in cfg['sections']:
        if section.get('shared_from') and section['key'] in result:
            owned = [row for owner in section['shared_from'] for row in result.get(owner, [])]
            result[section['key']] = list({row.sha256: row for row in [*result[section['key']], *owned]}.values())
    return result


def _personnel_document(name):
    return bool(re.search(r'\b(?:cvs?|curriculum vitae|key personnel|resumes?)\b', name, re.I))


def pinned_evidence(deal, sections):
    """Resolve precisely the attachment revisions already enclosed in this version. A company
    template enclosed by the build (no upload; see proposal_company_templates) is added when rendering."""
    from .models import OpportunityWorkspaceUpload

    uploaded = lambda section: [item for item in section.get('attachments', []) if item['id'].startswith('radai-')]  # noqa: E731
    keys = {item['id'].removeprefix('radai-') for section in sections for item in uploaded(section)}
    found = {str(upload.pk): upload for upload in OpportunityWorkspaceUpload.objects.filter(
        pk__in=keys, workspace__opportunity=deal, provider='radai', status='ready',
        folder_key__in=(EVIDENCE_FOLDER, LEGACY_EVIDENCE_FOLDER))}
    if found.keys() != keys:
        raise ValidationError({'evidence': 'An enclosed document is unavailable. Generate a new proposal revision.'})
    from .proposal_supporting_documents import supporting_projection

    for section in sections:
        for item in uploaded(section):
            if not item.get('library'):
                continue
            upload = found[item['id'].removeprefix('radai-')]
            support = supporting_projection(upload).get('proposal_support') or {}
            if not support.get('included') or upload.sha256 != item.get('sha256'):
                raise ValidationError({'evidence': 'Company evidence changed or was excluded. Regenerate the proposal.'})
    return {section['key']: [found[item['id'].removeprefix('radai-')] for item in uploaded(section)]
            for section in sections}


def materialize(uploads, directory):
    """Write evidence documents to local files for rendering; returns their paths in order."""
    from .private_attachments import _identity, _read

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, upload in enumerate(uploads, 1):
        target = directory / f'{index:02d}-{Path(upload.name).name}'
        with _read(upload, _identity(upload)) as source, open(target, 'wb') as output:
            shutil.copyfileobj(source, output)
        paths.append(target)
    return paths
