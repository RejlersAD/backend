"""Approved commercial criteria: confidential company limits for opportunity analysis.

Four criteria, each versioned with the library's draft -> approved -> retired life cycle and audit
trail: accepted contract types, maximum payment period (days), maximum delay-penalty cap (%) and
maximum retention (%). No limit is built into the code: every value is entered and approved by a
user of the `sales_commercial_criteria` service. Opportunity Analysis compares the tender's terms
with the approved version; an outside term is a concern for Sales Manager review, never an
automatic NO-GO.
"""
from decimal import Decimal, InvalidOperation
import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .company_evidence import _name, _text
from .company_evidence_models import CommercialCriterion

MODULE = 'sales_commercial_criteria'
RESOURCE = 'CommercialCriterion'
CRITERIA = dict(CommercialCriterion.CRITERION_CHOICES)
# The unit of each numeric limit and the largest value it can take.
NUMERIC = {'payment_period': ('days', Decimal('365')), 'delay_penalty_cap': ('%', Decimal('100')),
           'retention': ('%', Decimal('100'))}
MAX_VALUE = 100
MAX_VALUES = 20
MAX_BASIS = 1000
MAX_REASON = 500
FIELDS = {'criterion', 'accepted_values', 'limit_value', 'basis'}


def _related():
    return CommercialCriterion.objects.select_related('created_by', 'approved_by', 'retired_by')


def limit_text(criterion, limit_value, accepted_values):
    if criterion == 'contract_type':
        return ', '.join(accepted_values or [])
    if limit_value is None:
        return ''
    unit = NUMERIC[criterion][0]
    number = f'{limit_value.normalize():f}'
    return f'{number} days' if unit == 'days' else f'{number}%'


def serialize(row):
    return {
        'id': str(row.pk), 'criterion': row.criterion, 'criterion_label': CRITERIA.get(row.criterion, row.criterion),
        'version': row.version, 'accepted_values': list(row.accepted_values or []),
        'limit_value': str(row.limit_value.normalize()) if row.limit_value is not None else None,
        'limit_text': limit_text(row.criterion, row.limit_value, row.accepted_values),
        'basis': row.basis, 'status': row.status,
        'created_by': _name(row.created_by), 'created_at': row.created_at.isoformat(),
        'approved_by': _name(row.approved_by),
        'approved_at': row.approved_at.isoformat() if row.approved_at else None,
        'retired_by': _name(row.retired_by),
        'retired_at': row.retired_at.isoformat() if row.retired_at else None,
        'retire_reason': row.retire_reason,
    }


def _audit(actor, action, row, changes=None):
    from apps.rbac.utils import create_audit_log

    create_audit_log(actor, action, RESOURCE, resource_id=row.pk,
                     resource_repr=f'{CRITERIA.get(row.criterion, row.criterion)} v{row.version}'[:255],
                     changes=changes or {}, metadata={'register': 'commercial_criteria', 'criterion': row.criterion})


def list_criteria(include_retired=False):
    rows = _related()
    if not include_retired:
        rows = rows.exclude(status='retired')
    return [serialize(row) for row in rows]


def get_criterion(criterion_id):
    try:
        return _related().get(pk=uuid.UUID(str(criterion_id)))
    except (ValueError, CommercialCriterion.DoesNotExist):
        raise ValidationError({'criterion': 'This commercial criterion is unavailable.'}) from None


def _values(value):
    items = value.splitlines() if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)):
        raise ValidationError({'accepted_values': 'Give the accepted contract types as a list.'})
    result = []
    for item in items:
        text = ' '.join(str(item or '').split())
        if not text:
            continue
        if len(text) > MAX_VALUE:
            raise ValidationError({'accepted_values': f'Keep each contract type to at most {MAX_VALUE} characters.'})
        if text.casefold() not in {row.casefold() for row in result}:
            result.append(text)
    if not result or len(result) > MAX_VALUES:
        raise ValidationError({'accepted_values': f'Give between 1 and {MAX_VALUES} accepted contract types.'})
    return result


def _limit(criterion, value):
    unit, highest = NUMERIC[criterion]
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValidationError({'limit_value': 'Enter the limit as a number.'}) from None
    if not number.is_finite() or number < 0 or number > highest:
        raise ValidationError({'limit_value': f'Enter a limit between 0 and {highest} {unit}.'})
    if unit == 'days' and number != number.to_integral_value():
        raise ValidationError({'limit_value': 'Enter the payment period in whole days.'})
    return number.quantize(Decimal('0.01'))


def _apply(row, payload):
    changes = {}
    if 'accepted_values' in payload or 'limit_value' in payload or row._state.adding:
        if row.criterion == 'contract_type':
            row.accepted_values, row.limit_value = _values(payload.get('accepted_values', row.accepted_values)), None
            changes['accepted_values'] = row.accepted_values
        else:
            if payload.get('limit_value', row.limit_value) in (None, ''):
                raise ValidationError({'limit_value': 'Enter the approved limit.'})
            row.limit_value, row.accepted_values = _limit(row.criterion, payload.get('limit_value', row.limit_value)), []
            changes['limit_value'] = str(row.limit_value)
    if 'basis' in payload or row._state.adding:
        changes['basis'] = row.basis = _text(payload.get('basis', row.basis), 'basis', MAX_BASIS)
    return changes


def create_criterion(actor, payload):
    """A draft: the first version of a criterion, or the next version of an approved one."""
    if not isinstance(payload, dict) or set(payload) - FIELDS:
        raise ValidationError({'detail': 'Give the criterion, its limit and the basis for it.'})
    criterion = payload.get('criterion')
    if criterion not in CRITERIA:
        raise ValidationError({'criterion': 'Choose a commercial criterion.'})
    with transaction.atomic():
        versions = list(CommercialCriterion.objects.select_for_update().filter(criterion=criterion))
        row = CommercialCriterion(criterion=criterion, created_by=actor,
                                  version=max((item.version for item in versions), default=0) + 1)
        changes = _apply(row, payload)
        try:
            with transaction.atomic():
                row.save()
        except IntegrityError:
            raise ValidationError({'criterion': 'This criterion already has a draft. Approve or delete it first.'}) from None
        _audit(actor, 'create', row, {'version': row.version, **changes})
    return serialize(get_criterion(row.pk))


def _locked(criterion_id):
    return CommercialCriterion.objects.select_for_update().filter(pk=get_criterion(criterion_id).pk).first()


def update_draft(actor, criterion_id, payload):
    if not isinstance(payload, dict) or not payload or set(payload) - (FIELDS - {'criterion'}):
        raise ValidationError({'detail': 'Change the limit or the basis.'})
    with transaction.atomic():
        row = _locked(criterion_id)
        if row.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be changed. Add a new version instead.'})
        changes = _apply(row, payload)
        row.save()
        _audit(actor, 'update', row, changes)
    return serialize(get_criterion(row.pk))


def approve(actor, criterion_id):
    """Approve a draft; the previously approved version of the criterion is retired."""
    with transaction.atomic():
        target = get_criterion(criterion_id)
        versions = {row.pk: row for row in CommercialCriterion.objects.select_for_update().filter(
            criterion=target.criterion)}
        row = versions[target.pk]
        if row.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be approved.'})
        now = timezone.now()
        for previous in versions.values():
            if previous.status == 'approved':
                previous.status, previous.retired_by, previous.retired_at = 'retired', actor, now
                previous.retire_reason = f'Superseded by version {row.version}'
                previous.save(update_fields=['status', 'retired_by', 'retired_at', 'retire_reason', 'updated_at'])
                _audit(actor, 'update', previous, {'status': 'retired', 'superseded_by': row.version})
        row.status, row.approved_by, row.approved_at = 'approved', actor, now
        row.save(update_fields=['status', 'approved_by', 'approved_at', 'updated_at'])
        _audit(actor, 'update', row, {'status': 'approved'})
    return serialize(get_criterion(row.pk))


def retire(actor, criterion_id, payload):
    reason = _text((payload or {}).get('reason'), 'reason', MAX_REASON)
    with transaction.atomic():
        row = _locked(criterion_id)
        if row.status != 'approved':
            raise ValidationError({'detail': 'Only an approved criterion can be retired. Delete a draft instead.'})
        row.status, row.retired_by, row.retired_at, row.retire_reason = 'retired', actor, timezone.now(), reason
        row.save(update_fields=['status', 'retired_by', 'retired_at', 'retire_reason', 'updated_at'])
        _audit(actor, 'update', row, {'status': 'retired', 'reason': reason})
    return serialize(get_criterion(row.pk))


def delete_draft(actor, criterion_id):
    with transaction.atomic():
        row = _locked(criterion_id)
        if row.status != 'draft':
            raise ValidationError({'detail': 'Only a draft can be deleted. Retire an approved criterion instead.'})
        _audit(actor, 'delete', row, {'status': 'deleted'})
        row.delete()


def approved_criteria():
    """{criterion: approved row} for the commercial comparison."""
    return {row.criterion: row for row in _related().filter(status='approved')}
