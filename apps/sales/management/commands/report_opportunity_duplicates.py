"""Read-only list of existing opportunities that look like the same tender.

Sales reviews the list and closes a real duplicate with the normal close
command (outcome "cancelled", reason "Duplicate of Q-xxxxxx"). Nothing is
changed, merged or deleted here, and VF numbers are never reused.
"""

from collections import defaultdict
from difflib import SequenceMatcher

from django.core.management.base import BaseCommand

from apps.sales.models import Deal
from apps.sales.opportunity_duplicates import (
    CLOSED_STAGES, NAME_SIMILARITY, MIN_NAME_LENGTH, normalize_name, normalize_reference,
)


class Command(BaseCommand):
    help = 'List existing opportunities that may be duplicates (read-only).'

    def add_arguments(self, parser):
        parser.add_argument('--names', action='store_true',
                            help='Also list open opportunities of one client with near-identical names.')

    def handle(self, *args, **options):
        rows = list(Deal.objects.filter(is_deleted=False).select_related('client').only(
            'deal_code', 'deal_name', 'client_reference', 'stage', 'client__company_name', 'created_at',
        ).order_by('created_at'))

        by_reference = defaultdict(list)
        for deal in rows:
            reference = normalize_reference(deal.client_reference)
            if reference:
                by_reference[(deal.client_id, reference)].append(deal)
        groups = [deals for deals in by_reference.values() if len(deals) > 1]
        self.stdout.write(f'Same client and tender reference: {len(groups)} group(s)')
        for deals in groups:
            self._group(deals)

        if options['names']:
            by_client = defaultdict(list)
            for deal in rows:
                if deal.stage not in CLOSED_STAGES and len(normalize_name(deal.deal_name)) >= MIN_NAME_LENGTH:
                    by_client[deal.client_id].append(deal)
            pairs = []
            for deals in by_client.values():
                for index, first in enumerate(deals):
                    for second in deals[index + 1:]:
                        ratio = SequenceMatcher(None, normalize_name(first.deal_name),
                                                normalize_name(second.deal_name)).ratio()
                        if ratio >= NAME_SIMILARITY:
                            pairs.append([first, second])
            self.stdout.write(f'\nOpen, same client, near-identical name: {len(pairs)} pair(s)')
            for deals in pairs:
                self._group(deals)

    def _group(self, deals):
        self.stdout.write(f'- {deals[0].client.company_name}')
        for deal in deals:
            self.stdout.write(f'    {deal.deal_code}  [{deal.stage}]  {deal.client_reference or "-"}  {deal.deal_name}')
