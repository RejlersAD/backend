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
from pathlib import Path

from django.db import transaction
from rest_framework.exceptions import ValidationError

EVIDENCE_FOLDER = 'proposal'
LEGACY_EVIDENCE_FOLDER = 'internal'
EVIDENCE_PREFIX = 'Proposal evidence/'
EVIDENCE_TYPES = ('.pdf', '.docx', '.doc', '.pptx', '.ppt', '.xlsx', '.xls')
MAX_EVIDENCE_FILES = 20


def is_company_evidence(folder_key, source_path):
    """Company evidence enclosed in a proposal section (analysed and selectable like the tender
    documents, although it sits in the Technical Proposal folder)."""
    return folder_key in (EVIDENCE_FOLDER, LEGACY_EVIDENCE_FOLDER) and str(source_path or '').startswith(EVIDENCE_PREFIX)


def accepts_evidence(section):
    """Evidence sections, and authored sections that list documents a reviewer may enclose."""
    return section['kind'] == 'evidence' or (section['kind'] == 'authored' and bool(section.get('evidence')))


def evidence_section_keys(cfg):
    return [section['key'] for section in cfg['sections'] if accepts_evidence(section)]


def replacing_section_keys(cfg):
    """Authored sections whose uploaded document replaces the drafted text (signed statements)."""
    return [section['key'] for section in cfg['sections']
            if accepts_evidence(section) and section.get('evidence_mode') == 'replace']


def _evidence_section(section_key):
    from .proposal_engine_service import config

    section = next((item for item in config()['sections'] if item['key'] == section_key), None)
    if section is None or not accepts_evidence(section):
        raise ValidationError({'section_key': 'Choose a proposal section that takes company evidence.'})
    return section


def _uploads(deal, section_key):
    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload

    return current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', folder_key__in=(EVIDENCE_FOLDER, LEGACY_EVIDENCE_FOLDER),
        status='ready', source_path__startswith=f'{EVIDENCE_PREFIX}{section_key}/',
    )).order_by('created_at', 'pk')


def _item(upload):
    return {'id': f'radai-{upload.pk}', 'name': upload.name, 'size': upload.size,
            'uploaded_at': upload.created_at.isoformat(),
            'uploaded_by': (upload.actor.get_full_name() or upload.actor.username) if upload.actor else None}


def list_evidence(actor, quote_id, section_key):
    from .proposal_workspace_service import _quote

    section = _evidence_section(section_key)
    quote = _quote(actor, quote_id)
    return {'section_key': section_key, 'required': list(section.get('evidence') or []),
            'accepted_types': list(EVIDENCE_TYPES),
            'files': [_item(upload) for upload in _uploads(quote.deal, section_key).select_related('actor')]
            + [dict(_item(upload), folder=upload.subfolder.name)
               for upload in folder_evidence(quote.deal, section_key)]}


def add_evidence(actor, quote_id, section_key, uploaded, request_id):
    from .models import OpportunityWorkspaceUpload
    from .private_attachments import upload_private_file
    from .proposal_workspace_service import _quote

    _evidence_section(section_key)
    quote = _quote(actor, quote_id, write=True)
    name = str(getattr(uploaded, 'name', '') or '')
    if not name.lower().endswith(EVIDENCE_TYPES):
        raise ValidationError({'file': 'Upload a PDF, Word, PowerPoint or Excel file.'})
    if _uploads(quote.deal, section_key).count() >= MAX_EVIDENCE_FILES:
        raise ValidationError({'file': f'A section can enclose at most {MAX_EVIDENCE_FILES} evidence files.'})
    # One transaction: the analysis refresh (run on commit) sees the evidence path and skips it.
    with transaction.atomic():
        result, created = upload_private_file(quote.deal, actor, EVIDENCE_FOLDER, uploaded, request_id,
                                              subfolder_id=evidence_folder(actor, quote.deal, section_key, name))
        OpportunityWorkspaceUpload.objects.filter(pk=result['id'][len('radai-'):]).update(
            source_path=f'{EVIDENCE_PREFIX}{section_key}/{name}')
    return list_evidence(actor, quote_id, section_key), created


def remove_evidence(actor, quote_id, section_key, file_id):
    from .private_attachments import delete_private_file
    from .proposal_workspace_service import _quote

    _evidence_section(section_key)
    quote = _quote(actor, quote_id, write=True)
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

    _evidence_section(section_key)
    if not isinstance(request_id, uuid.UUID):
        raise ValidationError({'request_id': 'Provide a request_id (UUID).'})
    quote = _quote(actor, quote_id, write=True)
    deal = quote.deal
    moved = 0
    legacy = list(_uploads(deal, section_key).filter(folder_key=LEGACY_EVIDENCE_FOLDER))
    if legacy:
        for upload in legacy:
            folder = evidence_folder(actor, deal, section_key, upload.name)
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


def folder_evidence(deal, section_key):
    """Company documents a reviewer uploaded straight into the section's topic folders of
    2. Technical Proposal (e.g. the project organization chart), never files RADAI placed there."""
    from proposal_engine.config import load_config

    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload
    from .proposal_folder_copy import placed_by_radai
    from .proposal_folder_update import PDF_MARK

    layout = load_config(None)['thomas_layout']
    folders = (layout.get('evidence_sources') or {}).get(section_key) or []
    if not folders:
        return []
    uploads = current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', folder_key=EVIDENCE_FOLDER, status='ready',
        subfolder__name__in=folders, subfolder__parent__name=layout['folder'],
        subfolder__parent__parent__isnull=True,
    )).select_related('document__root_upload', 'subfolder', 'actor').order_by('created_at', 'pk')
    return [upload for upload in uploads
            if upload.name.lower().endswith(EVIDENCE_TYPES) and not placed_by_radai(upload)
            and not str(upload.source_path or '').startswith((EVIDENCE_PREFIX, PDF_MARK))]


OFFICE_EXTENSIONS = {'.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.rtf', '.odt', '.odp', '.ods'}


def _base_name(name):
    """'FEED Experience List .pptx' -> 'feed experience list' (case and spacing ignored)."""
    return ' '.join(Path(str(name or '')).stem.split()).casefold()


# A PDF saved under the Office file's Windows short (8.3) name: 'ORGCHA~1.DOC.pdf' for
# 'Org. Chart Q-101505.docx'. Prefix: the name's first characters, spaces and dots removed.
SHORT_NAME_PDF = re.compile(r'^(?P<prefix>[A-Z0-9_\-$!#%&@^`{}\']{1,6})~\d{1,6}\.(?P<ext>[A-Z]{3})\.pdf$', re.I)
_SHORT_NAME_DROPPED = re.compile(r'[\s.]')


def _short_name_key(name):
    """('ORGCHARTQ-101505', 'DOC') for 'Org. Chart Q-101505.docx': the parts an 8.3 name keeps."""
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


def evidence_uploads(deal, section_keys, skipped=None):
    """Current evidence documents per section, for a build: uploaded in the section, then those
    uploaded straight into its topic folders. An Office file whose PDF version is also there is
    left out (the PDF is printed); pass `skipped` (a dict) to receive those per section."""
    result = {}
    for key in section_keys:
        printed, duplicates = without_office_duplicates(list(_uploads(deal, key)) + folder_evidence(deal, key))
        result[key] = printed
        if duplicates and skipped is not None:
            skipped[key] = duplicates
    return result


def covering_letter(deal):
    """The latest EOI letter in the opportunity's Correspondence folder ({'pdf', 'docx'} uploads).

    EOI letters are filed there as `<deal code>-eoi.pdf/.docx` (see `letter_attachments`); each
    regeneration adds a version, and the current version is the proposal's covering letter.
    """
    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload

    found = {}
    for kind in ('pdf', 'docx'):
        upload = current_uploads(OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=deal, provider='radai', folder_key='correspondence', status='ready',
            name__iexact=f'{deal.deal_code}-eoi.{kind}',
        )).order_by('-created_at', '-pk').first()
        if upload:
            found[kind] = upload
    return found


def materialize_letter(letter, directory):
    """Write the covering letter files locally for rendering; {'pdf', 'docx'} paths."""
    return {kind: materialize([upload], Path(directory) / kind)[0] for kind, upload in letter.items()}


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
