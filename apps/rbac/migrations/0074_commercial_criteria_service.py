"""Register the Commercial Criteria service and its standard actions.

Approved commercial limits (contract types, payment period, delay-penalty cap, retention) are
confidential and kept apart from the Company Evidence Library service. Least privilege: no role is
granted the service here. Administrators assign it in Role Management; super administrators keep
their bypass.
"""
from django.db import migrations

MODULE = ('sales_commercial_criteria', 'Commercial Criteria',
          'Create, review, approve and retire the approved commercial limits used in opportunity analysis')


def register_service(apps, schema_editor):
    from apps.rbac.module_actions import ensure_module_actions

    Module = apps.get_model('rbac', 'Module')
    Permission = apps.get_model('rbac', 'Permission')
    alias = schema_editor.connection.alias
    code, name, description = MODULE
    module, _ = Module.objects.using(alias).get_or_create(code=code, defaults={
        'name': name, 'description': description, 'icon': 'LayoutGrid', 'order': 913, 'is_active': True,
    })
    ensure_module_actions(Module, Permission, using=alias, module_ids=[module.pk])


class Migration(migrations.Migration):
    dependencies = [('rbac', '0073_radai_training_completion')]
    operations = [migrations.RunPython(register_service, migrations.RunPython.noop)]
