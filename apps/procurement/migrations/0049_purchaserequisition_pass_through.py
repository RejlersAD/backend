from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('procurement', '0048_purchase_order_receiving_basis')]

    operations = [
        migrations.AddField(
            model_name='purchaserequisition', name='pass_through',
            field=models.BooleanField(
                default=False,
                help_text='Pass Through (PT) requisition. Shown as a PT marker beside the PR number; the stored number is unchanged.',
            ),
        ),
    ]
