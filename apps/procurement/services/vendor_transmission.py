"""Controlled, auditable vendor delivery for an approved Purchase Order."""

from copy import deepcopy
import hashlib
from uuid import UUID

from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.rbac.utils import create_audit_log
from ..models import PurchaseOrder
from .document_filenames import build_procurement_pdf_filename
from .purchase_order_content import purchase_order_content_fingerprint, vendor_issue
from .purchase_order_exports import build_purchase_order_pdf
from .purchase_order_lifecycle import (
    lock_purchase_order,
    require_purchase_order_approval,
    validate_purchase_order_transition,
)
from .purchase_order_numbering import PurchaseOrderNumberService


TRANSMISSION_KEY = '_vendor_transmission_history'


class VendorTransmissionConflict(APIException):
    status_code = 409
    default_detail = 'The Purchase Order transmission state changed. Refresh and review the attempt.'
    default_code = 'vendor_transmission_conflict'


class VendorTransmissionFailure(APIException):
    status_code = 502
    default_detail = 'The Purchase Order could not be accepted by the email transport.'
    default_code = 'vendor_transmission_failed'


class VendorTransmissionUncertain(APIException):
    status_code = 503
    default_detail = 'The email transport may have accepted the Purchase Order, but RADAI could not record completion.'
    default_code = 'vendor_transmission_uncertain'


def latest_transmission(order):
    contacts = order.contact_persons if isinstance(order.contact_persons, dict) else {}
    attempts = contacts.get(TRANSMISSION_KEY) or []
    return attempts[-1] if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict) else None


def _require_fresh(value, current):
    parsed = parse_datetime(str(value or ''))
    if parsed is None or timezone.is_naive(parsed):
        raise ValidationError({'expected_updated_at': 'The exact saved timestamp is required.'})
    if parsed != current:
        raise VendorTransmissionConflict({'expected_updated_at': 'The Purchase Order changed. Refresh before transmitting it.'})


def _recipient(order):
    email = str(order.seller_email or getattr(order.vendor, 'email', '') or '').strip()
    try:
        validate_email(email)
    except DjangoValidationError as exc:
        raise ValidationError({'seller_email': 'Record a valid vendor email before transmitting this Purchase Order.'}) from exc
    return email


def _request_id(value):
    try:
        return str(UUID(str(value or '')))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError({'request_id': 'A transmission request UUID is required.'}) from exc


def _validate_order(order):
    if order.status != 'draft':
        raise VendorTransmissionConflict({'status': 'Only an approved draft Purchase Order can be transmitted.'})
    require_purchase_order_approval(order)
    validate_purchase_order_transition(order, 'sent')
    verified, message = PurchaseOrderNumberService.verify(
        order.po_number, order.pr_reference.pr_number if order.pr_reference_id else None,
    )
    if not verified:
        raise ValidationError({'po_number': f'PO number verification failed: {message}'})


def _save_attempt(order, attempt):
    contacts = deepcopy(order.contact_persons if isinstance(order.contact_persons, dict) else {})
    attempts = contacts.get(TRANSMISSION_KEY) or []
    if not isinstance(attempts, list):
        raise ValidationError({'contact_persons': 'Vendor transmission evidence is invalid and requires review.'})
    if attempt['request_id'] not in {row.get('request_id') for row in attempts if isinstance(row, dict)}:
        attempts.append(attempt)
    else:
        attempts = [
            attempt if row.get('request_id') == attempt['request_id'] else row
            for row in attempts if isinstance(row, dict)
        ]
    contacts[TRANSMISSION_KEY] = attempts
    order.contact_persons = contacts


def _audit(order, actor, attempt, action='update', **extra):
    create_audit_log(
        user=actor,
        action=action,
        resource_type='PurchaseOrder',
        resource_id=str(order.pk),
        resource_repr=order.po_number,
        changes={'vendor_transmission': {'before': None, 'after': attempt}},
        metadata={
            'command': 'transmit_purchase_order_to_vendor',
            'request_id': attempt['request_id'],
            'content_fingerprint': attempt['content_fingerprint'],
            'transmission_status': attempt['status'],
            **extra,
        },
    )


@transaction.atomic
def _reserve_transmission(order_id, actor, payload):
    order = lock_purchase_order(PurchaseOrder.objects.select_related('vendor', 'pr_reference').get(pk=order_id))
    if not isinstance(payload, dict) or set(payload) != {'request_id', 'expected_updated_at'}:
        raise ValidationError({'error': 'Transmission accepts only request_id and expected_updated_at.'})
    request_id = _request_id(payload.get('request_id'))
    fingerprint = purchase_order_content_fingerprint(order)
    attempts = (order.contact_persons or {}).get(TRANSMISSION_KEY) or []
    existing = next((row for row in attempts if isinstance(row, dict) and row.get('request_id') == request_id), None)
    if existing:
        if (
            existing.get('actor_id') != str(actor.pk)
            or existing.get('content_fingerprint') != fingerprint
        ):
            raise VendorTransmissionConflict('This transmission request identifier has already been used for another operation.')
        if existing.get('status') == 'queued':
            raise VendorTransmissionConflict(
                'A transmission attempt is queued or its outcome is uncertain. Reconcile it before retrying; RADAI will not resend automatically.'
            )
        return order, existing, True

    _validate_order(order)
    supplier_issue = vendor_issue(order.vendor)
    if supplier_issue:
        raise ValidationError({'vendor': supplier_issue})
    _require_fresh(payload.get('expected_updated_at'), order.updated_at)
    accepted = next((
        row for row in attempts
        if isinstance(row, dict)
        and row.get('content_fingerprint') == fingerprint
        and row.get('status') == 'accepted_by_transport'
    ), None)
    if accepted:
        raise VendorTransmissionConflict('This approved Purchase Order revision has already been accepted by the email transport.')
    queued = next((
        row for row in attempts
        if isinstance(row, dict)
        and row.get('content_fingerprint') == fingerprint
        and row.get('status') == 'queued'
    ), None)
    if queued:
        raise VendorTransmissionConflict(
            'Another transmission for this approved Purchase Order is queued or uncertain. '
            'Reconcile the existing attempt before starting a new delivery.'
        )
    attempt = {
        'request_id': request_id,
        'status': 'queued',
        'actor_id': str(actor.pk),
        'actor_name': actor.get_full_name() or actor.get_username(),
        'actor_email': str(actor.email or '').lower(),
        'recipient': _recipient(order),
        'content_fingerprint': fingerprint,
        'queued_at': timezone.now().isoformat(),
        'expected_updated_at': payload['expected_updated_at'],
        'smtp_accepted_at': None,
        'failure_type': '',
        'failure_message': '',
        'transport_result': '',
        'delivery_confirmed': False,
    }
    _save_attempt(order, attempt)
    order.save(update_fields=['contact_persons', 'updated_at'])
    _audit(order, actor, attempt)
    return order, attempt, False


def _finish_transmission(
    order_id, actor, request_id, fingerprint, *, failure=None, transport_result=None,
    attachment_sha256='', attachment_size=0,
):
    with transaction.atomic():
        order = lock_purchase_order(PurchaseOrder.objects.select_related('vendor', 'pr_reference').get(pk=order_id))
        attempts = (order.contact_persons or {}).get(TRANSMISSION_KEY) or []
        attempt = next((row for row in attempts if row.get('request_id') == request_id), None)
        if not isinstance(attempt, dict) or attempt.get('status') != 'queued':
            raise VendorTransmissionConflict()
        if purchase_order_content_fingerprint(order) != fingerprint or attempt.get('content_fingerprint') != fingerprint:
            raise VendorTransmissionConflict('The approved Purchase Order changed during transmission.')
        attempt = deepcopy(attempt)
        if failure is None:
            _validate_order(order)
            attempt.update(
                status='accepted_by_transport',
                smtp_accepted_at=timezone.now().isoformat(),
                transport_result=str(transport_result or 'accepted'),
                attachment_sha256=attachment_sha256,
                attachment_size=attachment_size,
            )
            validate_purchase_order_transition(order, 'sent')
            order.status = 'sent'
        else:
            attempt.update(
                status='failed',
                failure_type=type(failure).__name__,
                failure_message=str(failure)[:500],
                failed_at=timezone.now().isoformat(),
            )
        _save_attempt(order, attempt)
        update_fields = ['contact_persons', 'updated_at']
        if failure is None:
            update_fields.append('status')
        order.save(update_fields=update_fields)
        _audit(order, actor, attempt, failure_type=attempt.get('failure_type', ''))
        return order, attempt


def transmit_purchase_order(observed, actor, payload):
    if not actor or not getattr(actor, 'is_authenticated', False) or not getattr(actor, 'is_active', False):
        raise PermissionDenied('An active authorized employee is required for vendor transmission.')
    order, attempt, replayed = _reserve_transmission(observed.pk, actor, payload)
    if replayed:
        return order, attempt, True

    try:
        content, warnings = build_purchase_order_pdf(order)
        attachment_sha256 = hashlib.sha256(content).hexdigest()
        attachment_size = len(content)
        filename = build_procurement_pdf_filename(order.po_number, 'po', order.po_date)
        email = EmailMultiAlternatives(
            subject=f'Purchase Order {order.po_number}',
            body=(
                f'Dear {order.vendor.name},\n\n'
                f'Please find attached Purchase Order {order.po_number} from Rejlers.\n\n'
                'This message confirms only acceptance by the configured email transport; '
                'please acknowledge the order through your established channel.'
            ),
            from_email=None,
            to=[attempt['recipient']],
        )
        email.attach(filename, content, 'application/pdf')
        transport_result = email.send(fail_silently=False)
        if transport_result != 1:
            raise RuntimeError(f'Email transport reported {transport_result} accepted messages.')
    except Exception as exc:
        updated, failed = _finish_transmission(
            order.pk, actor, attempt['request_id'], attempt['content_fingerprint'], failure=exc,
        )
        from .procurement_notifications import notify_purchase_order_outcome
        notify_purchase_order_outcome(
            updated, 'transmission_failed', actor,
            status=updated.status, reason=failed.get('failure_message', ''),
        )
        raise VendorTransmissionFailure({
            'error': 'The Purchase Order was not transmitted. Review the recorded attempt and retry.',
            'request_id': failed['request_id'],
            'transmission_status': 'failed',
            'detail': failed.get('failure_message', ''),
        }) from exc

    try:
        updated, accepted = _finish_transmission(
            order.pk, actor, attempt['request_id'], attempt['content_fingerprint'],
            transport_result=transport_result,
            attachment_sha256=attachment_sha256,
            attachment_size=attachment_size,
        )
    except VendorTransmissionConflict:
        raise
    except Exception as exc:
        raise VendorTransmissionUncertain({
            'error': 'The email transport may have accepted the PO, but RADAI could not persist that result.',
            'request_id': attempt['request_id'],
            'transmission_status': 'uncertain',
            'detail': 'Do not resend automatically. Reconcile the queued attempt and SMTP evidence first.',
        }) from exc
    return updated, accepted, False


@transaction.atomic
def reconcile_vendor_transmission(observed, actor, payload):
    """Resolve an uncertain queued attempt without retransmitting the order."""
    if not isinstance(payload, dict) or set(payload) != {
        'request_id', 'expected_updated_at', 'outcome', 'reason',
    }:
        raise ValidationError({
            'error': 'Reconciliation accepts request_id, expected_updated_at, outcome and reason.',
        })
    request_id = _request_id(payload.get('request_id'))
    outcome = str(payload.get('outcome') or '').strip()
    if outcome not in {'not_sent', 'delivery_uncertain'}:
        raise ValidationError({'outcome': 'Choose not_sent or delivery_uncertain.'})
    reason = str(payload.get('reason') or '').strip()
    if len(reason) < 10:
        raise ValidationError({'reason': 'Record a reconciliation reason of at least 10 characters.'})
    if len(reason) > 1000:
        raise ValidationError({'reason': 'Reconciliation reason cannot exceed 1000 characters.'})

    order = lock_purchase_order(PurchaseOrder.objects.get(pk=observed.pk))
    _require_fresh(payload.get('expected_updated_at'), order.updated_at)
    attempts = (order.contact_persons or {}).get(TRANSMISSION_KEY) or []
    attempt = next((row for row in attempts if row.get('request_id') == request_id), None)
    if not isinstance(attempt, dict) or attempt.get('status') != 'queued':
        raise VendorTransmissionConflict('Only an existing queued or uncertain transmission can be reconciled.')
    attempt = deepcopy(attempt)
    attempt.update(
        status='reconciled_not_sent' if outcome == 'not_sent' else 'delivery_uncertain',
        reconciled_at=timezone.now().isoformat(),
        reconciled_by_id=str(actor.pk),
        reconciled_by_name=actor.get_full_name() or actor.get_username(),
        reconciliation_outcome=outcome,
        reconciliation_reason=reason,
    )
    _save_attempt(order, attempt)
    order.save(update_fields=['contact_persons', 'updated_at'])
    _audit(
        order,
        actor,
        attempt,
        reconciliation_outcome=outcome,
        reconciliation_reason=reason,
    )
    return order, attempt
