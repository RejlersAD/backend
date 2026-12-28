from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0051_bid_kickoff_registers'),
    ]

    operations = [
        migrations.AddField(
            model_name='deal',
            name='previous_opportunity',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='retenders', to='sales.deal',
            ),
        ),
    ]
