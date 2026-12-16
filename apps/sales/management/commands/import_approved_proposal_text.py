"""Queue the import of a bid team's approved draft as a proposal's approved text (local use).

    python manage.py import_approved_proposal_text <opportunity code> <approved.docx> \
        --reason "..." [--actor-email ...]

The import runs as a reviewer edit of the latest version (no AI, no tender access): the draft is
split per tender section, stored as reviewable text on the new version and rendered in the Rejlers
submission layout. The acting user needs write access to the proposal.
"""
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Import a bid team's approved draft as the proposal's approved text."

    def add_arguments(self, parser):
        parser.add_argument('deal_code')
        parser.add_argument('path')
        parser.add_argument('--reason', required=True)
        parser.add_argument('--actor-email', default='')

    def handle(self, deal_code, path, reason, actor_email, **options):
        from apps.sales import proposal_engine_service as service
        from apps.sales.models import Deal, ProposalBuildJob, Quote

        quote = Quote.objects.filter(deal=Deal.objects.filter(deal_code=deal_code).first()).first()
        if quote is None:
            raise CommandError(f'No proposal for {deal_code}.')
        if actor_email:
            actor = get_user_model().objects.filter(email__iexact=actor_email).first()
        else:   # the user who last generated this proposal
            job = ProposalBuildJob.objects.filter(quote=quote).order_by('-created_at').first()
            actor = job.requested_by if job else None
        if actor is None:
            raise CommandError('No acting user.')
        latest = quote.technical_proposal_versions.order_by('-version').first()
        if latest is None:
            raise CommandError('Generate the proposal first.')
        data = Path(path).read_bytes()
        job, created = service.request_approved_reference(
            actor, quote.pk, {'expected_version': latest.version, 'reason': reason}, data, Path(path).name)
        self.stdout.write(f"job {job['id']} {job['status']} ({'queued' if created else 'existing'})")
        for row in job['summary'].get('import_report') or []:
            self.stdout.write('  ' + ' | '.join(str(value) for value in row))
