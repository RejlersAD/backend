"""Scenarios C and E: document revision, approval, scope and QHSE handoffs (synthetic data)."""
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.crs.revision_models import CRSRevisionChain
from apps.notifications.models import Notification
from apps.qhse.models import QHSEAudit, QHSERunningProject
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.module_actions import ensure_module_actions

from .support import known_gap

CHAINS = '/api/v1/crs/revision-chains/'


class RevisionChainTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_superuser(username='chain-admin', email='chain-admin@example.test', password='unused')
        self.reader = users.create_user(username='chain-reader', email='chain-reader@example.test')
        org = Organization.objects.create(name='Chain tests', code='CHAIN-CONN')
        self._role(org, self.reader, 'conn-chain-reader', ('read',))
        self._role(org, self.admin, 'conn-chain-writer', ('read', 'create', 'update', 'approve'))
        self.chain = CRSRevisionChain.objects.create(
            chain_id='CONN-CHAIN', project_name='Another project', document_number='P-1', document_title='Drawing',
            created_by=self.admin)

    def _role(self, org, user, role_code, actions):
        role = Role.objects.create(name=role_code, code=role_code, level=4)
        for code in ('crs_documents', 'crs'):
            module, _ = Module.objects.get_or_create(code=code, defaults={'name': code})
            ensure_module_actions(Module, Permission, module_ids=[module.pk])
            RoleModule.objects.get_or_create(role=role, module=module)
            for permission in module.permissions.filter(action__in=actions):
                RolePermission.objects.get_or_create(role=role, permission=permission)
        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': org, 'status': 'active'})
        UserRole.objects.get_or_create(user_profile=profile, role=role)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    @known_gap('G01', 'no user action can approve a revision chain, so controlled issue cannot be reached')
    def test_c1_an_authorized_person_can_approve_a_revision_chain(self):
        response = self._client(self.admin).patch(f'{CHAINS}{self.chain.pk}/', {'status': 'approved'}, format='json')
        if response.status_code != 200:
            raise RuntimeError(f'Fixture problem: {response.status_code} {getattr(response, "data", "")}')
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.status, 'approved')

    @known_gap('G12', 'comment chains are not limited to the project team')
    def test_e1_a_person_outside_the_project_does_not_see_its_revision_chain(self):
        response = self._client(self.reader).get(CHAINS)
        if response.status_code != 200:
            raise RuntimeError(f'Fixture problem: {response.status_code} {getattr(response, "data", "")}')
        rows = response.data['results'] if isinstance(response.data, dict) else response.data
        self.assertEqual([row['chain_id'] for row in rows], [])


class QualityAuditTests(TestCase):
    def _user(self, name):
        return get_user_model().objects.create_user(
            username=name, email=f'{name}@example.test', first_name='Synthetic', last_name='Auditor')

    def _audit(self):
        project = QHSERunningProject.objects.create(
            sr_no=1, project_no='QC-1', project_title='Synthetic', client='Synthetic client', project_manager='Synthetic Manager')
        Notification.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            QHSEAudit.objects.create(project=project, audit_type='INTERNAL', audit_number=1, audit_date=date(2027, 1, 5),
                                     auditor='Synthetic Auditor')

    def test_c2_a_new_quality_audit_notifies_the_auditor(self):
        auditor = self._user('conn-auditor')
        self._audit()
        notice = Notification.objects.get(recipient=auditor)
        self.assertIn('QC-1', notice.title)
        self.assertEqual(notice.category.name, 'QHSE')

    def test_c3_two_people_with_the_same_name_are_not_guessed(self):
        self._user('conn-auditor')
        self._user('conn-auditor-2')
        self._audit()
        self.assertTrue(QHSEAudit.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_c4_an_unknown_auditor_does_not_stop_the_audit(self):
        self._audit()
        self.assertTrue(QHSEAudit.objects.exists())
        self.assertFalse(Notification.objects.exists())