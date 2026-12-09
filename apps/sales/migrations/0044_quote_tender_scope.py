# DEC-TP-002: persisted tender scope per proposal.

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0043_opportunity_subfolders'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='QuoteTenderScope',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('version', models.PositiveIntegerField()),
                ('scope_hash', models.CharField(max_length=64)),
                ('source_snapshot', models.CharField(blank=True, max_length=64)),
                ('source_keys', models.JSONField(default=list)),
                ('content', models.JSONField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('build_job', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='sales.proposalbuildjob')),
                ('created_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='tender_scopes_created', to=settings.AUTH_USER_MODEL)),
                ('proposal_version', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='sales.quotetechnicalproposalversion')),
                ('quote', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='tender_scopes', to='sales.quote')),
            ],
            options={
                'ordering': ['-version'],
            },
        ),
        migrations.AddConstraint(
            model_name='quotetenderscope',
            constraint=models.UniqueConstraint(fields=('quote', 'version'), name='sales_tender_scope_version_uq'),
        ),
        migrations.AddConstraint(
            model_name='quotetenderscope',
            constraint=models.UniqueConstraint(fields=('quote', 'scope_hash'), name='sales_tender_scope_hash_uq'),
        ),
    ]
