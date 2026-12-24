"""One-time tidy-up of approval notices whose request was finished before notices were closed automatically."""
from collections import Counter

from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.notifications.approval_notices import close_finished, finished_reason
from apps.notifications.models import Notification


class Command(BaseCommand):
    help = 'List approval notices that still look open but are finished. Changes nothing without --apply.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Close the listed notices.')

    def handle(self, *args, **options):
        reasons, unread, found = Counter(), 0, []
        for notice in Notification.objects.select_related('category', 'recipient').order_by('pk').iterator():
            reason = finished_reason(notice)
            if reason:
                found.append(notice.pk)
                reasons[reason] += 1
                unread += not notice.is_read
        self.stdout.write(f'Finished approval notices that still look open: {len(found)} ({unread} unread)')
        for reason, count in reasons.most_common():
            self.stdout.write(f'  {reason}: {count}')
        if options['apply']:
            self.stdout.write(f'Closed: {close_finished(Q(pk__in=found))}')
        else:
            self.stdout.write('Dry run: nothing was changed. Add --apply to close them.')
