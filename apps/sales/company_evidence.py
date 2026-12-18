"""Company Evidence Library (DEC-TP-003).

Company-level documents (profile, certificates, HSE policy, quality procedures, capability
statements) are uploaded and approved once. Every approved version is provisioned into each
opportunity's Technical Proposal folder by `proposal_supporting_documents.ensure_defaults` and
enclosed without a per-bid approval; the build flags expired and retired documents. Project-specific
evidence (project HSE plan, project organization chart, nominated CVs, schedule, declarations)
stays with the bid team.
"""
from datetime import date, timedelta
import re
import uuid

import pymupdf
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .company_evidence_models import CompanyEvidenceDocument
from .proposal_supporting_documents import blob_name

EXPIRY_WARNING_DAYS = 30
MAX_TITLE = 200
MAX_NOTES = 1000
MAX_REASON = 500
RESOURCE = 'CompanyEvidenceDocument'


def categories():
    """{code: {label, topic, roles, expires}} from the company standard configuration."""
    from proposal_engine.config import load_config

    layout = load_config(None)['thomas_layout']
    topics = set(layout['topic_folders'])
    result = {}
    for code, row in (layout.get('company_evidence_categories') or {}).items():
        if row['topic'] not in topics or not row.get('roles'):
            raise ValueError(f'Company evidence category {code} is misconfigured.')
        result[code] = {'label': row['label'], 'topic': row['topic'], 'roles': list(row['roles']),
                        'expires': bool(row.get('expires')), 'matches': list(row.get('matches') or [])}
    return result


def _category(code):
    found = categories().get(code)
    if found is None:
        raise ValidationError({'category': 'Choose a company evidence category.'})
    return found


def _text(value, field, limit, required=True):
    text = ' '.join(str(value or '').split())
    if (required and not text) or len(text) > limit:
        raise ValidationError({field: f'Provide {field.replace("_", " ")} of at most {limit} characters.'})
    return text


def _date(value, field):
    if value in (None, ''):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValidationError({field: 'Use the date format YYYY-MM-DD.'}) from None


def validity(document, today=None):
    """'no_expiry', 'valid', 'expiring' (within EXPIRY_WARNING_DAYS) or 'expired'."""
    today = today or timezone.localdate()
    if document.valid_until is None:
        return 'no_expiry'
    if document.valid_until < today:
        return 'expired'
    return 'expiring' if document.valid_until <= today + timedelta(days=EXPIRY_WARNING_DAYS) else 'valid'


def _name(user):
    return (user.get_full_name() or user.username) if user else None


def serialize(document, catalogue=None):
    catalogue = catalogue if catalogue is not None else categories()
    category = catalogue.get(document.category) or {}
    return {
        'id': str(document.pk), 'series': str(document.series), 'version': document.version,
        'category': document.category, 'category_label': category.get('label', document.category),
        'sections': category.get('roles', []), 'folder': category.get('topic'),
        'title': document.title, 'file_name': document.file_name, 'size': document.size, 'pages': document.pages,
        'status': document.status, 'validity': validity(document),
        'valid_from': document.valid_from.isoformat() if document.valid_from else None,
        'valid_until': document.valid_until.isoformat() if document.valid_until else None,
        'notes': document.notes,
        'uploaded_by': _name(document.uploaded_by), 'created_at': document.created_at.isoformat(),
        'approved_by': _name(document.approved_by),
        'approved_at': document.approved_at.isoformat() if document.approved_at else None,
        'retired_by': _name(document.retired_by),
        'retired_at': document.retired_at.isoformat() if document.retired_at else None,
        'retire_reason': document.retire_reason,
    }


def _audit(actor, action, document, changes=None):
    from apps.rbac.utils import create_audit_log

    create_audit_log(actor, action, RESOURCE, resource_id=document.pk,
                     resource_repr=f'{document.title} v{document.version}'[:255],
                     changes=changes or {}, metadata={'decision': 'DEC-TP-003', 'series': str(document.series)})


def list_documents(include_retired=False):
    rows = CompanyEvidenceDocument.objects.select_related('uploaded_by', 'approved_by', 'retired_by')
    if not include_retired:
        rows = rows.exclude(status='retired')
    catalogue = categories()
    return [serialize(row, catalogue) for row in rows]


def get_document(document_id):
    try:
        return CompanyEvidenceDocument.objects.select_related('uploaded_by', 'approved_by', 'retired_by').get(
            pk=uuid.UUID(str(document_id)))
    except (ValueError, CompanyEvidenceDocument.DoesNotExist):
        raise ValidationError({'document': 'This library document is unavailable.'}) from None


def _read_pdf(uploaded):
    from .opportunity_workspace import upload_limit

    name = _client_name(getattr(uploaded, 'name', ''))
    if not name.casefold().endswith('.pdf'):
        raise ValidationError({'file': 'Upload the approved document as a PDF.'})
    limit = upload_limit()   # None: no configured limit
    if not uploaded.size or (limit and uploaded.size > limit):
        raise ValidationError({'file': 'The file is empty or larger than the upload limit.'})
    data = uploaded.read()
    try:
        with pymupdf.open(stream=data, filetype='pdf') as pdf:
            if not len(pdf) or pdf.needs_pass or pdf.is_repaired:
                raise ValidationError({'file': 'The PDF is empty, password protected or damaged.'})
            pages = len(pdf)
    except (RuntimeError, ValueError, pymupdf.FileDataError):
        raise ValidationError({'file': 'The PDF could not be read.'}) from None
    return name, data, pages


def _client_name(value):
    """The client's file name only, never a path."""
    return re.split(r'[\\/]', str(value or ''))[-1].strip()[:255]


def _store(data):
    from hashlib import sha256

    from .attachment_storage import attachment_storage

    digest = sha256(data).hexdigest()
    storage, _ = attachment_storage()
    target = blob_name(digest)
    if not storage.exists(target) and storage.save(target, ContentFile(data)) != target:
        raise ValidationError({'file': 'The private store did not keep the document. Try again.'})
    return digest


def upload_document(actor, uploaded, payload):
    """Create a draft: a new library document, or (with `series`) the next version of one."""
    if uploaded is None:
        raise ValidationError({'file': 'Choose the PDF to upload.'})
    name, data, pages = _read_pdf(uploaded)
    digest = _store(data)
    series = payload.get('series')
    with transaction.atomic():
        if series:
            try:
                series = uuid.UUID(str(series))
            except ValueError:
                raise ValidationError({'series': 'This library document is unavailable.'}) from None
            versions = list(CompanyEvidenceDocument.objects.select_for_update().filter(series=series))
            if not versions:
                raise ValidationError({'series': 'This library document is unavailable.'})
            latest = max(versions, key=lambda row: row.version)
            category = payload.get('category') or latest.category
            if category != latest.category:
                raise ValidationError({'category': 'A new version keeps the category of the document.'})
            title = _text(payload.get('title') or latest.title, 'title', MAX_TITLE)
            version = latest.version + 1
        else:
            category = payload.get('category')
            title = _text(payload.get('title'), 'title', MAX_TITLE)
            series, version = uuid.uuid4(), 1
        _category(category)
        duplicate = CompanyEvidenceDocument.objects.filter(sha256=digest).exclude(status='retired').first()
        if duplicate:
            raise ValidationError({'file': f'This file is already in the library as "{duplicate.title}" '
                                           f'(version {duplicate.version}).'})
        valid_from, valid_until = _date(payload.get('valid_from'), 'valid_from'), _date(payload.get('valid_until'), 'valid_until')
        if valid_from and valid_until and valid_from > valid_until:
            raise ValidationError({'valid_until': 'The validity end date is before its start date.'})
        try:
            with transaction.atomic():
                document = CompanyEvidenceDocument.objects.create(
                    series=series, version=version, category=category, title=title, file_name=name, sha256=digest,
                    size=len(data), pages=pages, valid_from=valid_from, valid_until=valid_until,
                    notes=_text(payload.get('notes'), 'notes', MAX_NOTES, required=False), uploaded_by=actor)
        except IntegrityError:
            raise ValidationError({'series': 'This document already has a draft version. Approve or delete it first.'}) from None
        _audit(actor, 'create', document, {'version': version, 'category': category, 'sha256': digest})
    return serialize(get_document(document.pk))


def update_draft(actor, document_id, payload):
    allowed = {'title', 'category', 'valid_from', 'valid_until', 'notes'}
    if not isinstance(payload, dict) or not payload or set(payload) - allowed:
        raise ValidationError({'detail': 'Change the title, category, validity dates or notes.'})
    with transaction.atomic():
        document = CompanyEvidenceDocument.objects.select_for_update().filter(pk=get_document(document_id).pk).first()
        if document.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be changed. Upload a new version instead.'})
        changes = {}
        if 'title' in payload:
            changes['title'] = document.title = _text(payload['title'], 'title', MAX_TITLE)
        if 'category' in payload:
            _category(payload['category'])
            if document.version > 1 and payload['category'] != document.category:
                raise ValidationError({'category': 'A new version keeps the category of the document.'})
            changes['category'] = document.category = payload['category']
        for field in ('valid_from', 'valid_until'):
            if field in payload:
                value = _date(payload[field], field)
                setattr(document, field, value)
                changes[field] = value.isoformat() if value else None
        if document.valid_from and document.valid_until and document.valid_from > document.valid_until:
            raise ValidationError({'valid_until': 'The validity end date is before its start date.'})
        if 'notes' in payload:
            changes['notes'] = document.notes = _text(payload['notes'], 'notes', MAX_NOTES, required=False)
        document.save()
        _audit(actor, 'update', document, changes)
    return serialize(get_document(document.pk))


def approve(actor, document_id):
    """Approve a draft for reuse by every proposal; the previously approved version is retired."""
    today = timezone.localdate()
    with transaction.atomic():
        target = get_document(document_id)
        versions = {row.pk: row for row in CompanyEvidenceDocument.objects.select_for_update().filter(series=target.series)}
        document = versions[target.pk]
        if document.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be approved.'})
        category = _category(document.category)
        if category['expires'] and document.valid_until is None:
            raise ValidationError({'valid_until': f'{category["label"]}: enter the validity end date before approval.'})
        if document.valid_until and document.valid_until < today:
            raise ValidationError({'valid_until': 'This document has already expired. Upload the current version.'})
        if document.valid_from and document.valid_from > today:
            raise ValidationError({'valid_from': 'This document is not valid yet. Approve it from its start date.'})
        clash = CompanyEvidenceDocument.objects.filter(status='approved').exclude(series=document.series).filter(
            file_name__iexact=document.file_name).first()
        if clash and _category(clash.category)['topic'] == category['topic']:
            raise ValidationError({'file': f'"{clash.title}" already uses the file name {document.file_name} in the '
                                           f'{category["topic"]} folder. Upload this document under another name.'})
        now = timezone.now()
        for previous in versions.values():
            if previous.status == 'approved':
                previous.status, previous.retired_by, previous.retired_at = 'retired', actor, now
                previous.retire_reason = f'Superseded by version {document.version}'
                previous.save(update_fields=['status', 'retired_by', 'retired_at', 'retire_reason', 'updated_at'])
                _audit(actor, 'update', previous, {'status': 'retired', 'superseded_by': document.version})
        document.status, document.approved_by, document.approved_at = 'approved', actor, now
        document.save(update_fields=['status', 'approved_by', 'approved_at', 'updated_at'])
        _audit(actor, 'update', document, {'status': 'approved'})
    return serialize(get_document(document.pk))


def retire(actor, document_id, payload):
    reason = _text((payload or {}).get('reason'), 'reason', MAX_REASON)
    with transaction.atomic():
        document = CompanyEvidenceDocument.objects.select_for_update().filter(pk=get_document(document_id).pk).first()
        if document.status != 'approved':
            raise ValidationError({'detail': 'Only an approved document can be retired. Delete a draft instead.'})
        document.status, document.retired_by, document.retired_at = 'retired', actor, timezone.now()
        document.retire_reason = reason
        document.save(update_fields=['status', 'retired_by', 'retired_at', 'retire_reason', 'updated_at'])
        _audit(actor, 'update', document, {'status': 'retired', 'reason': reason})
    return serialize(get_document(document.pk))


def delete_draft(actor, document_id):
    with transaction.atomic():
        document = CompanyEvidenceDocument.objects.select_for_update().filter(pk=get_document(document_id).pk).first()
        if document.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be deleted. Retire an approved document instead.'})
        _audit(actor, 'delete', document, {'status': 'deleted'})
        document.delete()   # the immutable file object stays: an approved proposal may still enclose it


def open_document(document_id):
    """(file handle, file name) after verifying the stored bytes."""
    from types import SimpleNamespace

    from .attachment_storage import attachment_storage
    from .private_attachments import _read

    document = get_document(document_id)
    storage, _ = attachment_storage()
    stored = SimpleNamespace(storage_name=blob_name(document.sha256), storage_encoding='identity',
                             stored_size=document.size, stored_sha256=document.sha256,
                             size=document.size, sha256=document.sha256)
    return _read(stored, storage), document.file_name


# --- proposal integration --------------------------------------------------------------------

def catalog_entries():
    """Approved library versions as default catalog entries for `ensure_defaults`.

    Expired documents are still provisioned so the build reports them (STATIC_ASSET_EXPIRED);
    retired documents are not provisioned into new bids.
    """
    catalogue = categories()
    entries = {}
    for document in CompanyEvidenceDocument.objects.filter(status='approved'):
        category = catalogue.get(document.category)
        if category is None:
            continue
        slot = 'lib-' + document.series.hex[:20]
        entries[slot] = {
            'slot': slot, 'name': document.file_name, 'topic': category['topic'], 'role': category['roles'][0],
            'roles': category['roles'], 'kind': 'library', 'selected': True, 'pages': document.pages,
            'sha256': document.sha256, 'size': document.size,
            'release': f'{document.approved_at:%Y%m%d%H%M%S%f}-{document.pk.hex}',
            'library': {'id': str(document.pk), 'series': str(document.series), 'version': document.version,
                        'title': document.title, 'category': document.category},
        }
    return entries


def library_status(entries, today=None):
    """{library id: (state, document)} for provisioned library entries; state is 'valid',
    'expiring', 'expired' or 'retired' (retired, deleted or superseded and not yet replaced)."""
    today = today or timezone.localdate()
    ids = {entry['library']['id'] for entry in entries}
    documents = {str(row.pk): row for row in CompanyEvidenceDocument.objects.filter(pk__in=ids)}
    result = {}
    for identifier in ids:
        document = documents.get(identifier)
        if document is None or document.status != 'approved':
            result[identifier] = ('retired', document)
            continue
        state = validity(document, today)
        result[identifier] = ('valid' if state == 'no_expiry' else state, document)
    return result


def invalid_enclosures(sections, today=None):
    """Recheck the pinned approval and bytes, not just their status on the day the draft was built."""
    entries = [item for section in sections for item in section.get('attachments') or [] if item.get('library')]
    if not entries:
        return []
    statuses = library_status(entries, today)
    invalid = []
    for item in entries:
        state, document = statuses[item['library']['id']]
        if state not in ('valid', 'expiring') or document.sha256 != item.get('sha256'):
            invalid.append(item['library']['title'])
    return invalid
