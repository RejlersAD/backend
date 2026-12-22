"""The engineering register's Project Manager is an eligible RADAI user, enforced by the server."""
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.ai_workspace_models import AIWorkspace, AIWorkspaceMember
from apps.core.project_models import Project, ProjectMember
from apps.hr_core.models import EmployeeMaster
from apps.project_control.register_models import EngineeringRegisterInfo
from apps.rbac.models import Organization, UserProfile, UserRole


class RegisterProjectManagerTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Register org', code='REGORG')
        self.owner = self.person('owner', 'Olga Owner', 'Engineer')
        self.manager = self.person('manager', 'Maya Manager', 'Project Manager')
        self.lob = self.person('lob', 'Liam Lob', 'LOB (Level of Business)')
        self.engineer = self.person('engineer', 'Evan Engineer', 'Project Engineering Manager')
        self.director = self.person('director', 'Dina Director', 'Project Director')
        self.project = Project.objects.create(name='Unit 500', code='U500', status='active', owner=self.owner)
        self.workspace = AIWorkspace.objects.create(name='U500 AI', owner=self.owner, enterprise_project=self.project,
                                                    visibility='shared')
        for target in ('apps.core.ai_project_link._allowed', 'apps.core.ai_workspace_views.module_allowed',
                       'apps.rbac.action_policy.module_action_allowed'):
            patcher = patch(target, return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.url = f'/api/v1/ai-workspaces/{self.workspace.pk}/register/'
        self.client = self.client_for(self.owner)

    def person(self, key, name, position, organization=None):
        first, last = name.split()
        user = get_user_model().objects.create_user(username=f'rpm-{key}', email=f'rpm-{key}@example.test',
                                                    first_name=first, last_name=last)
        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': self.organization})
        employee, _ = EmployeeMaster.objects.get_or_create(user=user, defaults={
            'email': user.email, 'first_name': first, 'last_name': last, 'join_date': timezone.localdate(),
            'emp_code': f'RPM-{key}', 'employee_code': f'RPM-{key}',
            'employee_number': f'RPM-{key}'})
        EmployeeMaster.objects.filter(pk=employee.pk).update(designation=position, employment_status='active', exit_date=None)
        UserProfile.objects.filter(pk=profile.pk).update(
            organization=organization or self.organization, status='active', is_deleted=False, job_title=position,
            canonical_employee=employee)
        return get_user_model().objects.get(pk=user.pk)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def options(self):
        response = self.client.get(f'{self.url}project-managers/')
        self.assertEqual(response.status_code, 200, response.data)
        return {row['user_id'] for row in response.data['results']}

    def save(self, **data):
        return self.client.patch(f'{self.url}info/', data, format='json')

    def stored(self):
        return EngineeringRegisterInfo.objects.filter(project=self.project).values_list('project_manager', flat=True).first()

    def type_earlier(self, name):
        EngineeringRegisterInfo.objects.create(project=self.project, project_manager=name)

    def test_only_project_managers_and_lob_are_offered(self):
        self.assertEqual(self.options(), {self.manager.pk, self.lob.pk})
        for title in ('LOB', 'Level of Business'):
            EmployeeMaster.objects.filter(user=self.lob).update(designation=title)
            self.assertIn(self.lob.pk, self.options())
        EmployeeMaster.objects.filter(user=self.lob).update(designation='Global Level Engineer')
        self.assertNotIn(self.lob.pk, self.options())

    def test_lob_can_be_picked_as_a_position_but_approves_nothing(self):
        from apps.procurement.services.approval_eligibility import stage_positions
        from apps.rbac.approval_eligibility import POSITION_GROUPS, POSITION_TITLES, has_business_position
        from apps.rbac.organization_catalog import get_organization_catalog, get_organizational_job_titles
        label = 'LOB (Level of Business)'
        self.assertIn(label, get_organizational_job_titles())
        self.assertIn(label, [row['label'] for row in get_organization_catalog()['additional_positions']])
        for name in ('LOB', label, 'Level of Business'):
            self.assertEqual(stage_positions({'role': name}), ())
            self.assertEqual(stage_positions({'stage': name}), ())
        for position in (*POSITION_TITLES, *POSITION_GROUPS):
            self.assertFalse(has_business_position(self.lob, position), position)

    def test_eligible_people_are_saved_and_recognised(self):
        for user, name in ((self.manager, 'Maya Manager'), (self.lob, 'Liam Lob')):
            response = self.save(project_manager_id=user.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.stored(), name)
            self.assertEqual(response.data['project_manager_user']['user_id'], user.pk)
            self.assertEqual(self.client.get(self.url).data['info']['project_manager_user']['user_id'], user.pk)

    def test_not_eligible_people_are_refused_and_nothing_is_saved(self):
        self.save(project_manager_id=self.manager.pk)
        for value in (self.engineer.pk, self.director.pk, self.owner.pk, 99999999, 'abc', True):
            with self.subTest(value=value):
                response = self.save(project_manager_id=value, kom_date='2026-01-01')
                self.assertEqual(response.status_code, 400)
        info = EngineeringRegisterInfo.objects.get(project=self.project)
        self.assertEqual((info.project_manager, info.kom_date), ('Maya Manager', None))

    def test_inactive_suspended_or_left_people_are_refused(self):
        users = get_user_model().objects
        changes = (
            (lambda: users.filter(pk=self.manager.pk).update(is_active=False), lambda: users.filter(pk=self.manager.pk).update(is_active=True)),
            (lambda: UserProfile.objects.filter(user=self.manager).update(status='suspended'),
             lambda: UserProfile.objects.filter(user=self.manager).update(status='active')),
            (lambda: EmployeeMaster.objects.filter(user=self.manager).update(employment_status='terminated'),
             lambda: EmployeeMaster.objects.filter(user=self.manager).update(employment_status='active')),
        )
        for number, (apply, undo) in enumerate(changes):
            with self.subTest(number=number):
                apply()
                self.assertNotIn(self.manager.pk, self.options())
                self.assertEqual(self.save(project_manager_id=self.manager.pk).status_code, 400)
                undo()
        self.assertIn(self.manager.pk, self.options())

    def test_people_of_another_organization_are_not_offered(self):
        other = self.person('other', 'Omar Other', 'Project Manager', Organization.objects.create(name='Other', code='REGOTH'))
        self.assertNotIn(other.pk, self.options())
        self.assertEqual(self.save(project_manager_id=other.pk).status_code, 400)

    def test_name_typed_earlier_is_kept_shown_and_does_not_block_saving(self):
        self.type_earlier('P. Manager')
        info = self.client.get(self.url).data['info']
        self.assertEqual((info['project_manager'], info['project_manager_user']), ('P. Manager', None))
        self.assertEqual(self.save(kom_date='2026-02-03').status_code, 200)
        self.assertEqual(self.save(project_manager='P. Manager').status_code, 200)
        self.assertEqual(self.stored(), 'P. Manager')
        self.assertEqual(self.save(project_manager='Someone Else').status_code, 400)
        self.assertEqual(self.save(project_manager='Maya Manager').status_code, 400)
        self.assertEqual(self.stored(), 'P. Manager')
        self.assertEqual(self.save(project_manager_id=None).status_code, 200)
        self.assertEqual(self.stored(), '')

    def test_people_with_the_same_name_are_told_apart(self):
        twin = self.person('twin', 'Maya Manager', 'Project Manager')
        response = self.save(project_manager_id=twin.pk)
        self.assertEqual(self.stored(), f'Maya Manager ({twin.email})')
        self.assertEqual(response.data['project_manager_user']['user_id'], twin.pk)

    def test_being_chosen_gives_no_access_membership_or_role(self):
        roles = set(UserRole.objects.values_list('pk', flat=True))
        self.assertEqual(self.save(project_manager_id=self.manager.pk).status_code, 200)
        self.assertFalse(ProjectMember.objects.filter(project=self.project).exists())
        self.assertFalse(AIWorkspaceMember.objects.filter(workspace=self.workspace).exists())
        self.assertEqual(set(UserRole.objects.values_list('pk', flat=True)), roles)
        self.assertEqual(self.client_for(self.manager).get(self.url).status_code, 404)

    def test_a_viewer_cannot_list_or_change(self):
        ProjectMember.objects.create(project=self.project, user=self.engineer, role='viewer')
        viewer = self.client_for(self.engineer)
        self.assertEqual(viewer.get(self.url).status_code, 200)
        self.assertEqual(viewer.get(f'{self.url}project-managers/').status_code, 403)
        self.assertEqual(viewer.patch(f'{self.url}info/', {'project_manager_id': self.manager.pk}, format='json').status_code, 403)

    def import_naming(self, name):
        import openpyxl
        book = openpyxl.Workbook()
        book.active.title = 'Register'
        book.active.append(['Doc ID', 'Discipline', 'Deliverable', 'Status'])
        book.active.append(['PRO-006', 'Process', 'P&IDs', 'IDC'])
        book.create_sheet('Project Info').append(['Project Manager', name])
        buffer = io.BytesIO()
        book.save(buffer)
        response = self.client.post(f'{self.url}import/', {'file': SimpleUploadedFile('r.xlsx', buffer.getvalue())}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_workbook_import_follows_the_same_rule(self):
        self.type_earlier('P. Manager')
        result = self.import_naming('Unknown Person')
        self.assertEqual((result['created'], self.stored()), (1, 'P. Manager'))
        self.assertIn('Unknown Person', result['project_manager_notice'])
        self.assertEqual(self.import_naming('P. Manager')['project_manager_notice'], '')
        self.assertEqual(self.import_naming('  maya   manager ')['project_manager_notice'], '')
        self.assertEqual(self.stored(), 'Maya Manager')
