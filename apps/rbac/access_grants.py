"""View access given to one person when their access request is approved.

Access needs a role that holds the module, so each module gets its own view-only role and
only the requester is added to it. Shared roles such as Viewer are never changed here.
"""
from django.core.cache import cache
from django.db import transaction
from rest_framework import status

from .hr_access_review import is_super_admin
from .models import Permission, Role, RoleModule, RolePermission, UserRole
from .rbac_config import SENSITIVE_MODULE_CODES


def _role_code(module):
    return f'module_access_{module.pk.hex}'


def access_grant_problem(actor, module):
    """Why this module may not be granted by request: (http status, message), or None."""
    if module.code in SENSITIVE_MODULE_CODES and not is_super_admin(actor):
        return status.HTTP_403_FORBIDDEN, f'Only a Super Administrator can give access to {module.name}.'
    if not module.is_active:
        return status.HTTP_409_CONFLICT, f'{module.name} is switched off, so access cannot be given.'
    if Role.objects.filter(code=_role_code(module), is_active=False).exists():
        return status.HTTP_409_CONFLICT, f'The view role for {module.name} is switched off. Switch it on first.'
    return None


@transaction.atomic
def grant_view_access(profile, module, *, granted_by):
    role, _ = Role.objects.get_or_create(code=_role_code(module), defaults={
        'name': f'Viewer access: {module.name}'[:100],
        'description': f'View-only access to {module.name}, given through approved access requests.',
        'level': 6,
        'auto_sync_enabled': False,
    })
    RoleModule.objects.get_or_create(role=role, module=module, defaults={'granted_by': granted_by})
    for permission in Permission.objects.filter(module=module, action='read', is_active=True):
        RolePermission.objects.get_or_create(role=role, permission=permission, defaults={'granted_by': granted_by})
    # An earlier assignment may have expired; this approval makes it effective again.
    UserRole.objects.update_or_create(user_profile=profile, role=role, defaults={
        'assigned_by': granted_by, 'effective_from': None, 'expires_at': None,
    })
    transaction.on_commit(lambda: cache.delete(f'user_modules_{profile.pk}'))
    return role
