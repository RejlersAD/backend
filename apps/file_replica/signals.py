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
    if created and _enabled() and not kwargs.get('raw'):
        _schedule(instance.pk, getattr(instance, 'owner_id', None))


def ai_workspace_saved(sender, instance, created, **kwargs):
    project_id = getattr(instance, 'enterprise_project_id', None)
    if project_id and _enabled() and not kwargs.get('raw'):
        _schedule(project_id, getattr(instance, 'owner_id', None))


def connect():
    post_save.connect(project_created, sender='core.Project', dispatch_uid='file_replica_project_setup')
    post_save.connect(ai_workspace_saved, sender='core.AIWorkspace', dispatch_uid='file_replica_ai_workspace_setup')
