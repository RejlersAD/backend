"""Automatic project numbers: 59 + five digits, next after the highest (decision 2026-12-25). Invented data."""
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import include, path
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.core.project_codes import next_project_code
from apps.core.project_models import Project
from apps.rbac.models import Module, Organization, Permission, UserProfile
from apps.rbac.module_actions import ensure_module_actions
from apps.rbac.route_guard import secure_module_endpoints
from apps.users.models import User

urlpatterns = [path('api/v1/projects/', include('apps.core.project_urls'))]
secure_module_endpoints(urlpatterns)


@override_settings(ROOT_URLCONF=__name__)
class ProjectCodeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username='code-admin', email='code-admin@example.test', password='test')
        org, _ = Organization.objects.get_or_create(code='codes', defaults={'name': 'Codes'})
        UserProfile.objects.get_or_create(user=self.user, defaults={'organization': org})
        module, _ = Module.objects.get_or_create(code='project_control', defaults={'name': 'project_control', 'is_active': True})
        ensure_module_actions(Module, Permission, module_ids=[module.pk])
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def make(self, code, **extra):
        return Project.objects.create(code=code, name=f'Invented {code}', owner=self.user, **extra)

    def create(self, **data):
        return self.api.post('/api/v1/projects/', {'name': 'Invented new project', **data}, format='json')

    def test_first_number_when_none_exists(self):
        self.make('ABC-1')
        self.assertEqual(next_project_code(), '5900001')

    def test_next_after_the_highest_ignoring_other_formats_and_counting_deleted(self):
        for code in ('5900985', '5901226', '5901226-1', '59012270', 'PRJ-5901999'):
            self.make(code)
        self.assertEqual(next_project_code(), '5901227')
        self.make('5901230', is_deleted=True)   # a deleted project's number is never reused
        self.assertEqual(next_project_code(), '5901231')

    def test_full_range_asks_for_a_code(self):
        self.make('5999999')
        with self.assertRaises(ValidationError):
            next_project_code()

    def test_create_without_code_assigns_the_next_number(self):
        self.make('5901226')
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['code'], '5901227')
        self.assertEqual(self.create().data['code'], '5901228')

    def test_typed_code_is_kept_and_duplicates_are_refused(self):
        self.make('5901226')
        response = self.create(code='FIN-RESERVED-7')
        self.assertEqual((response.status_code, response.data['code']), (201, 'FIN-RESERVED-7'))
        self.assertEqual(self.create(code='5901226').status_code, 400)
        self.assertEqual(next_project_code(), '5901227')

    def test_number_taken_at_the_same_moment_moves_to_the_following_one(self):
        self.make('5900005')
        with patch('apps.core.project_codes.next_project_code', side_effect=['5900005', '5900006']):
            response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['code'], '5900006')
        self.assertEqual(Project.objects.filter(code='5900005').count(), 1)

    def test_next_code_endpoint_needs_create_access(self):
        self.make('5901226')
        response = self.api.get('/api/v1/projects/next-code/')
        self.assertEqual((response.status_code, response.data), (200, {'code': '5901227'}))
        reader = User.objects.create_user(username='code-reader', email='code-reader@example.test', password='test')
        self.api.force_authenticate(reader)
        self.assertEqual(self.api.get('/api/v1/projects/next-code/').status_code, 403)
