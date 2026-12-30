"""Password resets appear in a person's activity next to their other account changes.

    python manage.py test apps.rbac.tests.tests_account_audit_log --settings=config.settings_enterprise_test
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.rbac.models import Organization, Role, UserProfile, UserRole
from apps.rbac.utils import create_audit_log
from apps.rbac.views import AuditLogViewSet, UserProfileViewSet


class AccountAuditLogTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Account log', code='account-log')
        self.admin = self.make('log-admin', is_superuser=True)
        role, _ = Role.objects.get_or_create(code='super_admin', defaults={'name': 'Super Administrator', 'level': 1})
        UserRole.objects.get_or_create(user_profile=self.admin.rbac_profile, role=role)
        self.person, self.other = self.make('log-person'), self.make('log-other')
        for user in (self.person, self.other):
            create_audit_log(user=self.admin, action='update', resource_type='UserProfile',
                             resource_id=user.rbac_profile.pk, resource_repr=user.email)
            request = APIRequestFactory().post('/users/reset-password/')
            force_authenticate(request, self.admin)
            response = UserProfileViewSet.as_view({'post': 'reset_password'})(request, pk=str(user.rbac_profile.pk))
            self.assertEqual(response.status_code, 200, response.data)
        create_audit_log(user=self.admin, action='update', resource_type='Role', resource_id=role.pk)

    def make(self, name, **extra):
        user = get_user_model().objects.create_user(username=name, email=f'{name}@example.test', **extra)
        UserProfile.objects.get_or_create(user=user, defaults={'organization': self.organization})
        return user

    def rows(self, **params):
        request = APIRequestFactory().get('/audit-logs/', params)
        force_authenticate(request, self.admin)
        response = AuditLogViewSet.as_view({'get': 'list'})(request)
        self.assertEqual(response.status_code, 200, response.data)
        return sorted((row['action'], row['resource_name']) for row in response.data['results'])

    def test_one_persons_activity_has_their_reset_and_nobody_elses(self):
        rows = self.rows(resource_type='UserProfile', resource_id=str(self.person.rbac_profile.pk))
        self.assertEqual(rows, [('reset_password', self.person.email), ('update', self.person.email)])

    def test_the_account_audit_lists_resets_but_not_role_changes(self):
        rows = self.rows(resource_type='UserProfile')
        self.assertEqual([action for action, _ in rows], ['reset_password'] * 2 + ['update'] * 2)

    def test_the_other_filters_still_work(self):
        self.assertEqual(len(self.rows(resource_type='Role')), 1)
        self.assertEqual(len(self.rows(resource_type='UserProfile', action='update')), 2)
        self.assertEqual(self.rows(success='false'), [])

    def test_a_malformed_id_is_refused(self):
        request = APIRequestFactory().get('/audit-logs/', {'resource_id': 'not-an-id'})
        force_authenticate(request, self.admin)
        self.assertEqual(AuditLogViewSet.as_view({'get': 'list'})(request).status_code, 400)
