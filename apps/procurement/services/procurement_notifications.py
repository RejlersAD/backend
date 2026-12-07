"""Informational Procurement lifecycle notifications."""

from django.contrib.auth import get_user_model
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q


def _active_user(identifier=None, email=None):
    User = get_user_model()
    query = Q()
    if email:
        query |= Q(email__iexact=str(email).strip())
    if identifier:
        try:
            query |= Q(pk=identifier)
        except (TypeError, ValueError):
            pass
    if not query:
        return None
    try:
        user = User.objects.select_related('rbac_profile').get(query, is_active=True)
    except (ObjectDoesNotExist, MultipleObjectsReturned, ValueError, TypeError):
        return None
    try:
        profile = user.rbac_profile
    except ObjectDoesNotExist:
        profile = None
    if profile and (profile.status != 'active' or profile.is_deleted):
        return None
    return user


def _unique_users(candidates):
    result = {}
    for user in candidates:
        if user and getattr(user, 'pk', None):
            result[str(user.pk)] = user
    return list(result.values())


def requisition_participants(pr, *, include_workflow=False):
    users = [getattr(pr, 'issued_by', None), getattr(pr, 'requested_by', None)]
    if include_workflow:
        for stage in pr.approval_workflow_config if isinstance(pr.approval_workflow_config, list) else []:
            if not isinstance(stage, dict):
                continue
            users.append(_active_user(
                stage.get('user_id') or stage.get('approver_id'),
                stage.get('user_email') or stage.get('approver_email') or stage.get('email'),
            ))
    return _unique_users(users)


def purchase_order_participants(order, *, include_approvers=False):
    users = [getattr(order, 'created_by', None)]
    contacts = getattr(order, 'contact_persons', None)
    contacts = contacts if isinstance(contacts, dict) else {}
    buyer_rows = list(contacts.get('buyer_references') or [])
    if getattr(order, 'buyer_reference_email', ''):
        buyer_rows.append({'email': order.buyer_reference_email, 'user_id': contacts.get('buyer_reference_user_id')})
    if include_approvers:
        approval_log = getattr(order, 'approval_log', None)
        buyer_rows.extend(approval_log if isinstance(approval_log, list) else [])
    for row in buyer_rows:
        if isinstance(row, dict):
            users.append(_active_user(
                row.get('user_id') or row.get('approver_id'),
                row.get('email') or row.get('user_email') or row.get('approver_email'),
            ))
    return _unique_users(users)


def _send_informational(
    *, recipient, sender, title, message, action_url, metadata, priority='NORMAL',
    send_email=False,
):
    from apps.notifications.models import Notification
    from apps.notifications.services import NotificationService

    if Notification.objects.filter(
        recipient=recipient,
        metadata__procurement_event_key=metadata['procurement_event_key'],
    ).exists():
        return None
    return NotificationService.create_notification(
        recipient=recipient,
        sender=sender,
        title=title,
        message=message,
        category='PROCUREMENT',
        priority=priority,
        action_url=action_url,
        action_label='Open Procurement Record',
        send_email=send_email,
        metadata={**metadata, 'requires_action': False},
    )


def notify_requisition_outcome(pr, event, actor, *, status=None, reason='', include_workflow=False):
    participants = requisition_participants(pr, include_workflow=include_workflow)
    if not participants:
        return
    approved_at = getattr(pr, 'approved_at', None)
    updated_at = getattr(pr, 'updated_at', None)
    event_at = str(
        approved_at.isoformat()
        if event == 'approved' and approved_at
        else updated_at.isoformat() if updated_at else ''
    )
    event_key = f'pr:{pr.pk}:{event}:{event_at}'
    labels = {
        'approved': ('Purchase Recommendation approved', 'was fully approved'),
        'rejected': ('Purchase Recommendation rejected', 'was rejected'),
        'cancelled': ('Purchase Recommendation cancelled', 'was cancelled'),
    }
    title, outcome = labels[event]
    current_status = status or pr.status
    action_url = f'/procurement/requisitions/{pr.pk}'

    def dispatch():
        from apps.procurement.models import PurchaseRequisition

        current = PurchaseRequisition.objects.filter(pk=pr.pk).first()
        if current is None or str(current.status) != str(current_status):
            return
        for recipient in participants:
            _send_informational(
                recipient=recipient,
                sender=actor,
                title=f'{title}: {pr.pr_number}',
                message=(
                    f'Purchase Recommendation {pr.pr_number} {outcome} by '
                    f'{getattr(actor, "get_full_name", lambda: "")() or getattr(actor, "email", "RADAI")}.'
                    + (f' Reason: {reason}' if reason else '')
                ),
                action_url=action_url,
                metadata={
                    'event_type': f'pr_{event}',
                    'entity_type': 'purchase_recommendation',
                    'entity_id': str(pr.pk),
                    'pr_id': str(pr.pk),
                    'request_number': pr.pr_number,
                    'responsible_user_id': str(actor.pk),
                    'current_status': current_status,
                    'reason': reason,
                    'procurement_event_key': event_key,
                },
                priority='HIGH' if event in {'rejected', 'cancelled'} else 'NORMAL',
                send_email=True,
            )

    transaction.on_commit(dispatch, robust=True)


def notify_purchase_order_outcome(order, event, actor, *, status=None, reason=''):
    participants = purchase_order_participants(order, include_approvers=event != 'completed')
    if not participants:
        return
    event_at = (
        next((
            str(entry.get('decided_at') or entry.get('approved_at'))
            for entry in reversed(getattr(order, 'approval_log', None) or [])
            if isinstance(entry, dict) and entry.get('decided_at') and event in {'approved', 'rejected'}
        ), None)
        or str(getattr(order, 'updated_at', None).isoformat() if getattr(order, 'updated_at', None) else '')
    )
    event_key = f'po:{order.pk}:{event}:{event_at}'
    labels = {
        'approved': ('Purchase Order approved', 'was fully approved'),
        'rejected': ('Purchase Order rejected', 'was rejected'),
        'completed': ('Purchase Order completed', 'was completed'),
        'transmission_failed': ('Purchase Order transmission failed', 'could not be transmitted to the vendor'),
    }
    title, outcome = labels[event]
    current_status = status or order.status

    def dispatch():
        from apps.procurement.models import PurchaseOrder

        current = PurchaseOrder.objects.filter(pk=order.pk).first()
        if current is None:
            return
        for recipient in participants:
            _send_informational(
                recipient=recipient,
                sender=actor,
                title=f'{title}: {order.po_number}',
                message=(
                    f'Purchase Order {order.po_number} {outcome}.'
                    + (f' Reason: {reason}' if reason else '')
                ),
                action_url=f'/procurement/orders/{order.pk}',
                metadata={
                    'event_type': f'po_{event}',
                    'entity_type': 'purchase_order',
                    'entity_id': str(order.pk),
                    'po_id': str(order.pk),
                    'request_number': order.po_number,
                    'responsible_user_id': str(actor.pk),
                    'current_status': current_status,
                    'reason': reason,
                    'procurement_event_key': event_key,
                },
                priority='HIGH' if event in {'rejected', 'transmission_failed'} else 'NORMAL',
                send_email=True,
            )

    transaction.on_commit(dispatch, robust=True)


def notify_receipt_event(receipt, event, actor, *, reason=''):
    receipt = receipt
    order = receipt.purchase_order
    participants = purchase_order_participants(order, include_approvers=False)
    if receipt.received_by_id:
        participants = _unique_users([*participants, receipt.received_by])
    last = (receipt.workflow_history or [{}])[-1]
    event_at = str(last.get('at') or receipt.updated_at.isoformat())
    event_key = f'receipt:{receipt.pk}:{event}:{event_at}'
    label = {
        'recorded': 'Goods receipt recorded',
        'accepted': 'Goods receipt accepted',
        'rejected': 'Goods receipt rejected',
        'delivery_confirmed': 'Delivery confirmed',
    }[event]

    def dispatch():
        for recipient in participants:
            _send_informational(
                recipient=recipient,
                sender=actor,
                title=f'{label}: {receipt.receipt_number}',
                message=(
                    f'{label} for Purchase Order {order.po_number}. Status: {receipt.status}.'
                    + (f' Reason: {reason}' if reason else '')
                ),
                action_url=f'/procurement/orders/{order.pk}',
                metadata={
                    'event_type': f'receipt_{event}',
                    'entity_type': 'purchase_order',
                    'entity_id': str(order.pk),
                    'po_id': str(order.pk),
                    'receipt_id': str(receipt.pk),
                    'request_number': receipt.receipt_number,
                    'responsible_user_id': str(actor.pk),
                    'current_status': receipt.status,
                    'reason': reason,
                    'procurement_event_key': event_key,
                },
                priority='HIGH' if event == 'rejected' else 'NORMAL',
                send_email=True,
            )

    transaction.on_commit(dispatch, robust=True)
