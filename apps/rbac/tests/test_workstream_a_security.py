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

    def test_private_stores_need_valid_unexpired_signature(self):
        import time
        import uuid
        from urllib.parse import urlsplit
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from apps.core.private_media import SignedFileSystemStorage, is_private, signed_query

        from django.core.files.storage import storages
        self.assertIsInstance(storages['default'], SignedFileSystemStorage)
        for prefix in ('leave_attachments/', 'crs_documents/', 'crs/', 'site_visits/', 'invoice_tracker/',
                       'invoices/', 'enquiry_attachments/', 'procurement/', 'project-control/',
                       'employee_photos/', 'profile_photos/', 'avatars/', 'profile_documents/'):
            self.assertTrue(is_private(f'{prefix}x.pdf'), prefix)
        token = uuid.uuid4().hex
        private_name = default_storage.save(f'leave_attachments/wsa-{token}.txt', ContentFile(b'private'))
        other_name = default_storage.save(f'leave_attachments/wsa-other-{token}.txt', ContentFile(b'other'))
        public_name = default_storage.save(f'wsa_public_test/{token}.txt', ContentFile(b'public'))
        client = APIClient()
        try:
            signed = default_storage.url(private_name)
            parts = urlsplit(signed)
            self.assertIn('sig=', parts.query)
            ok = client.get(f'{parts.path}?{parts.query}')
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(b''.join(ok.streaming_content), b'private')
            self.assertEqual(ok['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(client.get(parts.path).status_code, 404)  # unsigned
            self.assertEqual(client.get(f'{parts.path}?{parts.query[:-4]}beef').status_code, 404)  # tampered
            other_path = urlsplit(default_storage.url(other_name)).path
            self.assertEqual(client.get(f'{other_path}?{parts.query}').status_code, 404)  # another file
            expired = signed_query(private_name, now=time.time() - 30 * 24 * 3600)
            self.assertEqual(client.get(f'{parts.path}?{expired}').status_code, 404)  # expired
            self.assertEqual(client.get(urlsplit(default_storage.url(public_name)).path).status_code, 200)
            # Traversal, case and encoding variants cannot reach a private file unsigned.
            base = parts.path.split('leave_attachments/')[0]
            leaf = private_name.split('/', 1)[1]
            for variant in (f'wsa_public_test/../leave_attachments/{leaf}', f'./leave_attachments/{leaf}',
                            f'leave_attachments//{leaf}', f'LEAVE_ATTACHMENTS/{leaf}',
                            f'leave%5Fattachments/{leaf}', f'wsa_public_test/%2e%2e/leave_attachments/{leaf}'):
                self.assertEqual(client.get(f'{base}{variant}').status_code, 404, variant)
            # Outside MEDIA_ROOT: Django safe_join refuses (SuspiciousFileOperation -> 400).
            self.assertIn(client.get(f'{base}../config/settings.py').status_code, (400, 404))
            # A correctly keyed signature is still refused past the maximum lifetime.
            from apps.core.private_media import _signature
            far = int(time.time()) + 30 * 24 * 3600
            self.assertEqual(client.get(f'{parts.path}?exp={far}&sig={_signature(private_name, far)}').status_code, 404)
        finally:
            for name in (private_name, other_name, public_name):
                default_storage.delete(name)


class InstrumentIndexOwnershipTests(TestCase):
    """Instrument Index results and workbook belong to the user who ran the extraction."""

    def test_only_owner_can_poll_or_download(self):
        import uuid
        from django.core.cache import cache
        from apps.pid_analysis.instrument_index_views import _bind_owner
        from apps.pid_analysis.tasks import II_RESULT_CACHE_KEY_FMT

        owner, other = make_user('ii_owner'), make_user('ii_other')
        for user in (owner, other):
            grant(user, 'instrument_index', ('read', 'create', 'export'))
        upload_id = str(uuid.uuid4())
        _bind_owner(upload_id, owner)
        cache.set(f'instrument_index_excel_{upload_id}', b'PK-xlsx', 60)
        cache.set(II_RESULT_CACHE_KEY_FMT.format(upload_id=upload_id), {'status': 'completed'}, 60)
        download = f'/api/v1/pid/instrument-index/download-excel/{upload_id}/'
        status_url = f'/api/v1/pid/instrument-index/status/{upload_id}/'
        api = APIClient()
        self.assertIn(api.get(download).status_code, (401, 403))
        self.assertIn(api.post('/api/v1/pid/instrument-index/analyze/', {}).status_code, (401, 403))
        api.force_authenticate(other)
        self.assertEqual(api.get(download).status_code, 404)
        self.assertEqual(api.get(status_url).status_code, 404)
        api.force_authenticate(owner)
        self.assertEqual(api.get(download).status_code, 200)
        self.assertEqual(api.get(status_url).status_code, 200)


class DashboardDisclosureTests(TestCase):
    """recent_activity items follow the source module grant; statistics endpoint works."""

    def test_recent_activity_hides_ungranted_sources(self):
        import sys
        import types
        from types import SimpleNamespace

        class Rows(list):
            def order_by(self, *args):
                return self

        run = SimpleNamespace(id=7, user_id=None, feature_name='pid_upload', status='ok',
                              timestamp=timezone.now(), execution_time=None)
        fake = types.ModuleType('apps.mlflow_integration.models')
        fake.FeatureUsage = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kwargs: Rows([run])))
        package = types.ModuleType('apps.mlflow_integration')
        package.models = fake
        plain, admin = make_user('ra_plain'), make_user('ra_admin')
        grant(admin, 'admin_dashboard', ('read',))
        api = APIClient()
        with patch.dict(sys.modules, {'apps.mlflow_integration': package, 'apps.mlflow_integration.models': fake}):
            api.force_authenticate(plain)
            response = api.get('/api/v1/activity/recent/', {'limit': 'x'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['results'], [])
            api.force_authenticate(admin)
            items = api.get('/api/v1/activity/recent/').data['results']
        self.assertEqual([item['id'] for item in items], ['feature_7'])

    def test_activity_statistics_uses_success_field(self):
        user = make_user('stat_user')
        SystemActivity.objects.create(activity_type='login', user=user, description='ok', success=True)
        SystemActivity.objects.create(activity_type='login', user=user, description='bad', success=False)
        api = APIClient()
        api.force_authenticate(user)
        response = api.get('/api/v1/activity/activities/statistics/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['by_status'], {'success': 1, 'failure': 1})
        self.assertEqual(response.data['active_users'], 0)


class SessionCredentialRemediationTests(TestCase):
    """Historical raw session keys: identify, invalidate, transform, verify."""

    def test_sync_from_production_never_copies_session_tables(self):
        from apps.timesheet.management.commands.sync_from_production import SYNC_TABLE_CONFIG
        self.assertNotIn('django_session', SYNC_TABLE_CONFIG)
        self.assertNotIn('user_session', SYNC_TABLE_CONFIG)

    def test_procedure_invalidates_and_irreversibly_transforms(self):
        from io import StringIO
        from django.conf import settings
        from django.contrib.sessions.backends.db import SessionStore
        from django.core.management import call_command

        from django.contrib.auth import get_user
        from django.test import RequestFactory

        def session_user(key):
            request = RequestFactory().get('/')
            request.session = SessionStore(session_key=key)
            return get_user(request)

        staff = make_user('rem_staff', is_staff=True, is_superuser=True)
        self.client.force_login(staff)
        raw_key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        exposed = UserSession.objects.create(
            user=staff, session_key=raw_key, ip_address='10.1.1.1', user_agent='synthetic',
            expires_at=timezone.now() + timedelta(hours=1))
        modern = session_for(staff, 'other-raw')
        self.assertEqual(session_user(raw_key).pk, staff.pk)  # the exposed key logs in

        out = StringIO()
        call_command('remediate_session_credentials', stdout=out)  # dry run
        self.assertIn('raw session keys: 1', out.getvalue())
        self.assertNotIn(raw_key, out.getvalue())
        exposed.refresh_from_db()
        self.assertEqual(exposed.session_key, raw_key)

        out = StringIO()
        call_command('remediate_session_credentials', '--apply', stdout=out)
        self.assertNotIn(raw_key, out.getvalue())
        exposed.refresh_from_db()
        modern_key = modern.session_key
        modern.refresh_from_db()
        self.assertTrue(exposed.session_key.startswith('revoked:'))
        self.assertNotIn(raw_key, exposed.session_key)
        self.assertFalse(exposed.is_active)
        self.assertEqual((exposed.user_id, exposed.ip_address), (staff.pk, '10.1.1.1'))  # audit kept
        self.assertEqual(modern.session_key, modern_key)  # fingerprints untouched
        self.assertFalse(SessionStore().exists(raw_key))
        # The captured cookie no longer authenticates.
        self.assertFalse(session_user(raw_key).is_authenticated)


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
