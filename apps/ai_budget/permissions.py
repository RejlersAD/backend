"""Who may do what with AI budgets and project API keys.

- Platform administrators (superuser, or the super_admin / admin / ict_admin roles): everything.
- AI Budget Managers (role code BUDGET_MANAGER_ROLE): allocate and change project budgets, see spend.
- Project owners and active members: see their project's budget and what is left.
- Project-dedicated API keys: administrators only (keys stay an administrator matter).
"""
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

ADMIN_ROLES = ('super_admin', 'admin', 'ict_admin')
BUDGET_MANAGER_ROLE = 'ai_budget_manager'


def _active_roles(user):
    if not user or not user.is_authenticated or not user.is_active:
        return set()
    profile = getattr(user, 'rbac_profile', None)
    if not profile or getattr(profile, 'is_deleted', False) or getattr(profile, 'status', 'active') != 'active':
        return set()
    if getattr(profile, 'locked_until', None) and profile.locked_until > timezone.now():
        return set()
    return set(profile.roles.filter(is_active=True).values_list('code', flat=True))


def is_platform_admin(user):
    if user and user.is_authenticated and user.is_active and user.is_superuser:
        return True
    return bool(_active_roles(user) & set(ADMIN_ROLES))


def can_manage_budgets(user):
    return is_platform_admin(user) or BUDGET_MANAGER_ROLE in _active_roles(user)


def require_budget_manager(user):
    if not can_manage_budgets(user):
        raise PermissionDenied('Only administrators and AI budget managers can change AI budgets.')


def can_view_project_budget(user, project):
    if can_manage_budgets(user):
        return True
    if not project or project.is_deleted:
        return False
    return project.owner_id == user.pk or project.memberships.filter(user=user, is_active=True).exists()
