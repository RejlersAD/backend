"""Open exits recorded before the HR record followed them: copy their last working day once."""
from django.db import migrations

CLOSED = ('completed', 'cancelled', 'rejected')


def copy_dates(apps, schema_editor):
    Record = apps.get_model('onboarding', 'OffboardingRecord')
    Employee = apps.get_model('hr_core', 'EmployeeMaster')
    for user_id, day in Record.objects.exclude(status__in=CLOSED).filter(user__isnull=False).order_by(
            'initiated_date').values_list('user_id', 'last_working_day'):
        Employee.objects.filter(user_id=user_id).update(exit_date=day)


class Migration(migrations.Migration):
    dependencies = [('onboarding', '0016_alter_offboardingrecord_branch_and_more')]
    operations = [migrations.RunPython(copy_dates, migrations.RunPython.noop)]
