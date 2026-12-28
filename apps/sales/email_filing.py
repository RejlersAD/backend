"""File an email and its attachments into the opportunity's existing folders (no AI).

Runs after an email is linked to an opportunity (automatically or by a person)
or creates one. Reuses the normal private upload path, so folders, versions,
permissions, audit and document classification stay exactly as for a manual
upload.

- The email goes to Correspondence. Shared-mailbox emails are downloaded from
  Outlook as the original .eml; archive emails, whose original file is not kept,
  get a copy rebuilt from the saved email (marked as such in its headers).
- Each attachment goes to the folder its content proves (Award and Submitted
  never from a filename alone); otherwise Tender, flagged for review.
- A file whose SHA-256 is already stored in this opportunity is not stored again.
- A file with the same name as one already filed becomes its next version in
  that folder; earlier versions stay.
- Uploads are made by the person who linked the email, or, for automatic
  links, by the opportunity owner (user decision 2026-12-28). With no user who
  has access, nothing is filed and the audit says a person must file it.

Filing never raises: a failure is logged and recorded; the link stays.
"""

import hashlib
import logging
import re
import unicodedata
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, formataddr
from io import BytesIO
from uuid import NAMESPACE_URL, uuid5

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException

from .document_classification_content import TYPE_FOLDERS, extract_document_text, rule_suggestion
from .models import Deal, OpportunityAuditEvent, OpportunityWorkspaceUpload, SalesEmailIntake, SalesMailboxConnection
from .opportunity_workspace import _actor, require_access

logger = logging.getLogger(__name__)

EVENT = 'email_filed_to_opportunity'
MAX_ATTACHMENTS = 20
_UNSAFE = re.compile(r'[\x00-\x1f\x7f"*:<>?/\\|]+')


def filing_actor(deal, preferred_id=None):
    """The person who acted, else the opportunity owner; only users with upload access."""
    for pk in (preferred_id, deal.owner_id):
        user = _actor(pk)
        if user is None or not user.is_active:
            continue
        try:
            require_access(user, deal, 'create', 'update')
        except APIException:
            continue
        return user
    return None


def _clean(value):
    return re.sub(r'[\r\n]+', ' ', str(value or '')).strip()


def _email_name(subject, received_at, key):
    stamp = timezone.localtime(received_at).strftime('%Y-%m-%d %H%M') if received_at else 'undated'
    title = re.sub(r'\s+', ' ', _UNSAFE.sub(' ', subject or '')).strip(' .')[:80] or 'Email'
    return f'Email {stamp} - {title} [{hashlib.sha256(key.encode()).hexdigest()[:8]}].eml'


def _saved_copy(intake):
    """Archive sources keep attachments but not the original .eml file."""
    message = EmailMessage()
    message['Subject'] = _clean(intake.subject)
    try:
        message['From'] = formataddr((_clean(intake.sender_name), _clean(intake.sender_email)))
    except (ValueError, TypeError):
        message['From'] = _clean(intake.sender_email)
    message['Date'] = format_datetime(intake.received_at)
    if intake.internet_message_id:
        message['Message-ID'] = _clean(intake.internet_message_id)
    message['X-RADAI-Copy'] = 'Rebuilt from the saved email text; the original file was not kept.'
    message.set_content(intake.body_preview or '')
    return message.as_bytes(policy=policy.SMTP)


def _verify_mime(raw, intake):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    norm = lambda value: re.sub(r'\s+', ' ', str(value or '')).strip()  # noqa: E731
    if intake.internet_message_id:
        if norm(message.get('Message-ID')) != norm(intake.internet_message_id):
            raise ValueError('downloaded email does not match the saved Message-ID')
    elif norm(message.get('Subject')) != norm(intake.subject):
        raise ValueError('downloaded email does not match the saved subject')
    return message


def _mime_attachments(message):
    from .evidence.attachment_store import safe_filename
    files = []
    for index, part in enumerate(message.iter_attachments(), 1):
        if part.get_content_disposition() != 'attachment' or part.is_multipart():
            continue
        content = part.get_payload(decode=True)
        if not content:
            continue
        name = safe_filename(part.get_filename(), index)
        text, diagnostic = extract_document_text(BytesIO(content), name, len(content))
        files.append({'role': 'attachment', 'name': name, 'content': content,
                      'mime': part.get_content_type(), 'text': text or '', 'diagnostic': diagnostic})
        if len(files) >= MAX_ATTACHMENTS:
            break
    return files


def _row_attachments(intake):
    from .evidence.attachment_store import read_attachment
    files = []
    for row in intake.source_attachments.order_by('source_part_index', 'pk')[:MAX_ATTACHMENTS]:
        chunks = row.text_chunks if isinstance(row.text_chunks, list) else []
        text = '\n'.join(item.get('text', '') for item in chunks
                         if isinstance(item, dict) and isinstance(item.get('text'), str))
        files.append({'role': 'attachment', 'name': row.name, 'content': read_attachment(row).getvalue(),
                      'mime': row.mime_type or 'application/octet-stream', 'text': text,
                      'diagnostic': row.extraction_diagnostic if row.extraction_status != 'read' else ''})
    return files


def _normalized(name):
    return hashlib.sha256(unicodedata.normalize('NFC', name).casefold().encode('utf-8')).hexdigest()


def _folder_for(deal, item):
    """Same name already filed → that folder (new version); else content-proven type; else Tender."""
    if item['role'] == 'email':
        return 'correspondence', 'email'
    existing = OpportunityWorkspaceUpload.objects.filter(
        workspace__opportunity=deal, provider='radai', status='ready', subfolder__isnull=True,
        normalized_name=_normalized(item['name']),
    ).order_by('-version_number').values_list('folder_key', flat=True).first()
    if existing:
        return existing, 'revision'
    kind, evidence = rule_suggestion(item['name'], item['text'])
    content_backed = not item['diagnostic'] and any(entry['source'] == 'content' for entry in evidence)
    if content_backed and kind in TYPE_FOLDERS:
        return TYPE_FOLDERS[kind], kind
    return 'tender', 'needs_review'


def _record(deal, audit_actor, trace, method, files, state, filed_as=None):
    return OpportunityAuditEvent.objects.create(
        opportunity=deal, actor=audit_actor, event_type=EVENT,
        data={**trace, 'method': method, 'state': state, 'files': files,
              'filed_as_user_id': filed_as.pk if filed_as else None},
    )


def _file(deal, actor, audit_actor, *, source_key, trace, method, files):
    from .private_attachments import upload_private_file
    results = []
    for item in files:
        digest = hashlib.sha256(item['content']).hexdigest()
        row = {'name': item['name'], 'role': item['role'], 'sha256': digest, 'size': len(item['content'])}
        duplicate = OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=deal, sha256=digest, status='ready',
        ).values('pk', 'folder_key', 'name', 'version_number').first()
        if duplicate:
            row.update(status='already_filed', folder=duplicate['folder_key'], upload_id=str(duplicate['pk']),
                       existing_name=duplicate['name'], version=duplicate['version_number'])
            results.append(row)
            continue
        folder, kind = _folder_for(deal, item)
        row.update(folder=folder, document_type=kind)
        request_id = uuid5(NAMESPACE_URL, f'radai-email-filing:{deal.pk}:{source_key}:{digest}')
        try:
            upload_private_file(
                deal, actor, folder, SimpleUploadedFile(item['name'], item['content'], content_type=item['mime']),
                request_id,
            )
        except APIException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            row.update(status='failed', error=str(detail.get('code') or exc.default_code)[:60])
            results.append(row)
            continue
        stored = OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=deal, request_id=request_id,
        ).values('pk', 'version_number').first() or {}
        row.update(status='revision' if (stored.get('version_number') or 1) > 1 else 'filed',
                   upload_id=str(stored.get('pk', '')), version=stored.get('version_number'))
        results.append(row)
    failed = any(row['status'] == 'failed' for row in results)
    _record(deal, audit_actor, trace, method, results, 'partial' if failed else 'complete', actor)
    return results


def _intake_trace(intake):
    return {
        'source_email_intake_id': str(intake.pk), 'source_message_id': intake.source_message_id,
        'source_mailbox_address': intake.source_mailbox_address, 'sender_email': intake.sender_email,
        'sender_name': intake.sender_name[:255], 'subject': intake.subject[:300],
        'received_at': intake.received_at.isoformat() if intake.received_at else None,
    }


def file_intake(intake_id, *, actor_id=None, method='automatic'):
    """File a saved email (and its attachments) under the opportunity it is linked to."""
    try:
        intake = SalesEmailIntake.objects.select_related('opportunity', 'mailbox_connection').filter(
            pk=intake_id).first()
        if intake is None or not intake.opportunity_id or intake.opportunity.is_deleted:
            return None
        deal = intake.opportunity
        trace = _intake_trace(intake)
        audit_actor = _actor(actor_id) if method != 'automatic' else None
        actor = filing_actor(deal, actor_id)
        if actor is None:
            _record(deal, audit_actor, trace, method, [], 'waiting_for_person')
            return None
        if intake.mailbox_connection_id:
            from .evidence.attachment_store import ingest_original_eml_attachments
            from .microsoft_graph import SalesMicrosoftGraphService
            raw = SalesMicrosoftGraphService(intake.mailbox_connection).get_message_mime(intake.source_message_id)
            _verify_mime(raw, intake)
            if not intake.source_attachments.exists():
                ingest_original_eml_attachments(intake, intake.source_mailbox_address, raw, verified_source=True)
        else:
            raw = _saved_copy(intake)
        email = {'role': 'email', 'name': _email_name(intake.subject, intake.received_at, intake.source_message_id),
                 'content': raw, 'mime': 'message/rfc822', 'text': '', 'diagnostic': ''}
        return _file(deal, actor, audit_actor, source_key=f'intake:{intake.pk}', trace=trace, method=method,
                     files=[email, *_row_attachments(intake)])
    except Exception:  # noqa: BLE001 - filing must never undo or block the link
        logger.exception('Filing email intake %s to its opportunity failed', intake_id)
        try:
            intake = SalesEmailIntake.objects.select_related('opportunity').filter(pk=intake_id).first()
            if intake and intake.opportunity_id:
                _record(intake.opportunity, None, _intake_trace(intake), method, [], 'failed')
        except Exception:  # noqa: BLE001
            logger.exception('Recording the filing failure for intake %s failed', intake_id)
        return None


def file_mailbox_message(connection_id, message_id, deal_id, *, actor_id, trace=None, method='created_from_email'):
    """File a live shared-mailbox message used to create an opportunity."""
    trace = {**(trace or {}), 'source_message_id': message_id, 'source_mailbox_connection_id': str(connection_id)}
    try:
        deal = Deal.objects.filter(pk=deal_id, is_deleted=False).first()
        connection = SalesMailboxConnection.objects.filter(pk=connection_id).first()
        if deal is None or connection is None:
            return None
        audit_actor = _actor(actor_id)
        actor = filing_actor(deal, actor_id)
        if actor is None:
            _record(deal, audit_actor, trace, method, [], 'waiting_for_person')
            return None
        from .microsoft_graph import SalesMicrosoftGraphService
        raw = SalesMicrosoftGraphService(connection).get_message_mime(message_id)
        message = BytesParser(policy=policy.default).parsebytes(raw)
        subject = str(message.get('Subject') or '')
        received = trace.get('received_at')
        received = parse_datetime(received) if isinstance(received, str) else received
        trace.setdefault('subject', subject[:300])
        email = {'role': 'email', 'name': _email_name(subject, received, message_id),
                 'content': raw, 'mime': 'message/rfc822', 'text': '', 'diagnostic': ''}
        return _file(deal, actor, audit_actor, source_key=f'mailbox:{connection_id}:{message_id}', trace=trace,
                     method=method, files=[email, *_mime_attachments(message)])
    except Exception:  # noqa: BLE001 - filing must never undo or block the opportunity
        logger.exception('Filing mailbox message to opportunity %s failed', deal_id)
        try:
            deal = Deal.objects.filter(pk=deal_id).first()
            if deal:
                _record(deal, None, trace, method, [], 'failed')
        except Exception:  # noqa: BLE001
            logger.exception('Recording the filing failure for opportunity %s failed', deal_id)
        return None
