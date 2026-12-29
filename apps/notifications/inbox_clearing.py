"""Clear a person's own inbox without losing an approval that still waits for them.

Cleared notices are archived, not deleted, so one clear can be undone as a whole.
"""
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .approval_notices import awaits_decision, close_finished, finished_reason
from .models import Notification, NotificationLog

OLD_AFTER_DAYS = 30
SCOPES = ('finished', 'old', 'all')


def _sort_inbox(user, as_of, *, lock=False):
    """Split the inbox into what each scope clears, the approvals that stay, and notices to close first."""
    rows = Notification.objects.filter(recipient=user, created_at__lte=as_of).exclude(status='ARCHIVED')
    rows = rows.select_related('category', 'recipient').order_by('pk')
    if lock:
        rows = rows.select_for_update(of=('self',))
    old_before = as_of - timedelta(days=OLD_AFTER_DAYS)
    clears, waiting, outdated = {scope: [] for scope in SCOPES}, 0, set()
    for notice in rows:
        if awaits_decision(notice):
            if not finished_reason(notice):
                waiting += 1
                continue
            outdated.add(notice.pk)
        metadata = notice.metadata if isinstance(notice.metadata, dict) else {}
        clears['all'].append(notice.pk)
        if notice.created_at < old_before:
            clears['old'].append(notice.pk)
        if (notice.is_read or notice.pk in outdated
                or metadata.get('approval_obsolete') or metadata.get('record_removed')):
            clears['finished'].append(notice.pk)
    return clears, waiting, outdated


def preview(user):
    as_of = timezone.now()
    clears, waiting, _ = _sort_inbox(user, as_of)
    return {**{scope: len(ids) for scope, ids in clears.items()}, 'waiting': waiting, 'as_of': as_of}


def clear(user, scope, as_of):
    """Archive one scope. Notices that arrived after the preview (as_of) are left alone."""
    with transaction.atomic():
        clears, waiting, outdated = _sort_inbox(user, as_of, lock=True)
        ids = clears[scope]
        close_finished(Q(pk__in=outdated.intersection(ids)))
        batch, statuses = str(uuid4()), Notification.objects.filter(pk__in=ids).values_list('pk', 'status')
        NotificationLog.objects.bulk_create([
            NotificationLog(notification_id=pk, action='CLEARED',
                            details={'batch': batch, 'scope': scope, 'status': status, 'user_id': user.pk})
            for pk, status in statuses
        ])
        Notification.objects.filter(pk__in=ids).update(status='ARCHIVED', updated_at=timezone.now())
    return {'cleared': len(ids), 'waiting': waiting, 'batch': batch if ids else None}


def restore(user, batch):
    """Undo one clear: every notice still archived returns with the status it had."""
    restored = 0
    with transaction.atomic():
        logs = list(NotificationLog.objects.filter(
            notification__recipient=user, notification__status='ARCHIVED', action='CLEARED', details__batch=str(batch)))
        statuses = {}
        for log in logs:
            statuses.setdefault(log.details['status'], []).append(log.notification_id)
        for status, ids in statuses.items():
            restored += Notification.objects.filter(pk__in=ids, status='ARCHIVED').update(
                status=status, updated_at=timezone.now())
        NotificationLog.objects.bulk_create([
            NotificationLog(notification_id=log.notification_id, action='RESTORED',
                            details={'batch': str(batch), 'user_id': user.pk}) for log in logs])
    return restored
