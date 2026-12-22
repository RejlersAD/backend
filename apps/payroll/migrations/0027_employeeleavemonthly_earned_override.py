from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payroll', '0026_alter_employeeleaverecord_branch'),
    ]

    operations = [
        migrations.AddField(
            model_name='employeeleavemonthly',
            name='earned_override',
            field=models.DecimalField(blank=True, decimal_places=4, max_digits=8, null=True),
        ),
    ]
