"""Which enterprise projects appear in Project Files.

Only projects people created in RADAI are listed. Records that arrive from other systems (e.g. the QHSE sync)
and automatic placeholders (e.g. "Agreement project" rows made by the sales agreement flow) are left out, so
engineers see their real projects only. Both rules are soft-coded:

    FILE_REPLICA_HIDDEN_PROJECT_TAGS   project tags that mean "came from another system"  (default: qhse-sync)
    FILE_REPLICA_HIDDEN_PROJECT_FLAGS  custom_fields keys that mean "automatic placeholder" (default: agreement_setup)

An administrator can also hide any project (a test or duplicate) or show one a rule hid; that choice is kept on
the project as custom_fields['project_files_hidden'] and always wins over the rules. Nothing is deleted: a hidden
project's folder stays, and it can still be opened from its linked RAD Intelligence project.
"""
from django.conf import settings

ADMIN_FLAG = 'project_files_hidden'


def _tags():
    return tuple(getattr(settings, 'FILE_REPLICA_HIDDEN_PROJECT_TAGS', ('qhse-sync',)))


def _flags():
    return tuple(getattr(settings, 'FILE_REPLICA_HIDDEN_PROJECT_FLAGS', ('agreement_setup',)))


def _truthy(value):
    return value is True or str(value).strip().lower() in ('true', '1', 'yes')


def rule_reason(project):
    """Why the rules hide this project ('' when they don't)."""
    tags = [str(tag).lower() for tag in (project.tags or []) if isinstance(tag, str)]
    for tag in _tags():
        if tag.lower() in tags:
            return 'synced from another system' if tag.lower() != 'qhse-sync' else 'synced from QHSE'
    fields = project.custom_fields or {}
    for flag in _flags():
        if _truthy(fields.get(flag)):
            return 'automatic placeholder'
    return ''


def hidden_reason(project):
    """('' if listed) or why it is hidden: an administrator's choice wins over the rules."""
    fields = project.custom_fields or {}
    if ADMIN_FLAG in fields:
        return 'hidden by an administrator' if _truthy(fields[ADMIN_FLAG]) else ''
    return rule_reason(project)


def is_listed(project):
    return not hidden_reason(project)


def set_hidden(project, hidden):
    fields = dict(project.custom_fields or {})
    fields[ADMIN_FLAG] = bool(hidden)
    project.custom_fields = fields
    project.save(update_fields=['custom_fields', 'updated_at'])
    return hidden_reason(project)
