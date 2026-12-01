"""Create the AI Budget Manager role (allocates and changes project AI budgets; no access to API keys)."""
from django.db import migrations

CODE = 'ai_budget_manager'


def create_role(apps, schema_editor):
    Role = apps.get_model('rbac', 'Role')
    if Role.objects.filter(code=CODE).exists():
        return
    Role.objects.create(
        code=CODE, name='AI Budget Manager', level=3, is_active=True, is_system_role=True,
        description='Allocates and changes the AI budget (USD) of enterprise projects and sees AI spend. '
                    'Does not see or manage API keys.')


def remove_role(apps, schema_editor):
    Role = apps.get_model('rbac', 'Role')
    Role.objects.filter(code=CODE, userrole__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('ai_budget', '0001_initial'),
        ('rbac', '0071_two_organizations'),
    ]
    operations = [migrations.RunPython(create_role, remove_role)]
