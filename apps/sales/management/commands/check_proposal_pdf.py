"""Run the technical proposal PDF acceptance check (proposal_engine.acceptance).

    python manage.py check_proposal_pdf --pdf proposal.pdf [--expect expect.json]
    python manage.py check_proposal_pdf --quote Q-102142 --actor 931 [--proposal-version 28] [--pdf local.pdf]

With --quote, the expectations (packages, governing overall duration, signatory, client) come from
the stored version, and the stored PDF is read through the normal access check for --actor unless
--pdf names a local copy. Exit status 1 when a rule fails.
"""
import json
import shutil
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Acceptance check of a generated technical proposal PDF.'

    def add_arguments(self, parser):
        parser.add_argument('--pdf', help='A generated proposal PDF')
        parser.add_argument('--expect', help='JSON expectations (packages, overall_duration, signatory, client)')
        parser.add_argument('--quote', help='Proposal number (e.g. Q-102142): expectations from its stored version')
        parser.add_argument('--proposal-version', type=int, help='Version number (default: the latest)')
        parser.add_argument('--actor', help='User id or e-mail used to read the stored PDF')
        parser.add_argument('--json', action='store_true', help='Print the result as JSON')

    def handle(self, *args, **options):
        from proposal_engine.acceptance import check_pdf, format_report

        expect = json.loads(Path(options['expect']).read_text(encoding='utf-8')) if options['expect'] else {}
        pdf = options['pdf']
        workdir = None
        if options['quote']:
            version = self._version(options['quote'], options['proposal_version'])
            from apps.sales.proposal_engine_service import acceptance_expectations

            expect = {**acceptance_expectations(version.content), **expect}
            if not pdf:
                workdir = tempfile.mkdtemp(prefix='proposal_acceptance_')
                pdf = self._download(version, options['actor'], Path(workdir))
        if not pdf:
            raise CommandError('Give --pdf, or --quote with --actor.')
        try:
            result = check_pdf(pdf, expect)
        finally:
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)
        self.stdout.write(json.dumps(result, indent=2) if options['json'] else format_report(result))
        if not result['passed']:
            raise SystemExit(1)

    def _version(self, quote_ref, number):
        from apps.sales.models import Deal

        deal = Deal.objects.filter(deal_code=quote_ref).first()
        if deal is None:
            raise CommandError(f'No opportunity {quote_ref}.')
        from apps.sales.proposal_workspace_models import QuoteTechnicalProposalVersion

        versions = QuoteTechnicalProposalVersion.objects.filter(quote__deal=deal).order_by('-version')
        version = versions.filter(version=number).first() if number else versions.first()
        if version is None:
            raise CommandError(f'{quote_ref} has no technical proposal version {number or ""}'.strip() + '.')
        return version

    def _download(self, version, actor, directory):
        from apps.sales.models import OpportunityWorkspaceUpload
        from apps.sales.private_attachments import download_private_file

        if not actor:
            raise CommandError('--actor is required to read the stored PDF (or give --pdf).')
        users = get_user_model().objects
        user = users.filter(pk=actor).first() if str(actor).isdigit() else users.filter(email__iexact=actor).first()
        if user is None:
            raise CommandError(f'No user {actor}.')
        deliverable = (version.content.get('build_meta') or {}).get('deliverable') or {}
        if not deliverable.get('file_id'):
            raise CommandError('The version has no stored PDF.')
        upload = OpportunityWorkspaceUpload.objects.get(pk=deliverable['file_id'].removeprefix('radai-'))
        handle, _ = download_private_file(version.quote.deal, user, upload.folder_key, deliverable['file_id'])
        target = directory / 'proposal.pdf'
        with handle, open(target, 'wb') as out:
            shutil.copyfileobj(handle, out)
        return str(target)
