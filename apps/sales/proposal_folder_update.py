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

import hashlib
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
    from proposal_engine.inputs import refuse

    refuse("The Technical Proposal folder's documents (copied from a past bid)")
    from .document_versions import current_uploads
    from .models import OpportunityWorkspaceUpload
    from .proposal_evidence import EVIDENCE_PREFIX
    from .proposal_supporting_documents import is_shared_default

    uploads = current_uploads(OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', folder_key=PROPOSAL_FOLDER, status='ready',
    )).select_related('subfolder__parent__parent__parent__parent', 'document')
    from .proposal_engine_service import config

    # The build's own outputs are filed in the folder too (proposal PDF; for submission-order
    # tenders also the Word file, section zip, missing-items list and internal review copy), under
    # the opportunity code or the printed bid number: outputs, not templates.
    deliverable = config()['deliverable']['name'].format(quote_ref=deal.deal_code)
    outputs = build_output_names(deal)
    rows = []
    for upload in uploads.order_by('pk')[:MAX_FILES + 1]:
        path = _path(upload)
        if (is_shared_default(upload) or path.startswith(EVIDENCE_PREFIX)
                or (upload.source_path or '').startswith((EVIDENCE_PREFIX, PDF_MARK))):
            continue
        parts = PurePosixPath(path).parts
        index = next((i for i, part in enumerate(parts[:-1]) if ROOT_SEGMENT.search(part)), None)
        if index is None or parts[index + 1:] == (deliverable,) or (len(parts) == index + 2 and parts[-1] in outputs):
            continue
        rows.append((upload, '/'.join(parts[index + 1:]), parts[index]))
    if len(rows) > MAX_FILES:
        raise ValidationError({'folder': f'The Technical Proposal folder has more than {MAX_FILES} files.'})
    roots = {root for _, _, root in rows}
    if len(roots) > 1:
        raise ValidationError({'folder': 'The Proposal folder holds more than one Technical Proposal folder '
                                         f"({', '.join(sorted(roots))}); keep one."})
    return rows


# Source path of the PDF copy stored next to each generated Word document; it is an output, not a
# template the folder update edits.
PDF_MARK = 'RADAI PDF/'


def printed_references(deal):
    """This bid's own numbers: the opportunity code and, when the latest proposal version records
    one, the bid number printed on it (a reviewed RFT correction)."""
    from .models import QuoteTechnicalProposalVersion

    refs = {deal.deal_code}
    latest = (QuoteTechnicalProposalVersion.objects.filter(quote__deal=deal).order_by('-version')
              .values_list('content__build_meta__facts__quote_ref__value', flat=True).first())
    if isinstance(latest, str) and latest.strip():
        refs.add(latest.strip())
    return refs


def build_output_names(deal):
    from .proposal_engine_service import config, output_names

    names = set()
    for ref in printed_references(deal):
        names.add(config()['deliverable']['name'].format(quote_ref=ref))
        names.update(output_names(ref).values())
    return names


def _store_pdf_copies(quote, actor, documents, request_id):
    """A PDF copy of each Word document the update wrote, in the same folder (new version each time)."""
    from django.conf import settings
    from proposal_engine.convert import Converter

    from .models import OpportunityWorkspaceUpload
    from .private_attachments import upload_private_file

    stored = []
    if not documents:
        return stored
    with tempfile.TemporaryDirectory(prefix='proposal_pdf_') as work:
        converter = Converter(Path(work) / 'cache', getattr(settings, 'SALES_PROPOSAL_CONVERTER', 'auto'))
        try:
            for upload, rel, path in documents:
                if not upload.subfolder_id:   # an archive-path file: no folder to put the copy in
                    continue
                try:
                    pdf = converter.to_pdf(path, update_fields=True)
                except Exception:   # the Word document stands; the PDF follows with the next update
                    continue
                name = PurePosixPath(rel).with_suffix('.pdf').name
                data = Path(pdf).read_bytes()
                result, _ = upload_private_file(
                    quote.deal, actor, PROPOSAL_FOLDER, ContentFile(data, name=name),
                    uuid.uuid5(request_id, f'pdf:{upload.pk}:{hashlib.sha256(data).hexdigest()}'),
                    subfolder_id=_subfolder_ref(upload))
                OpportunityWorkspaceUpload.objects.filter(pk=result['id'][len('radai-'):]).update(
                    source_path=PDF_MARK + str(PurePosixPath(rel).with_suffix('.pdf')))
                stored.append({'path': str(PurePosixPath(rel).with_suffix('.pdf')), 'file_id': result['id'],
                               'version': result.get('version'), 'name': name})
        finally:
            converter.close()
    return stored


def _has_pdf_copy(upload):
    from .models import OpportunityWorkspaceUpload
    return OpportunityWorkspaceUpload.objects.filter(
        workspace_id=upload.workspace_id, folder_key=PROPOSAL_FOLDER, subfolder_id=upload.subfolder_id, status='ready',
        name__iexact=PurePosixPath(upload.name).with_suffix('.pdf').name).exists()


def _subfolder_ref(upload):
    from .private_attachments import SUBFOLDER_PREFIX
    return SUBFOLDER_PREFIX + str(upload.subfolder_id) if upload.subfolder_id else None


def new_identification(quote, actor):
    """This bid's identification: the facts the latest proposal version was drafted with.

    The version records each fact with its tender source, so the folder says exactly what the
    proposal says, independent of later changes to the document selection. Without a version
    the tender is read live. The client is replaced only by the name the tender uses for it
    (never by the CRM client record, which may be an internal code); a value that is not known
    from the tender is not replaced.
    """
    from .proposal_engine_service import _selection, _tender, config
    from .technical_proposal_authoring import proposal_facts

    latest = quote.technical_proposal_versions.order_by('-version').first()
    provenance = ((latest.content.get('build_meta') or {}).get('facts') or {}) if latest else {}
    values = {name: entry.get('value') for name, entry in provenance.items() if isinstance(entry, dict)}
    if not provenance:
        try:
            selection, _, _ = _selection(quote, actor)
            _, _, pool, _, _ = _tender(quote, actor, selection)
        except ValidationError:
            pool = []   # no tender selection (e.g. the approver): only the quote reference is known
        values, provenance = proposal_facts(quote, pool, config(), quote.technical_proposal_versions.count() + 1)
    new = {'quote_ref': quote.deal.deal_code, 'rft_title': values.get('tender_title') or quote.deal.deal_name,
           'client': values.get('company_name'), 'rft_number': values.get('rft_number'),
           'validity_days': values.get('validity_days')}
    if values.get('quote_ref') and values['quote_ref'] != quote.deal.deal_code:
        new['display_reference'] = values['quote_ref']   # the reviewed printed bid number is this bid's too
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


def drafted_sections(quote, work):
    """Sections of the latest proposal version, figure blocks carrying their local image, or None."""
    from .models import QuoteTechnicalProposalVersion
    from .proposal_figures import figure_images

    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    if latest is None:
        return None
    sections = latest.content.get('sections') or []
    images = figure_images(quote.deal, [section.get('blocks') for section in sections], work)
    return [dict(section, blocks=[dict(block, image_path=str(images[block['figure_id']]))
                                  if block.get('type') == 'figure' and block.get('figure_id') in images else block
                                  for block in section.get('blocks') or []]) for section in sections]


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
    from .proposal_folder_copy import placed_by_radai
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
        sections = drafted_sections(quote, Path(work))
        report = update_proposal_folder(source, Path(work) / 'out', new, deliverables=deliverables,
                                        sections=sections)
        if sections is None:
            report['findings'].append({'severity': 'WARN', 'code': 'SECTIONS_NOT_DRAFTED',
                                       'message': 'Generate the technical proposal first: its drafted sections are '
                                                  'written into the Technical Proposal folder documents.'})
        if deliverables is None:
            report['findings'].append({'severity': 'WARN', 'code': 'REGISTER_NOT_DRAFTED',
                                       'message': 'Generate the technical proposal first: the Deliverables Register '
                                                  'and the Schedule of Fees are filled from its drafted '
                                                  'Appendix II deliverables.'})
        out_root = Path(work) / 'out' / root_name
        stored, written = [], []
        for item in report['files']:
            upload = by_path.get(item['path'])
            item['file_id'] = f'radai-{upload.pk}' if upload else None
            if upload and (upload.revision_note or '').startswith('Updated for '):
                item['stored_version'] = upload.version_number   # updated by an earlier apply
            if apply and upload and item['status'] == 'retained' and item['path'].casefold().endswith('.docx')                     and placed_by_radai(upload) and not _has_pdf_copy(upload):
                written.append((upload, item['path'], source / item['path']))   # unchanged, but no PDF yet
            if not (apply and upload and item['status'] == 'updated'):
                continue
            data = (out_root / item['output']).read_bytes()
            content = ContentFile(data, name=PurePosixPath(item['output']).name)
            result, _ = upload_private_version(
                quote.deal, actor, PROPOSAL_FOLDER, f'radai-{upload.pk}', content,
                uuid.uuid5(request_id, str(upload.pk)), head_token(upload), _note(quote))
            stored.append({'path': item['path'], 'file_id': item['file_id'], 'version_file_id': result.get('id'),
                           'version': result.get('version'), 'name': result.get('name')})
            if item['output'].casefold().endswith('.docx') and placed_by_radai(upload):
                written.append((upload, item['path'], out_root / item['output']))
        pdfs = _store_pdf_copies(quote, actor, written, request_id) if apply else []
    skipped = [rel for upload, rel, _ in rows if upload.size > MAX_FILE_BYTES]
    report['findings'] += [{'severity': 'WARN', 'code': 'TEMPLATE_FILE_TOO_LARGE',
                            'message': f'{rel}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB; update it by hand.'}
                           for rel in skipped]
    report.update(applied=bool(apply), stored=stored, pdfs=pdfs, folder=root_name, facts=provenance)
    return report


BLOCKING_FOLDER_CODES = {'SOF_CONTAINS_PRICING', 'LEGACY_REFERENCE_REMAINS', 'IDENTIFICATION_INCONSISTENT',
                         'TEMPLATE_UPDATE_FAILED', 'VALIDITY_MISMATCH', 'TEMPLATE_ANCHOR_MISSING',
                         'QUALIFICATION_BLANK_ROW'}   # DEC-TP-002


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
