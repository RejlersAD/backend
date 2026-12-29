"""
Notification Signals - Auto-create notifications for events
QHSE and User modules actively monitored
Uses soft-coded conditional registration to prevent errors when apps are disabled
"""
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.contrib.auth import get_user_model
from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Concat
from .models import Notification
from .services import NotificationService, send_web_push_notification
import logging

logger = logging.getLogger(__name__)
User = get_user_model()


@receiver(post_save, sender=Notification)
def queue_browser_push(sender, instance, created, **kwargs):
    """Fan out every newly delivered in-app notification to opted-in browsers."""
    if not created or instance.status != 'SENT' or not instance.send_in_app:
        return
    if not getattr(settings, 'WEB_PUSH_VAPID_PRIVATE_KEY', ''):
        return

    def enqueue():
        try:
            send_web_push_notification.delay(instance.id)
        except Exception as error:
            logger.warning('Unable to queue web push for notification %s: %s', instance.id, error)

    transaction.on_commit(enqueue)


def is_app_installed(app_label):
    """Check if a Django app is installed and available"""
    return apps.is_installed(app_label)


def _get_users_by_role(role_name):
    """Smart helper to get users by role"""
    try:
        return User.objects.filter(role=role_name, is_active=True)
    except:
        try:
            return User.objects.filter(
                roles__name__icontains=role_name,
                is_active=True
            ).distinct()
        except:
            return User.objects.none()


def _get_users_by_role(role_name):
    """Smart helper to get users by role"""
    try:
        return User.objects.filter(role=role_name, is_active=True)
    except:
        try:
            return User.objects.filter(
                roles__name__icontains=role_name,
                is_active=True
            ).distinct()
        except:
            return User.objects.none()


# ✅ SMART SIGNAL REGISTRATION - Only register if QHSE app is installed
if is_app_installed('apps.qhse'):
    @receiver(post_save, sender='qhse.QHSESpotCheckRegister')
    def notify_qhse_spot_check_created(sender, instance, created, **kwargs):
        """Auto-notify when new spot check is created"""
        if created:
            try:
                observation_type = getattr(instance, 'observation_type', None) or getattr(instance, 'category', None)
                if observation_type in ['CAR', 'NCR', 'MAJOR']:
                    qhse_users = _get_users_by_role('qhse')
                    for user in qhse_users:
                        NotificationService.create_notification(
                            recipient=user,
                            template_key='QHSE_SPOT_CHECK_CREATED',
                            project_no=instance.project_no,
                            observation_type=observation_type,
                            action_url=f'/qhse/general/spotcheck'
                        )
                        logger.info(f"[AUTO-NOTIFY] QHSE spot check notification sent to {user.username}")
            except Exception as e:
                logger.error(f"[AUTO-NOTIFY] QHSE spot check notification failed: {e}")


    def _audit_recipient(auditor):
        """The auditor is typed text: return the one active user it names, never a guess."""
        text = ' '.join((auditor or '').split())
        if not text:
            return None
        matches = list(User.objects.filter(is_active=True).annotate(
            typed_name=Concat('first_name', Value(' '), 'last_name'),
        ).filter(Q(email__iexact=text) | Q(username__iexact=text) | Q(typed_name__iexact=text))[:2])
        return matches[0] if len(matches) == 1 else None

    def _send_audit_notice(audit):
        try:
            recipient = _audit_recipient(audit.auditor)
            if recipient is None:
                logger.warning('[AUTO-NOTIFY] QHSE audit %s: auditor does not match exactly one active user', audit.pk)
                return
            project_no = audit.project.project_no
            sent = NotificationService.create_notification(
                recipient=recipient,
                title=f"New Audit Assigned: {project_no}",
                message=f"You have been assigned to audit {project_no}. Audit date: {audit.audit_date}",
                category='QHSE',
                priority='HIGH',
                send_email=True,
                action_url='/qhse/general/quality',
            )
            if sent is None:
                logger.error('[AUTO-NOTIFY] QHSE audit %s: notification was not created', audit.pk)
        except Exception as e:
            logger.error(f"[AUTO-NOTIFY] QHSE audit notification failed: {e}")

    @receiver(post_save, sender='qhse.QHSEAudit')
    def notify_qhse_audit_events(sender, instance, created, **kwargs):
        """Tell the auditor once the new audit is saved; a failed notice never stops the save."""
        if created:
            transaction.on_commit(lambda: _send_audit_notice(instance), robust=True)
    
    logger.info("[SIGNALS] ✅ QHSE signal handlers registered")
else:
    logger.info("[SIGNALS] ⚠️ QHSE app not installed - skipping QHSE signal handlers")


@receiver(post_save, sender=User)
def notify_user_created(sender, instance, created, **kwargs):
    """Auto-notify when new user is created"""
    if created:
        try:
            NotificationService.create_notification(
                recipient=instance,
                title="Welcome to RAD AI Platform!",
                message=f"Your account has been created successfully. Please update your profile and change your default password.",
                category_name='USER',
                priority='NORMAL',
                send_email=True,
                action_url='/profile/settings'
            )
            
            for admin in User.objects.filter(is_staff=True, is_active=True).exclude(id=instance.id):
                NotificationService.create_notification(
                    recipient=admin,
                    title=f"New User Registered: {instance.username}",
                    message=f"User {instance.get_full_name() or instance.username} has been registered.",
                    category_name='ADMIN',
                    priority='LOW',
                    action_url=f'/admin/users/{instance.id}'
                )
            logger.info(f"[AUTO-NOTIFY] User creation notifications sent for {instance.username}")
        except Exception as e:
            logger.error(f"[AUTO-NOTIFY] User notification failed: {e}")
