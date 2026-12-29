"""Close approval notices once the request behind them is decided, cancelled, reassigned or deleted.

The inbox list and the unread count are plain reads of the saved notices (see
NotificationActionSerializer), so a finished request must update the notices themselves.
Whether a notice is finished is decided only by approval_assignment_issue, the same rule
used before every delivery. Information notices are never closed.
"""
import logging

from django.apps import apps
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.utils import timezone

from .delivery import (
    _is_actionable_notice, _is_legacy_leave_assignment, approval_assignment_issue, procurement_notification_target,
)

logger = logging.getLogger(__name__)

# These mean "cannot be checked", not "finished", so the notice is left alone.
UNVERIFIED = {'approval_context_invalid', 'approval_context_unsupported'}


def awaits_decision(notification):
    """Whether this notice still asks its recipient for a decision, from saved data only."""
    metadata = notification.metadata or {}
    if not isinstance(metadata, dict) or metadata.get('approval_obsolete') or metadata.get('requires_action') is False:
        return False
    return bool(_is_actionable_notice(notification, metadata) or _is_legacy_leave_assignment(notification, metadata))


def finished_reason(notification):
    """The reason an open notice no longer needs a decision, or '' while it does."""
    if not awaits_decision(notification):
        return ''
    reason = approval_assignment_issue(notification)
    return '' if reason in UNVERIFIED else reason


def _close(notification, reason):
    from .models import NotificationLog

    notification.metadata = {**notification.metadata, 'requires_action': False, 'approval_obsolete': True}
    notification.action_label = 'View Request'
    fields = ['metadata', 'action_label', 'updated_at']
    if not notification.is_read:
        notification.is_read, notification.read_at = True, timezone.now()
        fields += ['is_read', 'read_at']
        if notification.status != 'ARCHIVED':
            notification.status = 'READ'
            fields.append('status')
    notification.save(update_fields=fields)
    NotificationLog.objects.create(notification=notification, action='approval_closed', details={'reason': reason})


def close_finished(query, *, removed=False):
    """Close every matching notice that is finished, for all recipients. Returns how many were closed."""
    from .models import Notification

    closed, recipients = 0, set()
    with transaction.atomic():
        for notification in Notification.objects.select_for_update(of=('self',)).select_related(
                'category', 'recipient').filter(query).order_by('pk'):
            reason = 'record_removed' if removed and awaits_decision(notification) else finished_reason(notification)
            if removed and not notification.metadata.get('record_removed'):
                # Nothing is left to open, so information notices lose their link too.
                notification.metadata = {**notification.metadata, 'record_removed': True}
                if not reason:
                    notification.save(update_fields=['metadata', 'updated_at'])
            if reason:
                _close(notification, reason)
                closed += 1
                recipients.add(notification.recipient_id)
    for recipient_id in recipients:
        cache.delete(f'notification_unread_count_{recipient_id}')
    return closed


def _procurement(kind, id_key, entity_type):
    def query(record):
        from .models import Notification
        rows = Notification.objects.filter(
            Q(**{f'metadata__{id_key}': str(record.pk)})
            | Q(metadata__entity_type=entity_type, metadata__entity_id=str(record.pk)))
        # An order notice may also name its requisition; only the notice's own record counts.
        return Q(pk__in=[row.pk for row in rows if procurement_notification_target(row.metadata) == (kind, str(record.pk))])
    return query


def _workflow_tasks(instance):
    return Q(metadata__workflow_task_id__in=[str(pk) for pk in instance.tasks.values_list('pk', flat=True)])


def _either_type(key, pk):
    return Q(**{f'metadata__{key}': pk}) | Q(**{f'metadata__{key}': str(pk)})


# Model -> (notices about that record, whether its page is gone once the record is deleted).
SOURCES = {
    'procurement.PurchaseRequisition': (_procurement('pr', 'pr_id', 'purchase_recommendation'), True),
    'procurement.PurchaseOrder': (_procurement('po', 'po_id', 'purchase_order'), True),
    'payroll.LeaveRequest': (lambda row: Q(metadata__leave_request_id=str(row.pk)), True),
    'hr_core.HRWorkflowInstance': (_workflow_tasks, False),
    'hr_core.HRWorkflowTask': (lambda row: Q(metadata__workflow_task_id=str(row.pk)), False),
    'onboarding.OffboardingRecord': (lambda row: _either_type('offboarding_id', row.pk), True),
    'onboarding.ExitApproval': (lambda row: _either_type('offboarding_id', row.offboarding_record_id), False),
    'core.AIWorkspaceMember': (lambda row: _either_type('invitation_id', row.pk) & Q(metadata__type='ai_project_invitation'), True),
    'core.Enquiry': (lambda row: _either_type('enquiry_id', row.pk), True),
}


def _schedule(record, build, *, removed=False):
    # A deleted record loses its key after the signal; the query is built while it still has one.
    query = build(record) if removed else None

    def run():
        try:
            close_finished(query if removed else build(record), removed=removed)
        except Exception:  # the decision itself is already saved and must not appear to fail
            logger.exception('Approval notices could not be refreshed for %s', record._meta.label)

    transaction.on_commit(run, robust=True)


def connect():
    for label, (build, page_gone) in SOURCES.items():
        if not apps.is_installed(f"apps.{label.split('.')[0]}"):
            continue
        model = apps.get_model(label)

        def saved(sender, instance, created=False, raw=False, build=build, **kwargs):
            if not created and not raw:  # a new record has no earlier notices
                _schedule(instance, build)

        def deleted(sender, instance, build=build, page_gone=page_gone, **kwargs):
            if page_gone:
                _schedule(instance, build, removed=True)

        post_save.connect(saved, sender=model, weak=False, dispatch_uid=f'close-approval-notices-saved-{label}')
        post_delete.connect(deleted, sender=model, weak=False, dispatch_uid=f'close-approval-notices-deleted-{label}')
