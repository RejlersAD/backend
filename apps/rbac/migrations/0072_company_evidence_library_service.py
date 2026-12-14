"""DEC-TP-003: register the Company Evidence Library service and its standard actions.

Least privilege: no role is granted the service here. Administrators assign it (and the
approve action for library approvers) in Role Management; super administrators keep their bypass.
"""
from django.db import migrations

MODULE = ('sales_company_evidence', 'Company Evidence Library',
          'Upload, approve and retire company documents reused by every technical proposal')


def register_service(apps, schema_editor):
    from apps.rbac.module_actions import ensure_module_actions

    Module = apps.get_model('rbac', 'Module')
    Permission = apps.get_model('rbac', 'Permission')
    alias = schema_editor.connection.alias
    code, name, description = MODULE
    module, _ = Module.objects.using(alias).get_or_create(code=code, defaults={
        'name': name, 'description': description, 'icon': 'LayoutGrid', 'order': 912, 'is_active': True,
    })
    ensure_module_actions(Module, Permission, using=alias, module_ids=[module.pk])


class Migration(migrations.Migration):
    dependencies = [('rbac', '0071_two_organizations')]
    operations = [migrations.RunPython(register_service, migrations.RunPython.noop)]
