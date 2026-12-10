"""Workstream A (V-01..V-06) security boundary regressions.

Synthetic users and grants only; no real credentials.
"""
import re
from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase, override_settings
from django.urls import URLResolver, get_resolver
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.activity.models import SystemActivity, UserSession
from apps.activity.tracker import session_fingerprint
from apps.hr_core.models import EmployeeMaster
from apps.rbac.action_policy import route_module
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.route_guard import ModuleActionGuardMixin

User = get_user_model()
SUFFIX = re.compile(r'\\\.\(\?P<format>\[a-z0-9\]\+\)/\?\$$')


def grant(user, module_code, actions=('read',)):
    organization, _ = Organization.objects.get_or_create(code='wsa-fixtures', defaults={'name': 'WSA fixtures'})
    profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': organization})
    module, _ = Module.objects.get_or_create(code=module_code, defaults={'name': module_code})
    role, _ = Role.objects.get_or_create(code=f'wsa_{module_code}', defaults={'name': module_code, 'level': 3})
    RoleModule.objects.get_or_create(role=role, module=module)
    for action in actions:
        Permission.objects.get_or_create(code=f'{module_code}.{action}', defaults={
            'module': module, 'name': f'{action} {module_code}', 'action': action,
        })
    for permission in module.permissions.filter(action__in=actions, is_active=True):
        RolePermission.objects.get_or_create(role=role, permission=permission)
    UserRole.objects.get_or_create(user_profile=profile, role=role)


def make_user(name, **extra):
    user = User.objects.create_user(username=name, email=f'{name}@example.test', password='x-Synthetic-9', **extra)
    organization, _ = Organization.objects.get_or_create(code='wsa-fixtures', defaults={'name': 'WSA fixtures'})
    UserProfile.objects.get_or_create(user=user, defaults={'organization': organization})
    return user


def session_for(user, key):
    return UserSession.objects.create(
        user=user, session_key=session_fingerprint(key), ip_address='10.0.0.1', user_agent='test',
        expires_at=timezone.now() + timedelta(hours=1),
    )


class FormatSuffixRouteTests(TestCase):
    """V-02: every format-suffix route resolves to and is guarded like its plain route."""

    def test_suffix_routes_match_plain_routes(self):
        rows = {}

        def walk(patterns, prefix=''):
            for pattern in patterns:
                route = prefix + str(pattern.pattern).lstrip('^')
                if isinstance(pattern, URLResolver):
                    walk(pattern.url_patterns, route)
                    continue
                cls = getattr(pattern.callback, 'cls', None)
                rows[route] = bool(cls and issubclass(cls, ModuleActionGuardMixin))

        walk(get_resolver().url_patterns)
        checked, failures = 0, []
        for route, guarded in rows.items():
            if not SUFFIX.search(route):
                continue
            plain = SUFFIX.sub('/$', route)
            if plain not in rows:
                continue
            checked += 1
            if route_module(plain) != route_module(route) or rows[plain] != guarded:
                failures.append((plain, route_module(plain), route_module(route), rows[plain], guarded))
        self.assertGreater(checked, 41)
        self.assertEqual(failures, [])

    def test_request_suffix_resolves_to_plain_module(self):
        self.assertEqual(route_module('/api/v1/rbac/users.json', 'json'), route_module('/api/v1/rbac/users/'))
        self.assertEqual(route_module(r'api/v1/rbac/users\.(?P<format>[a-z0-9]+)/?$'), 'user_mgmt')
        self.assertEqual(route_module('/api/v1/user-management.json', 'json'), 'user_mgmt')


class AccountCreationTests(TestCase):
    """V-02: no anonymous User/EmployeeMaster creation through any route."""

    def test_anonymous_cannot_create_accounts(self):
        api = APIClient()
        payload = {'username': 'intruder', 'email': 'intruder@example.test', 'password': 'Xx-12345678',
                   'password_confirm': 'Xx-12345678', 'first_name': 'In', 'last_name': 'Truder'}
        before_users, before_employees = User.objects.count(), EmployeeMaster.objects.count()
        for path in ('/api/v1/user-management/', '/api/v1/user-management.json'):
            response = api.post(path, payload, format='json')
            self.assertIn(response.status_code, (401, 403), path)
        self.assertEqual(User.objects.count(), before_users)
        self.assertEqual(EmployeeMaster.objects.count(), before_employees)

    def test_ungranted_user_cannot_create_accounts(self):
        api = APIClient()
        api.force_authenticate(make_user('plain_user'))
        response = api.post('/api/v1/user-management.json', {'username': 'x2', 'email': 'x2@example.test'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(username='x2').exists())


class ActivityScopeTests(TestCase):
    """V-01: no session credentials; users see only their own records."""

    def setUp(self):
        self.alice, self.bob, self.auditor = make_user('alice'), make_user('bob'), make_user('auditor')
        grant(self.auditor, 'audit_logs', ('read',))
        session_for(self.alice, 'raw-alice-key')
        session_for(self.bob, 'raw-bob-key')
        for user in (self.alice, self.bob):
            SystemActivity.objects.create(activity_type='login', user=user, user_email=user.email, description='x')

    def _get(self, user, path):
        api = APIClient()
        api.force_authenticate(user)
        return api.get(path)

    def _rows(self, response):
        data = response.data
        return data.get('results', data) if isinstance(data, dict) else data

    def test_sessions_never_expose_session_key(self):
        for user in (self.alice, self.auditor):
            response = self._get(user, '/api/v1/activity/sessions/')
            self.assertEqual(response.status_code, 200)
            for row in self._rows(response):
                self.assertNotIn('session_key', row)
            self.assertNotIn('raw-alice-key', response.content.decode())

    def test_stored_session_key_is_fingerprint(self):
        stored = UserSession.objects.get(user=self.alice).session_key
        self.assertNotEqual(stored, 'raw-alice-key')
        self.assertEqual(len(stored), 64)

    def test_ordinary_user_sees_only_own_sessions_and_activity(self):
        sessions = self._rows(self._get(self.alice, '/api/v1/activity/sessions/'))
        self.assertEqual({row['user'] for row in sessions}, {self.alice.pk})
        for path in ('/api/v1/activity/activities/', '/api/v1/activity/activities/recent/'):
            rows = self._rows(self._get(self.alice, path))
            self.assertTrue(rows)
            self.assertTrue(all(row.get('user_email') == self.alice.email for row in rows), path)
        bob_session = UserSession.objects.get(user=self.bob)
        self.assertEqual(self._get(self.alice, f'/api/v1/activity/sessions/{bob_session.pk}/').status_code, 404)

    def test_streams_and_statistics_require_audit_grant(self):
        for path in ('/api/v1/activity/streams/', '/api/v1/activity/statistics/'):
            self.assertEqual(self._get(self.alice, path).status_code, 403, path)
            self.assertEqual(self._get(self.auditor, path).status_code, 200, path)

    def test_auditor_sees_all_sessions(self):
        sessions = self._rows(self._get(self.auditor, '/api/v1/activity/sessions/'))
        self.assertTrue({self.alice.pk, self.bob.pk}.issubset({row['user'] for row in sessions}))


class UsageAnalyticsTests(TestCase):
    """V-03: system-wide usage analytics need the admin_dashboard grant."""

    def test_usage_api_role_enforced(self):
        plain, staff, admin = make_user('u_plain'), make_user('u_staff', is_staff=True), make_user('u_admin')
        grant(admin, 'admin_dashboard', ('read',))
        api = APIClient()
        self.assertIn(api.get('/api/v1/usage/active-now/').status_code, (401, 403))
        for user in (plain, staff):
            api.force_authenticate(user)
            self.assertEqual(api.get('/api/v1/usage/active-now/').status_code, 403, user.username)
        api.force_authenticate(admin)
        self.assertEqual(api.get('/api/v1/usage/active-now/').status_code, 200)


@override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class RealtimeFeedTests(TestCase):
    """V-01/V-03: activity and usage WebSocket feeds refuse unauthorized users."""

    @patch('channels.db.close_old_connections', lambda: None)
    def test_websocket_feeds_refuse_unauthorized(self):
        from channels.testing import WebsocketCommunicator
        from apps.activity.consumers import ActivityStreamConsumer
        from apps.usage_tracking.consumers import UsageStreamConsumer

        import uuid
        plain = make_user(f'ws_plain_{uuid.uuid4().hex[:8]}')

        async def attempt(consumer, user):
            communicator = WebsocketCommunicator(consumer.as_asgi(), '/ws/')
            communicator.scope['user'] = user
            connected, _ = await communicator.connect()
            output = await communicator.receive_output() if connected else None
            await communicator.disconnect()
            return output

        for consumer in (ActivityStreamConsumer, UsageStreamConsumer):
            for user in (AnonymousUser(), plain):
                with patch('apps.usage_tracking.consumers.USAGE_WS_ENABLED', True):
                    output = async_to_sync(attempt)(consumer, user)
                self.assertIsNotNone(output, consumer)
                self.assertEqual(output.get('type'), 'websocket.close', consumer)
                self.assertEqual(output.get('code'), 4003, consumer)


class UrlTokenTests(TestCase):
    """V-04: access tokens in query strings are not accepted."""

    def test_finance_preview_rejects_query_token(self):
        user = make_user('fin_user')
        token = AccessToken.for_user(user)
        response = APIClient().get('/api/v1/finance/invoices/1/preview/', {'token': str(token)})
        self.assertIn(response.status_code, (401, 403))

    def test_general_api_rejects_query_token(self):
        user = make_user('tok_user')
        token = AccessToken.for_user(user)
        for path in ('/api/v1/activity/sessions/', '/api/v1/sales/deals/'):
            for param in ('token', 'access_token'):
                response = APIClient().get(path, {param: str(token)})
                self.assertIn(response.status_code, (401, 403), (path, param))


class PrivateMediaTests(TestCase):
    """V-05: private document prefixes are not served by the public media route."""

    def test_profile_documents_not_publicly_served(self):
        client = APIClient()
        for path in ('profile_documents/a.pdf', 'PROFILE_DOCUMENTS/a.pdf', 'x/../profile_documents/a.pdf'):
            response = client.get(f'/media/{path}')
            self.assertEqual(response.status_code, 404, path)


class HealthEndpointTests(TestCase):
    """V-06: public health is minimal; diagnostics are administrator-only."""

    SENSITIVE = ('allowed_hosts', 'debug_mode', 'env_vars', 'DATABASE_URL', 'SECRET_KEY', 'host', 'port',
                 'bucket', 'server_info', 'django_debug', 'backend_url', 'remote_addr', 'cors_settings')

    def test_liveness_stays_public_and_minimal(self):
        response = APIClient().get('/api/v1/health/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'healthy')
        self.assertEqual(APIClient().head('/api/v1/health/').status_code, 200)

    def test_public_health_responses_have_no_sensitive_details(self):
        for path in ('/health/', '/api/v1/health/diagnostic/', '/api/v1/cors/health/'):
            response = APIClient().get(path)
            self.assertIn(response.status_code, (200, 503), path)
            body = response.content.decode()
            for key in self.SENSITIVE:
                self.assertNotIn(f'"{key}"', body, (path, key))

    def test_diagnostics_require_admin(self):
        paths = ('/api/v1/system-health/', '/api/v1/database-check/', '/api/v1/cors-diagnostic/')
        plain = make_user('h_plain', is_staff=True)
        api = APIClient()
        for path in paths:
            self.assertIn(api.get(path).status_code, (401, 403), path)
        api.force_authenticate(plain)
        for path in paths:
            self.assertEqual(api.get(path).status_code, 403, path)
        admin = make_user('h_admin')
        grant(admin, 'admin_dashboard', ('read',))
        api.force_authenticate(admin)
        self.assertIn(api.get('/api/v1/database-check/').status_code, (200, 503))
        self.assertEqual(api.get('/api/v1/cors-diagnostic/').status_code, 200)
