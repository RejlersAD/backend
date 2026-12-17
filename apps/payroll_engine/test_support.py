"""Test helpers: give synthetic users the RBAC grants real payroll users have.

The payroll-engine test URLs run behind the production module/action guard,
so a test user needs an active RBAC profile and, unless superuser, a role
that holds the payroll module and the actions under test.
"""
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.module_actions import ensure_module_actions


def payroll_module():
    module, _ = Module.objects.get_or_create(code='payroll', defaults={'name': 'Payroll', 'is_active': True})
    ensure_module_actions(Module, Permission, module_ids=[module.pk])
    return module


def active_profile(user, organization_code='PAYROLL-TEST'):
    organization, _ = Organization.objects.get_or_create(code=organization_code, defaults={'name': 'Payroll test org'})
    profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'status': 'active', 'organization': organization})
    return profile


def grant_payroll(user, role_code, actions=('read',), level=3):
    """Active profile + a role holding the payroll module and ``actions``."""
    module = payroll_module()
    role, _ = Role.objects.update_or_create(code=role_code, defaults={'name': role_code.replace('_', ' ').title(),
                                                                      'level': level, 'is_active': True})
    RoleModule.objects.get_or_create(role=role, module=module)
    for permission in module.permissions.filter(action__in=list(actions), is_active=True):
        RolePermission.objects.get_or_create(role=role, permission=permission)
    UserRole.objects.get_or_create(user_profile=active_profile(user), role=role)
    return role
