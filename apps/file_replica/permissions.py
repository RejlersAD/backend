from django.apps import apps
from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import BasePermission

from apps.core.project_models import Project


def is_replica_admin(user):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'rbac_profile', None)
    return bool(profile and not profile.is_deleted and profile.status == 'active'
                and not (profile.locked_until and profile.locked_until > timezone.now())
                and profile.roles.filter(code__in=['super_admin', 'admin', 'ict_admin'], is_active=True).exists())


class ReplicaAdminPermission(BasePermission):
    message = 'File server administration requires an administrator role.'

    def has_permission(self, request, view):
        return is_replica_admin(request.user)


def visible_scopes(user):
    from .models import ReplicaScope
    from .paths import included
    scopes = ReplicaScope.objects.select_related('project', 'source')
    if is_replica_admin(user):
        return scopes
    projects = Project.objects.filter(is_deleted=False).filter(
        Q(owner=user) | Q(memberships__user=user, memberships__is_active=True),
    ).distinct()
    scopes = scopes.filter(
        access_enabled=True, project__in=projects,
        source__enabled=True,
    ).exclude(source__purpose='standard')
    visible_ids = [scope.pk for scope in scopes if included(scope.source, scope.relative_path)]
    # An administrator's explicit grant opens a managed project folder to that person.
    granted = ReplicaScope.objects.filter(grants__user=user, source__mode='managed', source__enabled=True,
                                          source__purpose='projects')
    visible_ids += list(granted.values_list('pk', flat=True))
    return ReplicaScope.objects.select_related('project', 'source').filter(pk__in=visible_ids)


# What a person may do in a RADAI-managed project folder, lowest to highest:
#   viewer      - see and download
#   contributor - also upload files (new versions included) and create folders
#   editor      - also rename, move, delete, restore and see the change history
# Administrators always have full control, including access and the setup standard.
ROLE_RANK = {'': 0, 'viewer': 1, 'contributor': 2, 'editor': 3}


def member_access():
    """Soft-coded: what project owners and members get by default (setting FILE_REPLICA_MEMBER_ACCESS)."""
    from django.conf import settings
    value = getattr(settings, 'FILE_REPLICA_MEMBER_ACCESS', 'contributor')
    return value if value in ROLE_RANK else 'viewer'


def team_access_enabled():
    """Soft-coded (setting FILE_REPLICA_TEAM_ACCESS_WITHOUT_MODULE, default on): a project's owner and active team
    members use that project's RADAI-managed folder without module-wide RBAC grants (File Storage, Project Control).
    Their folder role (member_access, folder grants) still decides what they may do there."""
    from django.conf import settings
    return bool(getattr(settings, 'FILE_REPLICA_TEAM_ACCESS_WITHOUT_MODULE', True))


def reaches_as_team_member(user, scope):
    """True when this person reaches this RADAI-managed project folder as the project's owner or an active member."""
    project = getattr(scope, 'project', None)
    return bool(team_access_enabled() and user and user.is_authenticated and user.is_active and scope is not None
                and scope.source.mode == 'managed' and scope.source.purpose == 'projects' and scope.source.enabled
                and scope.access_enabled and project is not None and not project.is_deleted
                and (project.owner_id == user.pk or project.memberships.filter(user=user, is_active=True).exists()))


def scope_role(user, scope):
    """The person's effective role on a managed project folder ('' when none)."""
    if scope.source.mode != 'managed' or not user or not user.is_authenticated:
        return ''
    if is_replica_admin(user):
        return 'admin'
    if scope.source.purpose != 'projects':
        return ''
    roles = list(scope.grants.filter(user=user).values_list('role', flat=True))
    project = scope.project
    if project and scope.access_enabled and not project.is_deleted and (
        project.owner_id == user.pk or project.memberships.filter(user=user, is_active=True).exists()
    ):
        roles.append(member_access())
    return max(roles, key=lambda role: ROLE_RANK.get(role, 0), default='')


def _at_least(user, scope, role):
    current = scope_role(user, scope)
    return current == 'admin' or ROLE_RANK.get(current, 0) >= ROLE_RANK[role]


def can_upload_scope(user, scope):
    """Upload files and create folders."""
    return _at_least(user, scope, 'contributor')


def can_edit_scope(user, scope):
    """Rename, move, delete, restore and see history: administrators everywhere, editors where granted."""
    return _at_least(user, scope, 'editor')


def visible_entries(user):
    from .models import ReplicaEntry
    from .paths import included_entries_query
    qs = ReplicaEntry.objects.select_related('scope__project', 'source', 'current_version').filter(scope__in=visible_scopes(user))
    # Apply scope reductions immediately, including already copied bytes and extracted text.
    sources = {scope.source_id: scope.source for scope in visible_scopes(user)}
    allowed = Q(pk__in=[])
    for source in sources.values():
        # Managed folders have no connector scope: their whole tree is in reach.
        allowed |= Q(source=source) & (Q() if source.mode == 'managed' else included_entries_query(source))
    return qs.filter(allowed)


def action_allowed(user, action):
    if is_replica_admin(user):
        profile = getattr(user, 'rbac_profile', None)
        if profile and profile.permission_overrides.filter(
            allowed=False, permission__module__code='project_control',
            permission__action=action, permission__is_active=True,
        ).exists():
            return False
        return True
    if not apps.is_installed('apps.rbac'):
        return True  # Minimal isolated test app registry; production includes RBAC.
    from apps.rbac.action_policy import module_action_allowed
    return module_action_allowed(user, 'project_control', action)
