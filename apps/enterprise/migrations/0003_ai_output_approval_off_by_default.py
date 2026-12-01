from django.db import migrations, models


class Migration(migrations.Migration):
    """Every security posture item is off until an organization switches it on.

    Only the default for new policies changes; saved policies keep their value. No SQL (Django keeps
    BooleanField defaults in Python).
    """

    dependencies = [
        ('enterprise', '0002_organizationpolicy_allow_web_search'),
    ]

    operations = [
        migrations.AlterField(
            model_name='organizationpolicy',
            name='ai_outputs_require_approval',
            field=models.BooleanField(default=False, help_text='AI findings stay draft until a named engineer approves them. Off by default.'),
        ),
    ]
