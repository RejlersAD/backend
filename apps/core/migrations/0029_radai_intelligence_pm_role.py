"""RADAI Intelligence: one role for Project Managers, and nobody else by default.

- Creates the "RADAI Intelligence - Project Manager" role (code radai_intelligence_pm, Manager level) with every
  RADAI Intelligence action plus Project Control read (needed to link an AI project to its enterprise project and
  open its register).
- Removes the RADAI Intelligence module from every other role. Super Administrators keep full access because they
  bypass module checks. Everyone else reaches a project only through that project: its team in Project Control,
  or an invitation from the project's owner or Project Manager.

Reversing grants the module back to every active role, as migration 0028 did.
"""
from django.db import migrations

MODULE = 'radai_intelligence'
ROLE = {
    'code': 'radai_intelligence_pm',
    'name': 'RADAI Intelligence - Project Manager',
    'level': 3,
    'description': ('RADAI Intelligence for Project Management and Engineering deliverables: general chat, new AI '
                    'projects, linking them to the enterprise project, running deliverables and adding or removing '
                    'people per project. No user, role, policy, AI key or budget administration.'),
}
# Module -> actions the role gets. None means every action.
GRANTS = {MODULE: None, 'project_control': ('read',)}
KEEP = ('super_admin', ROLE['code'])


def apply(apps, schema_editor):
    from apps.rbac.module_actions import ensure_module_actions
    db = schema_editor.connection.alias
    Module = apps.get_model('rbac', 'Module')
    Permission = apps.get_model('rbac', 'Permission')
    Role = apps.get_model('rbac', 'Role')
    RoleModule = apps.get_model('rbac', 'RoleModule')
    RolePermission = apps.get_model('rbac', 'RolePermission')

    modules = {m.code: m for m in Module.objects.using(db).filter(code__in=GRANTS)}
    ensure_module_actions(Module, Permission, using=db, module_ids=[m.pk for m in modules.values()])
    role, _ = Role.objects.using(db).get_or_create(code=ROLE['code'], defaults={
        'name': ROLE['name'], 'level': ROLE['level'], 'description': ROLE['description'],
        'is_active': True, 'is_system_role': False,
    })
    for code, module in modules.items():
        RoleModule.objects.using(db).get_or_create(role=role, module=module)
        permissions = Permission.objects.using(db).filter(module=module, is_active=True)
        if GRANTS[code] is not None:
            permissions = permissions.filter(action__in=GRANTS[code])
        for permission in permissions:
            RolePermission.objects.using(db).get_or_create(role=role, permission=permission)

    if MODULE in modules:
        others = Role.objects.using(db).exclude(code__in=KEEP)
        RoleModule.objects.using(db).filter(module=modules[MODULE], role__in=others).delete()
        RolePermission.objects.using(db).filter(permission__module=modules[MODULE], role__in=others).delete()


def revert(apps, schema_editor):
    db = schema_editor.connection.alias
    Module = apps.get_model('rbac', 'Module')
    Role = apps.get_model('rbac', 'Role')
    RoleModule = apps.get_model('rbac', 'RoleModule')
    module = Module.objects.using(db).filter(code=MODULE).first()
    if module:
        granted = set(RoleModule.objects.using(db).filter(module=module).values_list('role_id', flat=True))
        RoleModule.objects.using(db).bulk_create([
            RoleModule(role=role, module=module) for role in Role.objects.using(db).filter(is_active=True)
            if role.pk not in granted
        ])
    Role.objects.using(db).filter(code=ROLE['code']).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0028_radai_intelligence_rbac_module'),
        ('rbac', '0071_two_organizations'),
    ]

    operations = [migrations.RunPython(apply, revert)]
