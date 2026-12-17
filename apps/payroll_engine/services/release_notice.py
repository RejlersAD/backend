"""Tell employees in RADAI that their payslip is ready. No email, and no amounts in the notice.

Off unless PAYROLL_RELEASE_NOTICE is set, on every machine.
"""
import logging

from django.contrib.auth import get_user_model
from django.db import transaction

from ..config import release_notice_enabled
from .excel_export import _period_label

logger = logging.getLogger(__name__)


def send_release_notice(run) -> int:
    """Number of people notified. A failure here never undoes or blocks the release."""
    if not release_notice_enabled():
        return 0
    try:
        with transaction.atomic():
            return _send(run)
    except Exception:
        logger.exception('Payslip release notice failed')
        return 0


def _send(run) -> int:
    from apps.notifications.models import Notification, NotificationCategory
    told = Notification.objects.filter(metadata__payroll_release=run.cycle_code).values('recipient_id')
    users = get_user_model().objects.filter(
        pk__in=run.payslips.exclude(employee__user=None).values('employee__user_id'), is_active=True).exclude(pk__in=told)
    category = NotificationCategory.objects.filter(name='SYSTEM').first()
    count = 0
    for user in users:
        Notification.objects.create(
            recipient=user, category=category, title='Your payslip is ready',
            message=f'Your payslip for {_period_label(run)} is available in your profile.',
            action_url='/profile?tab=payroll', action_label='View payslip', send_in_app=True, status='SENT',
            metadata={'payroll_release': run.cycle_code})
        count += 1
    return count
