"""Remediate historical raw session keys in activity UserSession rows (V-01).

Before Workstream A, UserSession.session_key held the raw Django session key
(a reusable login cookie) and the sessions API returned it to other users.
New rows store a one-way fingerprint. This command deals with the history:

1. identify  UserSession rows whose key is not a fingerprint (raw credentials);
2. invalidate the matching Django sessions — by default ALL sessions, because
   every active session was exposed — so a captured key no longer logs in;
3. transform each raw key irreversibly into ``revoked:<fingerprint>`` and mark
   the row inactive; user, IP, user agent and timestamps (audit history) stay;
4. verify   that no raw key remains and no exposed key is a live session.

Dry run by default. Prints counts only — never keys. Run in a maintenance
window: every user (administrators included) must sign in again.

    python manage.py remediate_session_credentials            # report only
    python manage.py remediate_session_credentials --apply    # invalidate + transform
    python manage.py remediate_session_credentials --apply --invalidate exposed
"""
import re

from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.activity.models import UserSession
from apps.activity.tracker import session_fingerprint

FINGERPRINT = re.compile(r'[0-9a-f]{64}')
REVOKED_PREFIX = 'revoked:'
BATCH = 500


def is_raw(key):
    return bool(key) and not FINGERPRINT.fullmatch(key) and not key.startswith(REVOKED_PREFIX)


def _chunks(items, size=BATCH):
    for start in range(0, len(items), size):
        yield items[start:start + size]


class Command(BaseCommand):
    help = 'Invalidate and irreversibly transform historical raw session keys (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Perform the remediation (default: report only).')
        parser.add_argument('--invalidate', choices=('all', 'exposed'), default='all',
                            help='Sessions to invalidate: all (default, recommended) or only exposed keys.')

    def handle(self, *args, apply=False, invalidate='all', **options):
        rows = [row for row in UserSession.objects.only('pk', 'session_key').iterator() if is_raw(row.session_key)]
        raw_keys = [row.session_key for row in rows]
        live_exposed = sum(Session.objects.filter(session_key__in=chunk).count() for chunk in _chunks(raw_keys))
        self.stdout.write(f'UserSession rows holding raw session keys: {len(rows)}')
        self.stdout.write(f'Exposed keys that are still live Django sessions: {live_exposed}')
        self.stdout.write(f'Django sessions in total: {Session.objects.count()}')
        if not apply:
            self.stdout.write('Dry run: nothing changed. Re-run with --apply in an approved maintenance window.')
            return

        with transaction.atomic():
            if invalidate == 'all':
                invalidated, _ = Session.objects.all().delete()
            else:
                invalidated = sum(Session.objects.filter(session_key__in=chunk).delete()[0]
                                  for chunk in _chunks(raw_keys))
            for row in rows:
                row.session_key = f'{REVOKED_PREFIX}{session_fingerprint(row.session_key)}'
                row.is_active = False
            for chunk in _chunks(rows):
                UserSession.objects.bulk_update(chunk, ['session_key', 'is_active'])

            remaining = sum(1 for key in UserSession.objects.values_list('session_key', flat=True).iterator()
                            if is_raw(key))
            still_live = sum(Session.objects.filter(session_key__in=chunk).count() for chunk in _chunks(raw_keys))
            if remaining or still_live:
                raise CommandError(f'Verification failed (raw rows: {remaining}, live exposed sessions: '
                                   f'{still_live}); the transaction was rolled back.')

        self.stdout.write(f'Invalidated Django sessions: {invalidated}')
        self.stdout.write(f'Transformed and deactivated UserSession rows: {len(rows)}')
        self.stdout.write('Verified: no raw session keys remain and no exposed key is a live session.')
