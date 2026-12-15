"""Automatic project folder setup.

A new enterprise project, and a RAD Intelligence project linked to one, gets its folder built from the
Project Setup Standard once the creating transaction commits. Setup only adds what is missing, so a
second trigger (e.g. linking an AI project later) is harmless. A failure is recorded on the folder
(setup_status='failed') and in its change history; it never blocks creating the project.
"""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_save

logger = logging.getLogger(__name__)


def _enabled():
    return getattr(settings, 'FILE_REPLICA_AUTO_SETUP', True)


def _schedule(project_id, actor_id=None):
    def run():
        from apps.core.project_models import Project
        from . import managed
        try:
            project = Project.objects.filter(pk=project_id, is_deleted=False).select_related('owner').first()
            if not project or managed.project_scope(project) and managed.project_scope(project).setup_status == 'completed':
                return
            actor = None
            if actor_id:
                from django.contrib.auth import get_user_model
                actor = get_user_model().objects.filter(pk=actor_id).first()
            result = managed.setup_project(project, actor or project.owner)
            logger.info('Project %s file setup: %s', project_id, result.get('status'))
        except Exception:  # noqa: BLE001 - recorded on the scope by setup_project; never break the caller
            logger.exception('Automatic file setup failed for project %s', project_id)
    transaction.on_commit(run)


def project_created(sender, instance, created, **kwargs):
    # Records synced from other systems (e.g. QHSE) and automatic placeholders get no folder of their own;
    # linking one to a RAD Intelligence project, or an administrator's setup, still builds it.
    from .listing import rule_reason
    if created and _enabled() and not kwargs.get('raw') and not rule_reason(instance):
        _schedule(instance.pk, getattr(instance, 'owner_id', None))


def ai_workspace_saved(sender, instance, created, **kwargs):
    project_id = getattr(instance, 'enterprise_project_id', None)
    if project_id and _enabled() and not kwargs.get('raw'):
        _schedule(project_id, getattr(instance, 'owner_id', None))


# Project file activity -> the organization-wide audit log (rbac.AuditLog), so Teams & Governance > Audit log
# shows document work next to chat and project changes. The folder's own History keeps the full detail.
AUDIT_ACTIONS = {
    'upload': 'file_upload', 'new_version': 'file_upload', 'delete': 'file_delete',
    'grant': 'permission_grant', 'revoke': 'permission_revoke', 'create_folder': 'create',
    'setup': 'create', 'setup_failed': 'create', 'job': 'create',
}
AUDIT_DETAIL_KEYS = ('kind', 'job', 'role', 'email', 'from', 'to', 'knowledge_document', 'version', 'error')


def change_recorded(sender, instance, created, **kwargs):
    if not created or not getattr(settings, 'FILE_REPLICA_AUDIT_TO_ORG_LOG', True):
        return
    try:
        from apps.rbac.models import AuditLog
        scope = instance.scope
        detail = instance.detail if isinstance(instance.detail, dict) else {}
        AuditLog.objects.create(
            user=instance.actor, user_email=getattr(instance.actor, 'email', '') or '',
            action=AUDIT_ACTIONS.get(instance.action, 'update'),
            resource_type='ProjectFile' if instance.entry_id else 'ProjectFolder',
            resource_id=instance.entry_id, resource_repr=(instance.path or '')[-255:],
            success=instance.action != 'setup_failed',
            metadata={'project_files_action': instance.action, 'scope_id': str(scope.pk),
                      'project_id': scope.project_id, **{k: detail[k] for k in AUDIT_DETAIL_KEYS if k in detail}},
        )
    except Exception:  # noqa: BLE001 - the audit copy must never undo the file operation
        logger.exception('Could not copy project file change %s to the audit log', instance.pk)


def connect():
    post_save.connect(change_recorded, sender='file_replica.ReplicaChange', dispatch_uid='file_replica_org_audit')
    post_save.connect(project_created, sender='core.Project', dispatch_uid='file_replica_project_setup')
    post_save.connect(ai_workspace_saved, sender='core.AIWorkspace', dispatch_uid='file_replica_ai_workspace_setup')
