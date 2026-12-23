"""Capability Register: approved statements of what Rejlers delivers, and how.

Each entry names a capability, how it is delivered (in-house, with a partner, subcontract only or
not offered) and its basis: an approved Company Evidence Library document and/or a written reason.
Entries follow the library's draft -> approved -> retired life cycle and audit trail. Opportunity
Analysis reads approved, in-date entries to classify tender requirements; a person still confirms
them, and the bid recommendation never changes automatically.
"""
import uuid

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .company_evidence import _date, _name, _text, validity
from .company_evidence_models import CompanyCapability, CompanyEvidenceDocument

RESOURCE = 'CompanyCapability'
MAX_NAME = 200
MAX_TERM = 100
MAX_TERMS = 20
MAX_BASIS = 1000
MAX_REASON = 500
DELIVERY = dict(CompanyCapability.DELIVERY_CHOICES)
NEEDS_PARTNER = {'partner', 'subcontract_only'}
FIELDS = {'name', 'terms', 'delivery', 'partner_name', 'source_document', 'basis', 'valid_until'}


def _related():
    return CompanyCapability.objects.select_related('created_by', 'approved_by', 'retired_by', 'source_document')


def _current_document(document):
    """The approved, in-date version of the basis document's series, or None."""
    if document is None:
        return None
    if document.status == 'approved':
        current = document
    else:
        current = CompanyEvidenceDocument.objects.filter(series=document.series, status='approved').first()
    if current is None or validity(current) == 'expired':
        return None
    return current


def serialize(capability):
    document = capability.source_document
    current = _current_document(document)
    return {
        'id': str(capability.pk), 'name': capability.name, 'terms': list(capability.terms or []),
        'delivery': capability.delivery, 'delivery_label': DELIVERY.get(capability.delivery, capability.delivery),
        'partner_name': capability.partner_name,
        'source_document': {'id': str(document.pk), 'title': document.title, 'version': document.version,
                            'status': document.status} if document else None,
        'basis': capability.basis,
        # False when the basis document was retired or expired and no written reason remains.
        'basis_valid': bool(capability.basis or current),
        'valid_until': capability.valid_until.isoformat() if capability.valid_until else None,
        'status': capability.status,
        'created_by': _name(capability.created_by), 'created_at': capability.created_at.isoformat(),
        'approved_by': _name(capability.approved_by),
        'approved_at': capability.approved_at.isoformat() if capability.approved_at else None,
        'retired_by': _name(capability.retired_by),
        'retired_at': capability.retired_at.isoformat() if capability.retired_at else None,
        'retire_reason': capability.retire_reason,
    }


def _audit(actor, action, capability, changes=None):
    from apps.rbac.utils import create_audit_log

    create_audit_log(actor, action, RESOURCE, resource_id=capability.pk,
                     resource_repr=f'{capability.name} ({capability.delivery})'[:255],
                     changes=changes or {}, metadata={'register': 'company_capability'})


def list_capabilities(include_retired=False):
    rows = _related()
    if not include_retired:
        rows = rows.exclude(status='retired')
    return [serialize(row) for row in rows]


def get_capability(capability_id):
    try:
        return _related().get(pk=uuid.UUID(str(capability_id)))
    except (ValueError, CompanyCapability.DoesNotExist):
        raise ValidationError({'capability': 'This capability is unavailable.'}) from None


def _terms(value):
    if value in (None, ''):
        return []
    items = value.splitlines() if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise ValidationError({'terms': 'Give other wordings as a list.'})
    result = []
    for item in items:
        text = ' '.join(str(item or '').split())
        if not text:
            continue
        if len(text) > MAX_TERM:
            raise ValidationError({'terms': f'Keep each wording to at most {MAX_TERM} characters.'})
        if text.casefold() not in {row.casefold() for row in result}:
            result.append(text)
    if len(result) > MAX_TERMS:
        raise ValidationError({'terms': f'Give at most {MAX_TERMS} other wordings.'})
    return result


def _document(value):
    if value in (None, ''):
        return None
    try:
        document = CompanyEvidenceDocument.objects.get(pk=uuid.UUID(str(value)))
    except (ValueError, CompanyEvidenceDocument.DoesNotExist):
        raise ValidationError({'source_document': 'This library document is unavailable.'}) from None
    if document.status != 'approved':
        raise ValidationError({'source_document': 'Choose an approved library document as the basis.'})
    return document


def _apply(capability, payload):
    """Validate and set the editable fields present in `payload`; returns the audit changes."""
    changes = {}
    if 'name' in payload:
        changes['name'] = capability.name = _text(payload['name'], 'name', MAX_NAME)
    if 'terms' in payload:
        changes['terms'] = capability.terms = _terms(payload['terms'])
    if 'delivery' in payload:
        if payload['delivery'] not in DELIVERY:
            raise ValidationError({'delivery': 'Choose how Rejlers delivers this capability.'})
        changes['delivery'] = capability.delivery = payload['delivery']
    if 'partner_name' in payload:
        changes['partner_name'] = capability.partner_name = _text(
            payload['partner_name'], 'partner_name', MAX_NAME, required=False)
    if 'source_document' in payload:
        capability.source_document = _document(payload['source_document'])
        changes['source_document'] = str(capability.source_document.pk) if capability.source_document else None
    if 'basis' in payload:
        changes['basis'] = capability.basis = _text(payload['basis'], 'basis', MAX_BASIS, required=False)
    if 'valid_until' in payload:
        capability.valid_until = _date(payload['valid_until'], 'valid_until')
        changes['valid_until'] = capability.valid_until.isoformat() if capability.valid_until else None
    if capability.delivery in NEEDS_PARTNER and not capability.partner_name:
        raise ValidationError({'partner_name': 'Name the partner or subcontractor.'})
    if capability.delivery not in NEEDS_PARTNER and capability.partner_name:
        changes['partner_name'] = capability.partner_name = ''
    if not capability.source_document_id and not capability.basis:
        raise ValidationError({'basis': 'Choose an approved library document or write the reason for this entry.'})
    return changes


def _check_name(capability):
    clash = CompanyCapability.objects.exclude(pk=capability.pk).exclude(status='retired').filter(
        name__iexact=capability.name).first()
    if clash:
        raise ValidationError({'name': f'"{clash.name}" is already in the register ({clash.status}).'})


def create_capability(actor, payload):
    if not isinstance(payload, dict) or set(payload) - FIELDS:
        raise ValidationError({'detail': 'Give the capability, delivery, partner, basis and validity.'})
    capability = CompanyCapability(created_by=actor)
    with transaction.atomic():
        changes = _apply(capability, {'name': payload.get('name'), 'delivery': payload.get('delivery'), **payload})
        _check_name(capability)
        capability.save()
        _audit(actor, 'create', capability, changes)
    return serialize(get_capability(capability.pk))


def _locked(capability_id):
    return CompanyCapability.objects.select_for_update().filter(pk=get_capability(capability_id).pk).first()


def update_draft(actor, capability_id, payload):
    if not isinstance(payload, dict) or not payload or set(payload) - FIELDS:
        raise ValidationError({'detail': 'Change the capability, delivery, partner, basis or validity.'})
    with transaction.atomic():
        capability = _locked(capability_id)
        if capability.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be changed. Retire it and add a new entry instead.'})
        changes = _apply(capability, payload)
        _check_name(capability)
        capability.save()
        _audit(actor, 'update', capability, changes)
    return serialize(get_capability(capability.pk))


def approve(actor, capability_id):
    today = timezone.localdate()
    with transaction.atomic():
        capability = _locked(capability_id)
        if capability.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be approved.'})
        if capability.valid_until and capability.valid_until < today:
            raise ValidationError({'valid_until': 'This entry has already expired. Change the validity date first.'})
        if not capability.basis and _current_document(capability.source_document) is None:
            raise ValidationError({'basis': 'The basis document is retired or expired. Choose another or write the reason.'})
        _check_name(capability)
        capability.status, capability.approved_by, capability.approved_at = 'approved', actor, timezone.now()
        capability.save(update_fields=['status', 'approved_by', 'approved_at', 'updated_at'])
        _audit(actor, 'update', capability, {'status': 'approved'})
    return serialize(get_capability(capability.pk))


def retire(actor, capability_id, payload):
    reason = _text((payload or {}).get('reason'), 'reason', MAX_REASON)
    with transaction.atomic():
        capability = _locked(capability_id)
        if capability.status != 'approved':
            raise ValidationError({'detail': 'Only an approved entry can be retired. Delete a draft instead.'})
        capability.status, capability.retired_by, capability.retired_at = 'retired', actor, timezone.now()
        capability.retire_reason = reason
        capability.save(update_fields=['status', 'retired_by', 'retired_at', 'retire_reason', 'updated_at'])
        _audit(actor, 'update', capability, {'status': 'retired', 'reason': reason})
    return serialize(get_capability(capability.pk))


def delete_draft(actor, capability_id):
    with transaction.atomic():
        capability = _locked(capability_id)
        if capability.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be deleted. Retire an approved entry instead.'})
        _audit(actor, 'delete', capability, {'status': 'deleted'})
        capability.delete()


# --- Opportunity Analysis --------------------------------------------------------------------

def active_capabilities(today=None):
    """Approved, in-date entries whose basis still holds, for requirement classification."""
    today = today or timezone.localdate()
    result = []
    for capability in _related().filter(status='approved'):
        if capability.valid_until and capability.valid_until < today:
            continue
        current = _current_document(capability.source_document)
        if not capability.basis and current is None:
            continue
        result.append({
            'id': str(capability.pk), 'name': capability.name, 'terms': list(capability.terms or []),
            'delivery': capability.delivery, 'partner_name': capability.partner_name,
            'basis': capability.basis,
            'source_document': {'id': str(current.pk), 'title': current.title,
                                'version': current.version} if current else None,
            'approved_by': _name(capability.approved_by),
            'approved_at': capability.approved_at.isoformat() if capability.approved_at else None,
            'valid_until': capability.valid_until.isoformat() if capability.valid_until else None,
        })
    return result


def register_signature():
    rows = CompanyCapability.objects.filter(status='approved').order_by('pk').values_list('pk', 'updated_at')
    return [[str(value) for value in row] for row in rows]
