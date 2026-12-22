"""List who holds the HR role and, for the people you name, preview taking it away.

    python manage.py review_hr_role_holders
    python manage.py review_hr_role_holders --remove 12 34            (preview, changes nothing)
    python manage.py review_hr_role_holders --remove 12 34 --apply    (removes the role)

A person is only ever changed when their user id is given. The preview performs the removal
inside a transaction, compares what they can decide before and after, then undoes it.
"""
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.rbac.hr_access_review import HR, classify, probation_drafts, review_holders, waiting_decisions
from apps.rbac.models import Role, UserRole
from apps.rbac.rbac_config import DEFAULT_ROLE_CONFIG
from apps.rbac.utils import create_audit_log


class Command(BaseCommand):
    help = 'List holders of the HR role and preview (default) or apply its removal for named user ids.'

    def add_arguments(self, parser):
        parser.add_argument('--role', default='hr_admin', help='Role code to review (default: hr_admin).')
        parser.add_argument('--remove', nargs='+', type=int, default=[], metavar='USER_ID')
        parser.add_argument('--apply', action='store_true', help='Really remove the role. Without it nothing is saved.')

    def handle(self, *args, **options):
        role = Role.objects.filter(code=options['role'], is_active=True).first()
        if role is None:
            raise CommandError(f"There is no active role with code {options['role']}.")
        if options['apply'] and not options['remove']:
            raise CommandError('--apply needs --remove with the user ids to change.')
        if not options['remove']:
            return self.list_holders(role)
        links = {link.user_profile.user_id: link for link in UserRole.objects.filter(
            role=role, user_profile__is_deleted=False, user_profile__user_id__in=options['remove'],
        ).select_related('user_profile__user')}
        missing = sorted(set(options['remove']) - set(links))
        if missing:
            raise CommandError(f'These user ids do not hold {role.name}: {missing}. Nothing was changed.')
        try:
            with transaction.atomic():
                blocked = [user_id for user_id in options['remove'] if not self.remove(role, links[user_id])]
                if blocked or not options['apply']:
                    transaction.set_rollback(True)
        finally:
            # Reads made during the preview must not outlive the undone removal.
            for link in links.values():
                self.forget(link.user_profile)
        if blocked:
            raise CommandError(f'Nothing was changed. Resolve these user ids first: {blocked}.')
        self.stdout.write('Done. The role was removed.' if options['apply'] else
                          'Preview only: nothing was changed. Add --apply to remove the role.')

    def list_holders(self, role):
        rows = review_holders(role)
        self.stdout.write(f'{role.name}: {len(rows)} active people')
        for row in rows:
            extra = f", {row['probation_drafts']} open probation review(s)" if row['probation_drafts'] else ''
            self.stdout.write(
                f"  [{row['category_label']}] {row['user_id']} {row['name']} | {row['title']} | {row['department']} | "
                f"team {row['team_size']}, waiting decisions {row['waiting_decisions']}{extra} | "
                f"other roles: {', '.join(row['other_roles']) or 'none'}")

    @staticmethod
    def forget(profile):
        cache.delete_many([f'user_modules_{profile.pk}', f'user_permissions_{profile.pk}'])

    def remove(self, role, link):
        profile, user = link.user_profile, link.user_profile.user
        label = f'{user.pk} {user.get_full_name() or user.username}'
        if classify(user)[0] == HR:
            self.stdout.write(f'  {label}: BLOCKED, recorded as HR staff.')
            return False
        before = waiting_decisions(user)
        was_primary = link.is_primary
        link.delete()
        remaining = UserRole.objects.filter(user_profile=profile, role__is_active=True)
        if not remaining.exists():
            default = Role.objects.filter(code=DEFAULT_ROLE_CONFIG['code'], is_active=True).first()
            if default is None:
                self.stdout.write(f'  {label}: BLOCKED, would be left without any role.')
                return False
            UserRole.objects.create(user_profile=profile, role=default, is_primary=True)
        elif was_primary:
            UserRole.objects.filter(pk=remaining.order_by('role__level').first().pk).update(is_primary=True)
        create_audit_log(user=None, action='role_revoke', resource_type='UserProfile', resource_id=profile.id,
                         resource_repr=str(profile), metadata={'role_id': str(role.pk), 'role': role.name,
                                                               'source': 'review_hr_role_holders'})
        self.forget(profile)
        user = type(user).objects.get(pk=user.pk)  # drop cached grants before comparing
        lost = before - waiting_decisions(user)
        if lost:
            self.stdout.write(f'  {label}: BLOCKED, would lose waiting decisions: {sorted(lost)}')
            return False
        drafts = probation_drafts(user)
        self.stdout.write(f'  {label}: OK, keeps {len(before)} waiting decision(s).'
                          + (f' NOTE: {drafts} open probation review(s) must be finished by HR.' if drafts else ''))
        return True
