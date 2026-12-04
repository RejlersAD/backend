"""Durable tender ZIP import: extract archive entries into private uploads and queue classification."""
import hashlib
import logging
import os
import zipfile
from datetime import timedelta
from io import BytesIO
from time import monotonic
from uuid import uuid4

from django.core.files import File
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from .document_classification import queue_classification
from .document_versions import materialize_document
from .models import OpportunityWorkspace, OpportunityWorkspaceUpload, OpportunityZipImport
from .opportunity_workspace import _actor, require_access, WorkspaceAPIError
from .private_attachments import _name, _read, _storage

logger = logging.getLogger(__name__)

# Longer than the task's hard time limit: a second worker must never start while one is extracting
# (a short lease let concurrent runs collide on already-stored entries and fail large tender imports).
LEASE_SECONDS = 1800
MAX_ZIP_ENTRIES = 5000
MAX_ENTRY_BYTES = 64 * 1024 * 1024  # bid decks and drawings exceed 32 MiB


def max_total_bytes():
    """Total extracted size; SALES_ZIP_MAX_TOTAL_BYTES overrides the 2 GiB default (tender packages can exceed it)."""
    from django.conf import settings
    return int(getattr(settings, 'SALES_ZIP_MAX_TOTAL_BYTES', 0) or MAX_TOTAL_BYTES)


def max_entry_bytes():
    """Per-entry limit; SALES_ZIP_MAX_ENTRY_BYTES overrides the 64 MiB default (bid decks can exceed it)."""
    from django.conf import settings
    return int(getattr(settings, 'SALES_ZIP_MAX_ENTRY_BYTES', 0) or MAX_ENTRY_BYTES)
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024  # real tender packages exceed 512 MiB
MAX_NESTING_DEPTH = 5
MAX_COMPRESSION_RATIO = 200


def dispatch_zip_import(zip_import_id):
    """Start extraction now; the queued row stays due for the Beat dispatcher if the broker is unavailable."""
    try:
        from .tasks import import_opportunity_zip
        import_opportunity_zip.delay(str(zip_import_id))
    except Exception:
        pass


def due_zip_import_ids(limit=50):
    now = timezone.now()
    return list(OpportunityZipImport.objects.filter(
        Q(status='queued') | Q(status='running'),
        Q(lease_until__isnull=True) | Q(lease_until__lt=now),
    ).order_by('updated_at', 'pk').values_list('pk', flat=True)[:limit])


def _safe_path(name):
    parts = name.replace('\\', '/').split('/')
    return not (name.startswith('/') or os.path.isabs(name) or '..' in parts)


def _same_name(workspace, job, normalized_name):
    """Files already in the import's folder under this name (any version)."""
    return OpportunityWorkspaceUpload.objects.filter(
        workspace=workspace, folder_key=job.folder_key, subfolder__isnull=True,
        provider='radai', normalized_name=normalized_name,
    ).exclude(status__in=('failed', 'deleted'))


def _store_entry(storage, fingerprint, workspace, actor, job, entry_name, source_path, data, stats):
    """Store one entry. A file already in the folder with the same name is skipped when its content
    is identical (packages repeat attachments) and recorded as a failed entry otherwise; neither
    stops the rest of the import."""
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()
    normalized_name = hashlib.sha256(entry_name.casefold().encode('utf-8')).hexdigest()
    existing = _same_name(workspace, job, normalized_name)
    if existing.filter(sha256=digest).exists():
        stats['skipped'] += 1
        stats['duplicates'] += 1
        return
    if existing.exists():
        _entry_failed(job, stats, 'name_conflict', source_path)
        return
    try:
        with transaction.atomic():
            upload = OpportunityWorkspaceUpload.objects.create(
                workspace=workspace, request_id=uuid4(), actor=actor,
                folder_key=job.folder_key, name=entry_name, size=size, sha256=digest,
                provider='radai', storage_encoding='identity', stored_size=size,
                stored_sha256=digest, storage_fingerprint=fingerprint,
                normalized_name=normalized_name,
                mime_type='', status='ready', version_number=1,
                zip_import=job, source_path=source_path,
            )
            upload.storage_name = _name(upload)
            upload.save(update_fields=['storage_name'])
            storage.save(upload.storage_name, File(BytesIO(data)))
            materialize_document(upload)
            queue_classification(upload, actor)
    except IntegrityError:
        # Another upload took the name meanwhile.
        if _same_name(workspace, job, normalized_name).filter(sha256=digest).exists():
            stats['skipped'] += 1
            stats['duplicates'] += 1
        else:
            _entry_failed(job, stats, 'name_conflict', source_path)
        return
    except Exception:
        logger.exception('ZIP import %s could not store an entry', job.pk)
        _entry_failed(job, stats, 'entry_store_failed', source_path)
        return
    stats['processed'] += 1


def _entry_failed(job, stats, code, path):
    stats['failed'] += 1
    job.errors.append({'code': code, 'path': path})


def _archive_error(job, stats, code, path):
    stats['skipped'] += 1
    job.errors.append({'code': code, 'path': path})


PROGRESS_SECONDS = 2


def _progress(job, stats, force=False):
    """Publish counts while extracting so the workspace can show live progress."""
    now = monotonic()
    if not force and now - stats.get('reported_at', 0) < PROGRESS_SECONDS:
        return
    stats['reported_at'] = now
    OpportunityZipImport.objects.filter(pk=job.pk).update(
        entries_total=stats['found'], processed=stats['processed'],
        skipped=stats['skipped'], failed=stats['failed'], updated_at=timezone.now())


def _extract(archive, job, workspace, actor, prefix, stats, storage, fingerprint, depth=0):
    if depth > MAX_NESTING_DEPTH:
        _archive_error(job, stats, 'nested_archive_limit', prefix)
        return
    infos = archive.infolist()
    stats['seen'] += len(infos)
    # Nested ZIPs count as their files once opened, not as one entry.
    stats['found'] += sum(1 for info in infos if not info.is_dir()
                          and not info.filename.lower().endswith('.zip'))
    _progress(job, stats, force=True)
    if stats['seen'] > MAX_ZIP_ENTRIES:
        _archive_error(job, stats, 'archive_entry_limit', prefix or archive.filename)
        return
    for info in infos:
        if info.is_dir():
            continue
        name = info.filename.replace('\\', '/')
        full = (prefix + '/' + name) if prefix else name
        if not _safe_path(full):
            _archive_error(job, stats, 'unsafe_path', full)
            continue
        if info.flag_bits & 0x1:
            _archive_error(job, stats, 'encrypted_entry', full)
            continue
        mode = info.external_attr >> 16
        if mode and mode & 0o170000 == 0o120000:
            _archive_error(job, stats, 'symbolic_link_entry', full)
            continue
        # A nested ZIP is a container: its files get the per-entry limit when opened, so the
        # archive itself is bounded by the package total (and the ratio check) instead.
        limit = max_total_bytes() if name.lower().endswith('.zip') else max_entry_bytes()
        if info.file_size < 0 or info.file_size > limit:
            _archive_error(job, stats, 'entry_size_limit', full)
            continue
        if info.compress_size and info.file_size > info.compress_size * MAX_COMPRESSION_RATIO:
            _archive_error(job, stats, 'compression_ratio_limit', full)
            continue
        if stats['bytes_read'] + info.file_size > max_total_bytes():
            _archive_error(job, stats, 'archive_size_limit', full)
            continue
        try:
            data = archive.read(info)
        except (zipfile.BadZipFile, RuntimeError, OSError):
            _archive_error(job, stats, 'entry_read_failed', full)
            continue
        stats['bytes_read'] += len(data)
        if name.lower().endswith('.zip'):
            try:
                with zipfile.ZipFile(BytesIO(data)) as nested:
                    _extract(
                        nested, job, workspace, actor, full, stats, storage, fingerprint,
                        depth + 1,
                    )
            except zipfile.BadZipFile:
                _archive_error(job, stats, 'invalid_nested_archive', full)
            continue
        _store_entry(storage, fingerprint, workspace, actor, job, name, full, data, stats)
        _progress(job, stats)


def run_zip_import(zip_import_id):
    token, now = uuid4(), timezone.now()
    with transaction.atomic():
        job = OpportunityZipImport.objects.select_for_update().filter(pk=zip_import_id).first()
        if job is None or job.status == 'completed':
            return {'processed': False}
        if job.lease_until and job.lease_until > now:
            return {'processed': False}
        job.lease_token = token
        job.lease_until = now + timedelta(seconds=LEASE_SECONDS)
        job.status = 'running'
        job.error_code = ''
        job.errors = []
        job.save()
    try:
        actor = _actor(job.actor_id)
        opportunity = job.opportunity
        require_access(actor, opportunity, 'export')
        workspace, _ = OpportunityWorkspace.objects.get_or_create(opportunity=opportunity)
    except PermissionDenied:
        job.status = 'failed'
        job.error_code = 'access_denied'
        job.lease_token = job.lease_until = None
        job.save()
        return {'processed': True, 'status': 'failed'}
    stats = {'processed': 0, 'skipped': 0, 'failed': 0, 'duplicates': 0, 'seen': 0, 'bytes_read': 0, 'found': 0}
    stage = 'source_unavailable'
    try:
        storage, fingerprint = _storage()
        source = job.source_upload
        if source is None:
            raise WorkspaceAPIError('source_unavailable')
        output = _read(source, storage)
        try:
            stage = 'invalid_archive'
            with zipfile.ZipFile(output) as archive:
                stage = 'zip_extraction_failed'
                _extract(archive, job, workspace, actor, '', stats, storage, fingerprint)
        finally:
            output.close()
    except Exception:
        # Keep what was extracted; record the stage that failed instead of a generic code.
        logger.exception('ZIP import %s failed (%s)', job.pk, stage)
        job.status = 'failed'
        job.error_code = stage
        job.entries_total = max(stats['found'], stats['processed'] + stats['skipped'] + stats['failed'])
        job.processed, job.skipped, job.failed = stats['processed'], stats['skipped'], stats['failed']
        job.lease_token = job.lease_until = None
        job.save()
        if stats['processed']:
            _start_analysis(opportunity, actor)
        return {'processed': True, 'status': 'failed'}
    processed = stats['processed']
    skipped = stats['skipped'] - stats['duplicates']  # identical repeats are not a problem
    failed = stats['failed']
    if failed and not processed:
        status, error_code = 'failed', 'zip_extraction_failed'
    elif failed:
        status, error_code = 'partial', 'entries_failed'
    elif (processed or stats['duplicates']) and not skipped:
        status, error_code = 'completed', ''  # also a re-import whose files are all present
    elif processed:
        status, error_code = 'partial', ''
    else:
        status, error_code = 'failed', 'zip_extraction_failed'
    job.status = status
    job.error_code = error_code
    # Repeated identical files are left out of the counts, so the totals add up.
    job.entries_total = max(stats['found'] - stats['duplicates'], processed + skipped + failed)
    job.processed = processed
    job.skipped = skipped
    job.failed = failed
    job.lease_token = job.lease_until = None
    job.save()
    if processed:
        _start_analysis(opportunity, actor)
    return {'processed': bool(processed), 'status': status}


def _start_analysis(opportunity, actor):
    """Scan the newly extracted documents for the uploader so the Technical Proposal can be
    drafted without a manual analysis step. Analysis failures never fail the import."""
    try:
        from .opportunity_analysis import request_analysis
        request_analysis(opportunity, actor)
    except Exception:
        pass
