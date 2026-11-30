"""Update the opportunity's Technical Proposal folder in place (DEC-TP-001, Thomas gap 2).

The Technical Proposal folder in the opportunity's Proposal folder is the master template.
Its Office files are updated with this bid's identification by `proposal_engine.inplace`
(text only; formatting, layout and every non-text part are kept) and each changed file is
stored as the next version of the same document, so the previous version stays available
for rollback. A preview (no writes) lists what would change and what must be done by hand.

The folder is located by path: the 0043 subfolder chain of each file, or, for files
imported from a ZIP, their archive path. The first path segment that names the Technical
Proposal ("2. Technical Proposal") is the folder root.
"""
from __future__ import annotations

import re
import tempfile
import uuid
from pathlib import Path, PurePosixPath

from django.core.files.base import ContentFile
from rest_framework.exceptions import ValidationError

PROPOSAL_FOLDER = 'proposal'
ROOT_SEGMENT = re.compile(r'technical\s*proposal', re.I)
MAX_FILES = 400
MAX_FILE_BYTES = 60 * 1024 * 1024


def _subfolder_names(folder):
    names = []
    while folder is not None and len(names) < 32:
        names.append(folder.name)
        folder = folder.parent
    return list(reversed(names))


def _path(upload):
    """Folder-relative path of a current upload: subfolder chain, else archive path, else name."""
    if upload.subfolder_id:
        return '/'.join(_subfolder_names(upload.subfolder) + [upload.name])
    return (upload.source_path or upload.name).replace('\\', '/').strip('/')


def technical_proposal_files(deal):
    """[(upload, path relative to the Technical Proposal folder, root name)] of current files."""
    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload
    from .proposal_evidence import EVIDENCE_PREFIX

    uploads = current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', folder_key=PROPOSAL_FOLDER, status='ready',
    )).select_related('subfolder__parent__parent__parent__parent', 'document')
    rows = []
    for upload in uploads.order_by('pk')[:MAX_FILES + 1]:
        path = _path(upload)
        if path.startswith(EVIDENCE_PREFIX):
            continue
        parts = PurePosixPath(path).parts
        index = next((i for i, part in enumerate(parts[:-1]) if ROOT_SEGMENT.search(part)), None)
        if index is None:
            continue
        rows.append((upload, '/'.join(parts[index + 1:]), parts[index]))
    if len(rows) > MAX_FILES:
        raise ValidationError({'folder': f'The Technical Proposal folder has more than {MAX_FILES} files.'})
    roots = {root for _, _, root in rows}
    if len(roots) > 1:
        raise ValidationError({'folder': 'The Proposal folder holds more than one Technical Proposal folder '
                                         f"({', '.join(sorted(roots))}); keep one."})
    return rows


def new_identification(quote, actor):
    """This bid's identification, from the opportunity and the tender (latest bulletin first)."""
    from .proposal_engine_service import _selection, _tender, config
    from .technical_proposal_authoring import proposal_facts

    try:
        selection, _, _ = _selection(quote, actor)
        _, _, pool, _, _ = _tender(quote, actor, selection)
    except ValidationError:
        pool = []   # no tender selection (e.g. the approver): the opportunity record only
    facts, provenance = proposal_facts(quote, pool, config(), quote.technical_proposal_versions.count() + 1)
    new = {'quote_ref': quote.deal.deal_code, 'rft_title': facts.get('tender_title') or quote.deal.deal_name,
           'client': facts.get('client'), 'rft_number': facts.get('rft_number'),
           'validity_days': facts.get('validity_days')}
    return {key: str(value) for key, value in new.items() if value}, provenance


def drafted_deliverables(quote):
    """Deliverable packages of the latest technical proposal version (Appendix II), or None."""
    from proposal_engine.registers import deliverable_packages

    from .models import QuoteTechnicalProposalVersion

    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    if latest is None:
        return None
    blocks = [block for section in latest.content.get('sections') or [] for block in section.get('blocks') or []]
    return deliverable_packages(blocks) or None


def _note(quote):
    return f'Updated for {quote.deal.deal_code} from the Technical Proposal template (DEC-TP-001).'


def update_technical_proposal_folder(actor, quote_id, *, apply=False, request_id=None):
    """Preview (apply=False) or store (apply=True) the in-place update of the folder.

    Applying requires proposal update access and opportunity update access; each changed file
    becomes a new version of its document. `request_id` makes a retried apply idempotent.
    """
    from proposal_engine.pipeline import update_proposal_folder

    from .document_versions import head_token
    from .private_attachments import download_private_file, upload_private_version
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id, write=apply)
    if apply and not isinstance(request_id, uuid.UUID):
        raise ValidationError({'request_id': 'Provide a request_id (UUID) for the update.'})
    rows = technical_proposal_files(quote.deal)
    if not rows:
        raise ValidationError({'folder': 'Upload the Technical Proposal folder (for example "2. Technical Proposal") '
                                         'to the Proposal folder first.'})
    new, provenance = new_identification(quote, actor)
    root_name = rows[0][2]
    with tempfile.TemporaryDirectory(prefix='proposal_folder_') as work:
        source = Path(work) / 'source' / root_name
        by_path = {}
        for upload, rel, _ in rows:
            if upload.size > MAX_FILE_BYTES:
                continue   # reported as not read below
            handle, _ = download_private_file(quote.deal, actor, PROPOSAL_FOLDER, f'radai-{upload.pk}')
            with handle:
                target = source / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(handle.read())
            by_path[rel] = upload
        deliverables = drafted_deliverables(quote)
        report = update_proposal_folder(source, Path(work) / 'out', new, deliverables=deliverables)
        if deliverables is None:
            report['findings'].append({'severity': 'WARN', 'code': 'REGISTER_NOT_DRAFTED',
                                       'message': 'Generate the technical proposal first: the Deliverables Register '
                                                  'and the Schedule of Fees are filled from its drafted '
                                                  'Appendix II deliverables.'})
        out_root = Path(work) / 'out' / root_name
        stored = []
        for item in report['files']:
            upload = by_path.get(item['path'])
            item['file_id'] = f'radai-{upload.pk}' if upload else None
            if upload and (upload.revision_note or '').startswith('Updated for '):
                item['stored_version'] = upload.version_number   # updated by an earlier apply
            if not (apply and upload and item['status'] == 'updated'):
                continue
            data = (out_root / item['output']).read_bytes()
            content = ContentFile(data, name=PurePosixPath(item['output']).name)
            result, _ = upload_private_version(
                quote.deal, actor, PROPOSAL_FOLDER, f'radai-{upload.pk}', content,
                uuid.uuid5(request_id, str(upload.pk)), head_token(upload), _note(quote))
            stored.append({'path': item['path'], 'file_id': item['file_id'], 'version_file_id': result.get('id'),
                           'version': result.get('version'), 'name': result.get('name')})
    skipped = [rel for upload, rel, _ in rows if upload.size > MAX_FILE_BYTES]
    report['findings'] += [{'severity': 'WARN', 'code': 'TEMPLATE_FILE_TOO_LARGE',
                            'message': f'{rel}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB; update it by hand.'}
                           for rel in skipped]
    report.update(applied=bool(apply), stored=stored, folder=root_name, facts=provenance)
    return report


BLOCKING_FOLDER_CODES = {'SOF_CONTAINS_PRICING', 'LEGACY_REFERENCE_REMAINS', 'IDENTIFICATION_INCONSISTENT',
                         'TEMPLATE_UPDATE_FAILED', 'VALIDITY_MISMATCH'}


def folder_blockers(actor, quote):
    """Live publication blockers from the Technical Proposal folder (checked at send time).

    The unpriced Schedule of Fees must contain no price, and no document may still name another
    bid. Returns blocker codes (`sof_contains_pricing:<file>` …); none when there is no folder.
    """
    from rest_framework.exceptions import PermissionDenied

    from .opportunity_workspace import WorkspaceAPIError

    rows = technical_proposal_files(quote.deal)
    if not rows:
        return []
    try:
        report = update_technical_proposal_folder(actor, quote.pk)
    except (PermissionDenied, WorkspaceAPIError, ValidationError):
        # The folder could not be read with this user's access: it cannot be shown to be clean.
        return ['technical_proposal_folder_not_verified']
    blockers = []
    for item in report['findings']:
        if item['severity'] == 'ERROR' and item['code'] in BLOCKING_FOLDER_CODES:
            subject = item['message'].split(':', 1)[0][:120]
            blockers.append(f"{item['code'].lower()}:{subject}")
    return sorted(set(blockers))
