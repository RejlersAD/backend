"""Reopen rejected purchase orders without carrying decisions into a new review."""

from copy import deepcopy
import json
from uuid import uuid4

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.fields import empty

from apps.rbac.action_policy import request_action_allowed
from apps.rbac.utils import create_audit_log
from .approval_eligibility import MODULE_PO, eligible_stage_assignee
from .employee_display import employee_display_name
from .purchase_order_approvals import _entry_level, _resolve_entry_user, notify_assigned_approvers
from .purchase_order_concurrency import check_purchase_order_precondition
from .purchase_order_content import (
    APPROVAL_ROUNDS, COMMERCIAL_FIELDS, approval_rounds, is_requisition_approval_history,
    purchase_order_content_fingerprint, revision_in_progress, vendor_issue,
)
from .purchase_order_lifecycle import lock_purchase_order


REJECTED = {'rejected', 'not_approved', 'declined'}
ASSIGNMENT_FIELDS = (
    'stage', 'business_position', 'user_id', 'approver', 'approver_email', 'user_email',
)


def _rejected_rows(order):
    return [
        row for row in (order.approval_log or [])
        if isinstance(row, dict) and not is_requisition_approval_history(row)
        and str(row.get('status') or '').strip().lower() in REJECTED
    ]


def _reopenable(order):
    return order.status == 'draft' and not revision_in_progress(order) and bool(_rejected_rows(order))


def _authorized(request):
    actor = getattr(request, 'user', None)
    return bool(
        actor and actor.is_authenticated and actor.is_active
        and request_action_allowed(request, MODULE_PO, 'update')
    )


def can_reopen(order, request):
    return _reopenable(order) and request is not None and _authorized(request)


def _locked(observed, request, expected_updated_at):
    if not _authorized(request):
        raise PermissionDenied('Purchase Order update permission is required to resubmit this order.')
    if expected_updated_at is empty:
        raise ValidationError({'expected_updated_at': 'Reload the purchase order before continuing.'})
    order = lock_purchase_order(observed)
    check_purchase_order_precondition(order, expected_updated_at)
    return order


def _audit(order, request, command, round_number):
    create_audit_log(
        user=request.user, action='update', resource_type='PurchaseOrder',
        resource_id=str(order.pk), resource_repr=order.po_number,
        metadata={'command': command, 'approval_round': round_number},
    )


@transaction.atomic
def reopen_purchase_order(observed, request, expected_updated_at=empty):
    order = _locked(observed, request, expected_updated_at)
    if not _reopenable(order):
        raise ValidationError({'error': 'Only a rejected draft purchase order can be reopened for editing.'})
    if order.contact_persons and not isinstance(order.contact_persons, dict):
        raise ValidationError({'error': 'The purchase order contact details need review before reopening it.'})

    workflow = []
    for index, row in enumerate(order.approval_log):
        if not isinstance(row, dict):
            raise ValidationError({'error': 'Review the invalid approval route before reopening this order.'})
        if is_requisition_approval_history(row):
            workflow.append(deepcopy(row))
            continue
        if row.get('external') or row.get('evidence_document_id'):
            raise ValidationError({
                'error': 'This order has approvals recorded from a signed document. Create a revised purchase order instead.',
            })
        stage = {key: deepcopy(row[key]) for key in ASSIGNMENT_FIELDS if key in row}
        # A new assignment ID also makes the approver's alert a new one.
        stage.update(level=_entry_level(row, index), status='Pending', assignment_id=str(uuid4()))
        workflow.append(stage)

    rejected = _rejected_rows(order)[0]
    rounds = list(approval_rounds(order))
    contacts = dict(order.contact_persons or {})
    contacts.pop(APPROVAL_ROUNDS, None)
    snapshot = {field: getattr(order, field, None) for field in COMMERCIAL_FIELDS if field != 'contact_persons'}
    snapshot['contact_persons'] = {key: value for key, value in contacts.items() if not str(key).startswith('_')}
    rounds.append({
        'round': len(rounds) + 1,
        'rejection_reason': str(rejected.get('comments') or ''),
        'reopened_at': timezone.now().isoformat(),
        'reopened_by_id': str(request.user.pk),
        'reopened_by_name': employee_display_name(request.user),
        'approval_log': deepcopy(order.approval_log),
        'content_fingerprint': purchase_order_content_fingerprint(order),
        'snapshot': json.loads(json.dumps(snapshot, cls=DjangoJSONEncoder)),
        'resubmitted_at': None,
    })
    contacts[APPROVAL_ROUNDS] = rounds
    order.contact_persons = contacts
    order.approval_log = workflow
    order.approved_by = None
    order.approved_by_name = ''
    order.approved_by_title = ''
    order.approved_date = None
    order.approved_at = None
    order.approval_signature = ''
    order.approval_stamp = ''
    order.save(update_fields=[
        'contact_persons', 'approval_log', 'approved_by', 'approved_by_name', 'approved_by_title',
        'approved_date', 'approved_at', 'approval_signature', 'approval_stamp', 'updated_at',
    ])
    _audit(order, request, 'reopen_rejected_purchase_order', len(rounds))
    return order


@transaction.atomic
def resubmit_purchase_order(observed, request, expected_updated_at=empty):
    order = _locked(observed, request, expected_updated_at)
    if order.status != 'draft' or not revision_in_progress(order):
        raise ValidationError({'error': 'Only a reopened purchase order can be sent for approval again.'})
    issue = vendor_issue(order.vendor)
    if issue:
        raise ValidationError({'error': issue})
    stages = [row for row in (order.approval_log or []) if not is_requisition_approval_history(row)]
    if not stages:
        raise ValidationError({'error': 'Select an approver before sending this purchase order for approval.'})
    for stage in stages:
        # Drafts may hold anyone; sending to someone who cannot approve would
        # leave the order waiting with no explanation.
        recipient = _resolve_entry_user(dict(stage))
        if recipient is None or not eligible_stage_assignee(recipient, stage, MODULE_PO):
            raise ValidationError({'error': (
                f"{stage.get('approver') or 'The selected approver'} cannot approve "
                f"{stage.get('stage') or 'this stage'}. Check their HR job title and Purchase Order "
                'approval access, or select another approver.'
            )})
    contacts = dict(order.contact_persons)
    rounds = deepcopy(approval_rounds(order))
    rounds[-1].update(
        resubmitted_at=timezone.now().isoformat(),
        resubmitted_by_id=str(request.user.pk),
        resubmitted_by_name=employee_display_name(request.user),
    )
    contacts[APPROVAL_ROUNDS] = rounds
    order.contact_persons = contacts
    order.save(update_fields=['contact_persons', 'updated_at'])
    _audit(order, request, 'resubmit_purchase_order', len(rounds))
    transaction.on_commit(lambda: notify_assigned_approvers(order), robust=True)
    return order
