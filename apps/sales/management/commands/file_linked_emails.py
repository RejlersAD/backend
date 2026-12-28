"""Retry filing for linked emails that are not filed yet (failed or waiting for a person).

Safe to repeat: files already stored in the opportunity (same SHA-256) are skipped.
"""

from django.core.management.base import BaseCommand

from apps.sales.email_filing import EVENT, file_intake
from apps.sales.models import OpportunityAuditEvent, SalesEmailIntake


class Command(BaseCommand):
    help = 'File linked emails and their attachments that are not yet in the opportunity folders.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=50)
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, limit, dry_run, **options):
        done = set(OpportunityAuditEvent.objects.filter(
            event_type=EVENT, data__state='complete',
        ).values_list('data__source_email_intake_id', flat=True))
        pending = [
            intake for intake in SalesEmailIntake.objects.filter(
                status='converted', opportunity__isnull=False, opportunity__is_deleted=False,
            ).order_by('received_at').only('pk', 'subject')
            if str(intake.pk) not in done
        ][:max(0, limit)]
        for intake in pending:
            if dry_run:
                self.stdout.write(f'would file {intake.pk}')
                continue
            results = file_intake(intake.pk, method='retry')
            state = 'not filed' if results is None else f'{len(results)} file(s)'
            self.stdout.write(f'{intake.pk}: {state}')
        self.stdout.write(f'{len(pending)} email(s) checked.')
