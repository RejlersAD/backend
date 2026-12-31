"""Enable, disable and delete on the Users page, including records left by a moved login."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.hr_core.models import EmployeeMaster
from apps.rbac.models import Organization, UserProfile
from apps.rbac.views import UserProfileViewSet

User = get_user_model()


class AccountActionTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Example', code='EX')
        self.admin, _ = self.person('admin', is_superuser=True)

    def person(self, name, **extra):
        user = User.objects.create_user(username=name, email=f'{name}@example.test', first_name=name, **extra)
        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': self.organization})
        return user, profile

    def moved_login(self, active):
        """The person's real employee record is still linked to an old, deleted account."""
        user, profile = self.person('real')
        _, old = self.person('old')
        EmployeeMaster.objects.filter(user__in=[user, old.user]).delete()
        employee = EmployeeMaster.objects.create(
            user=user, email=user.email, first_name='Real', last_name='Person', join_date='2026-01-01',
            employee_number='EX1', employee_code='EX1', emp_code='EX1',
            employment_status='active' if active else 'suspended')
        UserProfile.objects.filter(pk=profile.pk).update(
            canonical_employee=None, status='active' if active else 'inactive')
        UserProfile.objects.filter(pk=old.pk).update(canonical_employee=employee, is_deleted=True)
        User.objects.filter(pk=user.pk).update(is_active=active)
        return profile, employee, old

    def run_action(self, profile, action, actor=None):
        method = 'delete' if action == 'soft_delete' else 'post'
        request = getattr(APIRequestFactory(), method)('/')
        force_authenticate(request, actor or self.admin)
        return UserProfileViewSet.as_view({method: action})(request, pk=str(profile.pk)).status_code

    def test_enable_after_a_moved_login(self):
        profile, employee, old = self.moved_login(active=False)
        self.assertEqual(self.run_action(profile, 'activate'), 200)
        profile = UserProfile.objects.get(pk=profile.pk)
        employee.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual((profile.status, profile.user.is_active), ('active', True))
        self.assertEqual(profile.canonical_employee_id, employee.pk)
        self.assertEqual(employee.employment_status, 'active')
        self.assertIsNone(old.canonical_employee_id)

    def test_delete_after_a_moved_login(self):
        profile, employee, _ = self.moved_login(active=True)
        self.assertEqual(self.run_action(profile, 'soft_delete'), 200)
        profile = UserProfile.objects.get(pk=profile.pk)
        employee.refresh_from_db()
        self.assertTrue(profile.is_deleted)
        self.assertFalse(profile.user.is_active)
        self.assertEqual(employee.employment_status, 'suspended')

    def test_only_a_super_administrator_may_change_accounts(self):
        _, target = self.person('target')
        other, _ = self.person('other')
        for action in ('activate', 'deactivate', 'soft_delete'):
            self.assertEqual(self.run_action(target, action, other), 403)
        target.refresh_from_db()
        self.assertFalse(target.is_deleted)
