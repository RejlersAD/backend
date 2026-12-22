"""Deleting candidates and manual positions from the Talent Acquisition register."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from apps.hr_core.models import (HRAuditEvent, RecruitmentApplicationLink, RecruitmentCandidate,
                                 RecruitmentFormAttachment, RecruitmentFormInvitation, RecruitmentFormSubmission,
                                 RecruitmentOpening)
from apps.procurement.tests.approval_fixtures import grant_approval
from apps.rbac.models import Module, Permission, Role, RolePermission, UserPermissionOverride
from apps.rbac.route_guard import secure_module_endpoints

urlpatterns = [path('api/v1/hr/', include('apps.hr_core.urls'))]
secure_module_endpoints(urlpatterns)

CANDIDATES = '/api/v1/hr/recruitment-candidates/'
OPENINGS = '/api/v1/hr/recruitment-openings/'


@override_settings(ROOT_URLCONF=__name__)
class TalentAcquisitionDeleteTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        users = get_user_model().objects
        self.hr_manager = users.create_user(username='ta-del-hr', email='hr@example.test')
        self.general_admin = users.create_user(username='ta-del-admin', email='admin@example.test')
        self.employee = users.create_user(username='ta-del-employee', email='employee@example.test')
        for user in (self.hr_manager, self.general_admin, self.employee):
            grant_approval(user, 'hr_management')
        module = Module.objects.get(code='hr_management')
        grant_role = Role.objects.get(code='test_approve_hr_management')
        for action in ('read', 'create', 'update', 'delete'):
            permission, _ = Permission.objects.get_or_create(
                code=f'hr_management.{action}', defaults={'module': module, 'name': action, 'action': action})
            RolePermission.objects.get_or_create(role=grant_role, permission=permission)
        self.hr_manager.rbac_profile.roles.add(Role.objects.get_or_create(code='hr_manager', defaults={'name': 'HR manager'})[0])
        # 'admin' may edit the register (is_hr) but is not one of the roles allowed to delete.
        self.general_admin.rbac_profile.roles.add(Role.objects.get_or_create(code='admin', defaults={'name': 'Admin'})[0])
        self.candidate = RecruitmentCandidate.objects.create(
            name='Example Candidate', email='candidate@example.test', position='Engineer', department='Engineering')

    def add_form(self, candidate, kind='cv', state='submitted', opening=None):
        invitation = RecruitmentFormInvitation.objects.create(
            candidate=candidate, opening=opening, owner=self.hr_manager, kind=kind, recipient=candidate.email,
            token_hash=f'token-{kind}-{state}-{candidate.pk}', expires_at=timezone.now() + timedelta(days=5),
            state=state)
        attachment = RecruitmentFormAttachment.objects.create(
            invitation=invitation, kind='cv', name='cv.pdf', content_type='application/pdf', content=b'%PDF-test',
            size=9, sha256='0' * 64)
        submission = RecruitmentFormSubmission.objects.create(invitation=invitation, version=1, data={'a': 1})
        submission.attachments.add(attachment)
        return invitation

    def test_hr_manager_erases_candidate_with_forms_and_documents(self):
        invitation = self.add_form(self.candidate)
        self.client.force_authenticate(self.hr_manager)
        response = self.client.delete(f'{CANDIDATES}{self.candidate.pk}/')
        self.assertEqual(response.status_code, 204, getattr(response, 'data', None))
        self.assertFalse(RecruitmentCandidate.objects.filter(pk=self.candidate.pk).exists())
        self.assertFalse(RecruitmentFormInvitation.objects.filter(pk=invitation.pk).exists())
        self.assertFalse(RecruitmentFormSubmission.objects.exists())
        self.assertFalse(RecruitmentFormAttachment.objects.exists())
        event = HRAuditEvent.objects.get(action='recruitment.deleted', object_id=str(self.candidate.pk))
        self.assertEqual(event.metadata['reference'], f'CAN-{self.candidate.pk:04d}')
        self.assertEqual((event.metadata['forms'], event.metadata['documents']), (1, 1))
        self.assertNotIn('Example Candidate', str(event.metadata))
        self.assertNotIn('candidate@example.test', str(event.metadata))

    def test_superuser_can_delete(self):
        admin = get_user_model().objects.create_superuser(username='ta-del-super', email='s@example.test',
                                                          password='test-only')
        grant_approval(admin, 'hr_management')
        self.client.force_authenticate(admin)
        self.assertEqual(self.client.delete(f'{CANDIDATES}{self.candidate.pk}/').status_code, 204)

    def test_other_roles_cannot_delete_even_through_the_api(self):
        self.add_form(self.candidate)
        for user in (None, self.employee, self.general_admin):
            self.client.force_authenticate(user)
            self.assertIn(self.client.delete(f'{CANDIDATES}{self.candidate.pk}/').status_code, (401, 403))
        self.assertTrue(RecruitmentCandidate.objects.filter(pk=self.candidate.pk).exists())
        self.assertEqual(RecruitmentFormAttachment.objects.count(), 1)

    def test_hr_manager_without_delete_grant_is_refused(self):
        permission = Permission.objects.get(code='hr_management.delete')
        UserPermissionOverride.objects.create(user_profile=self.hr_manager.rbac_profile, permission=permission,
                                              allowed=False)
        self.client.force_authenticate(self.hr_manager)
        self.assertEqual(self.client.delete(f'{CANDIDATES}{self.candidate.pk}/').status_code, 403)
        self.assertTrue(RecruitmentCandidate.objects.filter(pk=self.candidate.pk).exists())

    def test_verified_pre_onboarding_candidate_is_kept(self):
        self.add_form(self.candidate, kind='pre_onboarding', state='verified')
        self.client.force_authenticate(self.hr_manager)
        response = self.client.delete(f'{CANDIDATES}{self.candidate.pk}/')
        self.assertEqual(response.status_code, 400)
        self.assertIn('onboarding', str(response.data))
        self.assertTrue(RecruitmentCandidate.objects.filter(pk=self.candidate.pk).exists())
        self.assertEqual(RecruitmentFormAttachment.objects.count(), 1)

    def test_manual_position_can_be_deleted(self):
        opening = RecruitmentOpening.objects.create(title='Manual role', department='Engineering')
        self.client.force_authenticate(self.hr_manager)
        self.assertEqual(self.client.delete(f'{OPENINGS}{opening.pk}/').status_code, 204)
        self.assertFalse(RecruitmentOpening.objects.filter(pk=opening.pk).exists())
        self.assertTrue(HRAuditEvent.objects.filter(action='recruitment.deleted', object_type='recruitment_opening',
                                                    object_id=str(opening.pk)).exists())

    def test_website_requisition_and_linked_positions_are_refused(self):
        website = RecruitmentOpening.objects.create(title='Web', department='', source='rejlers_careers', source_id=9)
        requisition = RecruitmentOpening.objects.create(title='Req', department='', source='requisition')
        applied = RecruitmentOpening.objects.create(title='Applied', department='')
        self.add_form(self.candidate, opening=applied)
        linked = RecruitmentOpening.objects.create(title='Linked', department='')
        RecruitmentApplicationLink.objects.create(opening=linked, owner=self.hr_manager, kind='cv',
                                                  token_hash='link-token', expires_at=timezone.now() + timedelta(days=1))
        self.client.force_authenticate(self.hr_manager)
        for opening, words in ((website, 'sync'), (requisition, 'man power'), (applied, 'applied'),
                               (linked, 'link')):
            response = self.client.delete(f'{OPENINGS}{opening.pk}/')
            self.assertEqual(response.status_code, 400, opening.title)
            self.assertIn(words, str(response.data))
        self.assertEqual(RecruitmentOpening.objects.count(), 4)

    def test_general_admin_cannot_delete_positions(self):
        opening = RecruitmentOpening.objects.create(title='Manual role', department='Engineering')
        self.client.force_authenticate(self.general_admin)
        self.assertEqual(self.client.delete(f'{OPENINGS}{opening.pk}/').status_code, 403)
        self.assertTrue(RecruitmentOpening.objects.filter(pk=opening.pk).exists())
