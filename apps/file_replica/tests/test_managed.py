"""RADAI-managed project files: setup from the standard, automatic trigger, file manager, access."""

import io
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.core.project_models import Project, ProjectMember
from apps.file_replica import managed
from apps.file_replica.models import (ReplicaAccessGrant, ReplicaChange, ReplicaEntry, ReplicaScope, ReplicaSource,
                                      ReplicaVersion)
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.module_actions import ensure_module_actions

BASE = '/api/v1/file-replica/'
FOLDERS = ['1. Contract & Commercial', '2. Project Management', '2. Project Management/Logs',
           '2. Project Management/Templates', '4. Client Input Data', '5. Engineering', '5. Engineering/5.1 Process',
           '5. Engineering/5.1 Process/00 Templates', '5. Engineering/5.3 Piping', '9. Archive']


def register_template():
    book = Workbook()
    book.active.title = 'Register'
    info = book.create_sheet('Project Info')
    info['A3'], info['A4'], info['A5'], info['A8'] = 'Project No', 'Project Name', 'Client', 'Date'
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def standard_files():
    csv_text = 'Path\r\n' + '\r\n'.join(path.replace('/', '\\') for path in FOLDERS) + '\r\n'
    return {
        '_Setup/Folder Structure.csv': csv_text.encode('utf-8-sig'),
        '_Setup/Deliverables Register Template.xlsx': register_template(),
        '_Setup/Templates/Action Log.xlsx': b'action-log',
        '_Setup/Templates/Risk Register.xlsx': b'risk-register',
        'Standard Templates/5.1 Process/HMB Template.xlsx': b'hmb',
        'Standard Templates/5.1 Process/README.md': b'readme',
        'Standard Templates/Common/MoM Template.docx': b'mom',
        'Documentation/Filing Matrix.xlsx': b'filing',
        '_Setup/source/build.py': b'not imported',
    }


class ManagedFilesBase(TestCase):
    """Shared users, storage and a standard for managed-file tests (no tests of its own)."""
    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name='Managed files', code='managed-files-tests')
        cls.admin_role = Role.objects.create(name='Managed admin', code='admin', level=2)
        cls.operator_role = Role.objects.create(name='Managed operator', code='managed-operator', level=4)
        module, _ = Module.objects.get_or_create(code='project_control', defaults={'name': 'Project Control'})
        module.is_active = True
        module.save(update_fields=['is_active'])
        ensure_module_actions(Module, Permission, module_ids=[module.pk])
        RoleModule.objects.get_or_create(role=cls.operator_role, module=module)
        for permission in module.permissions.filter(action__in=['read', 'export', 'create', 'update'], is_active=True):
            RolePermission.objects.get_or_create(role=cls.operator_role, permission=permission)
        cls.admin = cls.make_user('managed-admin', cls.admin_role)
        cls.owner = cls.make_user('managed-owner', cls.operator_role)
        cls.editor = cls.make_user('managed-editor', cls.operator_role)
        cls.viewer = cls.make_user('managed-viewer', cls.operator_role)
        cls.outsider = cls.make_user('managed-outsider', cls.operator_role)

    @classmethod
    def make_user(cls, name, role):
        user = get_user_model().objects.create_user(username=name, email=name + '@example.test')
        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': cls.organization})
        UserRole.objects.filter(user_profile=profile).delete()
        UserRole.objects.create(user_profile=profile, role=role)
        return user

    @staticmethod
    def client_for(user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(AccessToken.for_user(user)))
        return client

    def setUp(self):
        cache.clear()
        temporary = tempfile.TemporaryDirectory(prefix='radai-managed-')
        self.addCleanup(temporary.cleanup)
        override = override_settings(FILE_REPLICA_ROOT=temporary.name)
        override.enable()
        self.addCleanup(override.disable)
        storage = patch.object(ReplicaVersion._meta.get_field('file'), 'storage', FileSystemStorage(location=temporary.name))
        storage.start()
        self.addCleanup(storage.stop)
        managed.import_standard(standard_files())

    def make_project(self, code='7300999', name='Offshore: H2/Test'):
        with self.captureOnCommitCallbacks(execute=True):
            return Project.objects.create(code=code, name=name, owner=self.owner, client_name='ADNOC')

    def paths(self, scope):
        return set(ReplicaEntry.objects.filter(scope=scope, deleted_at=None).values_list('relative_path', flat=True))


class ManagedProjectFileTests(ManagedFilesBase):

    # ---------------------------------------------------------------- setup

    def test_new_project_is_set_up_automatically_like_new_project_ps1(self):
        project = self.make_project()
        scope = managed.project_scope(project)
        self.assertIsNotNone(scope)
        root = '7300999 Offshore- H2-Test'  # ':' and '/' replaced as New-Project.ps1 does
        self.assertEqual(scope.relative_path, root)
        self.assertEqual(scope.setup_status, 'completed')
        self.assertTrue(scope.access_enabled)
        paths = self.paths(scope)
        for folder in FOLDERS:
            self.assertIn(f'{root}/{folder}', paths)
        expected_files = {
            f'{root}/2. Project Management/7300999 Deliverables Register.xlsx',
            f'{root}/2. Project Management/Filing Matrix.xlsx',
            f'{root}/2. Project Management/Logs/7300999 Action Log.xlsx',
            f'{root}/2. Project Management/Logs/7300999 Risk Register.xlsx',
            f'{root}/5. Engineering/5.1 Process/00 Templates/HMB Template.xlsx',
            f'{root}/2. Project Management/Templates/MoM Template.docx',
            f'{root}/Project Info.txt',
        }
        self.assertTrue(expected_files <= paths, expected_files - paths)
        self.assertFalse(any(p.endswith('README.md') for p in paths))
        register = managed.get_entry(scope, f'{root}/2. Project Management/7300999 Deliverables Register.xlsx')
        sheet = load_workbook(io.BytesIO(managed.read_bytes(register)))['Project Info']
        self.assertEqual((sheet['B3'].value, sheet['B4'].value, sheet['B5'].value), ('7300999', 'Offshore: H2/Test', 'ADNOC'))
        info = managed.read_bytes(managed.get_entry(scope, f'{root}/Project Info.txt')).decode('utf-8-sig')
        self.assertIn('Project No   : 7300999', info)
        self.assertTrue(ReplicaChange.objects.filter(scope=scope, action='setup').exists())

    def test_setup_is_idempotent_and_never_overwrites(self):
        project = self.make_project()
        scope = managed.project_scope(project)
        info = managed.get_entry(scope, f'{scope.relative_path}/Project Info.txt')
        managed.put_file(scope, info.relative_path, b'edited by the team')
        before = ReplicaEntry.objects.filter(scope=scope).count()
        result = managed.setup_project(project)
        self.assertEqual((result['folders'], result['files']), (0, 0))
        self.assertEqual(ReplicaEntry.objects.filter(scope=scope).count(), before)
        self.assertEqual(managed.read_bytes(managed.get_entry(scope, info.relative_path)), b'edited by the team')
        self.assertEqual(ReplicaScope.objects.filter(source__purpose='projects', project=project).count(), 1)

    @override_settings(FILE_REPLICA_USE_DEFAULT_STANDARD=False)
    def test_no_standard_means_no_folder_and_project_creation_still_succeeds(self):
        ReplicaSource.objects.filter(purpose='standard').delete()
        project = self.make_project(code='7301000', name='No standard yet')
        self.assertIsNone(managed.project_scope(project))
        self.assertEqual(managed.setup_project(project)['status'], 'no_standard')

    def test_linked_ai_project_triggers_setup_once(self):
        from apps.core.ai_workspace_models import AIWorkspace
        with self.captureOnCommitCallbacks(execute=True):
            project = Project.objects.create(code='7301001', name='Linked later', owner=self.owner)
            ReplicaSource.objects.filter(purpose='standard').update(enabled=True)
        scope = managed.project_scope(project)
        ReplicaEntry.objects.filter(scope=scope).exclude(pk=managed.get_entry(scope, scope.relative_path).pk).delete()
        ReplicaScope.objects.filter(pk=scope.pk).update(setup_status='')
        with self.captureOnCommitCallbacks(execute=True):
            AIWorkspace.objects.create(name='Linked AI project', owner=self.owner, enterprise_project=project)
        self.assertIn(f'{scope.relative_path}/9. Archive', self.paths(scope))

    def test_management_commands_import_standard_and_backfill(self):
        with tempfile.TemporaryDirectory() as folder:
            for rel, data in standard_files().items():
                target = __import__('pathlib').Path(folder, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            call_command('import_project_setup_standard', folder, stdout=io.StringIO())
        with patch('apps.file_replica.signals._enabled', return_value=False), self.captureOnCommitCallbacks(execute=True):
            project = Project.objects.create(code='7301002', name='Backfilled', owner=self.owner)
        self.assertIsNone(managed.project_scope(project))
        call_command('setup_project_files', '--all', stdout=io.StringIO())
        self.assertEqual(managed.project_scope(project).setup_status, 'completed')

    # ---------------------------------------------------------------- file manager

    def test_admin_file_manager_versions_trash_and_audit(self):
        project = self.make_project()
        scope = managed.project_scope(project)
        root = scope.relative_path
        admin = self.client_for(self.admin)
        folder = admin.post(BASE + 'entries/folder/', {'scope': str(scope.pk), 'parent_path': root, 'name': 'Site Photos'}, format='json')
        self.assertEqual(folder.status_code, 201, folder.data)
        for content in (b'first', b'second'):
            upload = admin.post(BASE + 'entries/upload/', {'scope': str(scope.pk), 'parent_path': f'{root}/Site Photos',
                                                          'file': SimpleUploadedFile('note.txt', content)}, format='multipart')
            self.assertEqual(upload.status_code, 201, upload.data)
        entry = managed.get_entry(scope, f'{root}/Site Photos/note.txt')
        self.assertEqual(entry.versions.count(), 2)
        first = entry.versions.get(number=1)
        restored = admin.post(BASE + f'entries/{entry.pk}/restore-version/', {'version': str(first.pk)}, format='json')
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertEqual(managed.read_bytes(managed.get_entry(scope, entry.relative_path)), b'first')
        self.assertEqual(entry.versions.count(), 3)
        # Rename the folder: its file moves with it.
        renamed = admin.post(BASE + f'entries/{folder.data["id"]}/rename/', {'name': 'Photos'}, format='json')
        self.assertEqual(renamed.status_code, 200, renamed.data)
        self.assertIsNotNone(managed.get_entry(scope, f'{root}/Photos/note.txt'))
        # Move into another folder, then delete to trash and restore.
        moved = admin.post(BASE + f'entries/{folder.data["id"]}/move/', {'parent_path': f'{root}/9. Archive'}, format='json')
        self.assertEqual(moved.status_code, 200, moved.data)
        deleted = admin.post(BASE + f'entries/{folder.data["id"]}/delete/')
        self.assertEqual(deleted.data, {'deleted': 2})
        self.assertIsNone(managed.get_entry(scope, f'{root}/9. Archive/Photos/note.txt'))
        trash = admin.get(BASE + 'entries/', {'scope': str(scope.pk), 'trash': '1'})
        self.assertEqual({row['trashed_path'] for row in trash.data['results']},
                         {f'{root}/9. Archive/Photos', f'{root}/9. Archive/Photos/note.txt'})
        # The name is free again while the old one sits in the trash.
        self.assertEqual(admin.post(BASE + 'entries/folder/', {'scope': str(scope.pk), 'parent_path': f'{root}/9. Archive', 'name': 'Photos'}, format='json').status_code, 201)
        clash = admin.post(BASE + f'entries/{folder.data["id"]}/restore/')
        self.assertEqual(clash.status_code, 400)
        admin.post(BASE + f'entries/{managed.get_entry(scope, f"{root}/9. Archive/Photos").pk}/delete/')
        self.assertEqual(admin.post(BASE + f'entries/{folder.data["id"]}/restore/').data, {'restored': 2})
        self.assertEqual(managed.read_bytes(managed.get_entry(scope, f'{root}/9. Archive/Photos/note.txt')), b'first')
        audit = admin.get(BASE + f'scopes/{scope.pk}/audit/')
        actions = {row['action'] for row in audit.data}
        self.assertTrue({'setup', 'create_folder', 'upload', 'new_version', 'restore_version', 'rename', 'move', 'delete', 'restore'} <= actions)

    def test_project_root_cannot_be_deleted_or_renamed(self):
        scope = managed.project_scope(self.make_project())
        root = managed.get_entry(scope, scope.relative_path)
        admin = self.client_for(self.admin)
        self.assertEqual(admin.post(BASE + f'entries/{root.pk}/delete/').status_code, 400)
        self.assertEqual(admin.post(BASE + f'entries/{root.pk}/rename/', {'name': 'x'}, format='json').status_code, 400)

    # ---------------------------------------------------------------- access

    def test_access_viewers_editors_members_and_outsiders(self):
        project = self.make_project()
        ProjectMember.objects.create(project=project, user=self.viewer, role='viewer', is_active=True)
        scope = managed.project_scope(project)
        root = scope.relative_path
        admin = self.client_for(self.admin)
        grant = admin.post(BASE + f'scopes/{scope.pk}/access/', {'user': self.editor.pk, 'role': 'editor'}, format='json')
        self.assertEqual(grant.status_code, 201, grant.data)
        body = {'scope': str(scope.pk), 'parent_path': root, 'name': 'Team folder'}
        # Project member (default FILE_REPLICA_MEMBER_ACCESS='contributor'): can see and add, cannot rename or delete.
        viewer = self.client_for(self.viewer)
        listed = viewer.get(BASE + 'entries/', {'scope': str(scope.pk), 'parent_path': f'{root}/2. Project Management'})
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(any(row['name'] == 'Logs' for row in listed.data['results']))
        member_scope = viewer.get(BASE + f'scopes/{scope.pk}/').data
        self.assertEqual((member_scope['my_role'], member_scope['can_upload'], member_scope['can_edit']), ('contributor', True, False))
        client_docs = viewer.post(BASE + 'entries/upload/', {'scope': str(scope.pk), 'parent_path': f'{root}/4. Client Input Data',
                                                             'file': SimpleUploadedFile('Client spec.pdf', b'%PDF-1.4')}, format='multipart')
        self.assertEqual(client_docs.status_code, 201, client_docs.data)
        uploaded = client_docs.data[0]['id']
        self.assertEqual(viewer.post(BASE + f'entries/{uploaded}/rename/', {'name': 'x.pdf'}, format='json').status_code, 403)
        self.assertEqual(viewer.post(BASE + f'entries/{uploaded}/delete/').status_code, 403)
        self.assertEqual(viewer.get(BASE + f'scopes/{scope.pk}/audit/').status_code, 403)
        with override_settings(FILE_REPLICA_MEMBER_ACCESS='viewer'):
            self.assertEqual(viewer.post(BASE + 'entries/folder/', body, format='json').status_code, 403)
            self.assertFalse(viewer.get(BASE + f'scopes/{scope.pk}/').data['can_upload'])
        # A contributor grant works for someone who is not a project member.
        admin.post(BASE + f'scopes/{scope.pk}/access/', {'user': self.outsider.pk, 'role': 'contributor'}, format='json')
        self.assertEqual(self.client_for(self.outsider).get(BASE + f'scopes/{scope.pk}/').data['my_role'], 'contributor')
        admin.delete(BASE + f'scopes/{scope.pk}/access/{self.outsider.pk}/')
        # Granted editor (not a project member): can see and change.
        editor = self.client_for(self.editor)
        self.assertTrue(editor.get(BASE + f'scopes/{scope.pk}/').data['can_edit'])
        self.assertEqual(editor.post(BASE + 'entries/folder/', body, format='json').status_code, 201)
        # Editors cannot manage access; outsiders see nothing.
        self.assertEqual(editor.post(BASE + f'scopes/{scope.pk}/access/', {'user': self.outsider.pk}, format='json').status_code, 403)
        outsider = self.client_for(self.outsider)
        self.assertEqual(outsider.get(BASE + f'scopes/{scope.pk}/').status_code, 404)
        self.assertEqual(outsider.post(BASE + 'entries/folder/', body, format='json').status_code, 404)
        # Revoking removes access.
        self.assertEqual(admin.delete(BASE + f'scopes/{scope.pk}/access/{self.editor.pk}/').status_code, 204)
        self.assertEqual(editor.get(BASE + f'scopes/{scope.pk}/').status_code, 404)
        self.assertFalse(ReplicaAccessGrant.objects.filter(scope=scope).exists())

    def test_standard_is_admin_only_and_editable(self):
        std = managed.standard_scope()
        self.assertEqual(self.client_for(self.owner).get(BASE + f'scopes/{std.pk}/').status_code, 404)
        admin = self.client_for(self.admin)
        csv_entry = managed.get_entry(std, f'{std.relative_path}/{managed.FOLDER_CSV}')
        new_csv = ('Path\r\n' + '\r\n'.join(FOLDERS + ['10. Handover']) + '\r\n').encode()
        upload = admin.post(BASE + 'entries/upload/', {'scope': str(std.pk), 'parent_path': csv_entry.parent_path,
                                                      'file': SimpleUploadedFile('Folder Structure.csv', new_csv)}, format='multipart')
        self.assertEqual(upload.status_code, 201, upload.data)
        scope = managed.project_scope(self.make_project(code='7301003', name='After edit'))
        self.assertIn(f'{scope.relative_path}/10. Handover', self.paths(scope))
        overview = admin.get(BASE + 'managed/overview/')
        self.assertEqual(overview.status_code, 200)
        self.assertTrue(overview.data['standard']['ready'])
        self.assertEqual(self.client_for(self.owner).get(BASE + 'managed/overview/').status_code, 403)

    def test_server_mirror_folders_stay_read_only(self):
        source = ReplicaSource.objects.create(name='R drive', root_path=r'\\server\Projects', mode='mirror')
        scope = ReplicaScope.objects.create(source=source, relative_path='5900001 Old', path_key=managed.path_key('5900001 Old'))
        response = self.client_for(self.admin).post(BASE + 'entries/folder/', {'scope': str(scope.pk), 'parent_path': '5900001 Old', 'name': 'x'}, format='json')
        self.assertEqual(response.status_code, 403)


def pid_pdf(*lines):
    """A one-page PDF whose embedded text holds the given strings (like a CAD-exported P&ID)."""
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    pdf = canvas.Canvas(out)
    for index, text in enumerate(lines):
        pdf.drawString(40, 800 - index * 20, text)
    pdf.save()
    return out.getvalue()


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class ProjectAutomationTests(ManagedFilesBase):
    """Draft line list from the project's P&IDs, started by a person (e.g. from RAD Intelligence chat)."""

    def upload_pid(self, scope, name, content):
        managed.put_file(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-006 P&IDs/{name}', content)

    def test_line_list_any_format_revisions_archive_and_access(self):
        from apps.file_replica.models import ReplicaJob
        project = self.make_project(code='5900738', name='Das Island')
        scope = managed.project_scope(project)
        root = scope.relative_path
        for folder in ('5. Engineering/5.1 Process/PRO-006 P&IDs', '5. Engineering/5.1 Process/PRO-010 Line List'):
            managed.ensure_folder(scope, f'{root}/{folder}')
        self.upload_pid(scope, 'A-1602.pdf', pid_pdf('16"-PG-5140-031440-X-N FROM SAHIL', '4"-D-5667-017011-Y-N',
                                                     'REFER TO 30-99-00-0103-1'))
        self.upload_pid(scope, 'B-0021.pdf', pid_pdf('10"-SG-AC3N-8133 TO V-806', '16"-PG-5140-031440-X-N'))
        owner = self.client_for(self.owner)  # project owner = contributor by default
        # No AI key answers here: the drawing text is kept and the run says it was not AI-checked.
        from unittest.mock import patch as mock_patch
        no_key = mock_patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=RuntimeError('no key'))
        no_key.start()
        self.addCleanup(no_key.stop)
        started = owner.post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list'}, format='json')
        self.assertEqual(started.status_code, 201, started.data)
        job = ReplicaJob.objects.get(pk=started.data['id'])
        self.assertEqual(job.status, 'completed', job.error)
        self.assertEqual((job.result['revision'], job.result['lines']), ('A', 3))
        self.assertEqual({p['method'] for p in job.result['pids']}, {'embedded text (no AI check: no AI model answered)'})
        out = f'{root}/5. Engineering/5.1 Process/PRO-010 Line List'
        book = load_workbook(io.BytesIO(managed.read_bytes(managed.get_entry(scope, f'{out}/5900738-PRO-010-A_Line List (DRAFT).xlsx'))))
        rows = list(book['Line List'].iter_rows(min_row=2, values_only=True))
        by_tag = {row[3]: row for row in rows}
        self.assertEqual(set(by_tag), {'16"-PG-5140-031440-X-N', '4"-D-5667-017011-Y-N', '10"-SG-AC3N-8133'})
        shared = by_tag['16"-PG-5140-031440-X-N']
        self.assertEqual((shared[1], shared[7], shared[8], shared[9]), ('A-1602.pdf, B-0021.pdf', '5140', '031440', 'X-N'))
        self.assertIn('Basis & Summary', book.sheetnames)
        self.assertIsNotNone(managed.get_entry(scope, f'{out}/5900738-PRO-010-A_Line List Summary.xlsx'))
        # A second run is revision B; revision A moves to the archive.
        again = owner.post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list', 'params': {'pids': ['A-1602.pdf']}}, format='json')
        job = ReplicaJob.objects.get(pk=again.data['id'])
        self.assertEqual((job.result['revision'], job.result['lines']), ('B', 2))
        self.assertIsNotNone(managed.get_entry(scope, f'{root}/9. Archive/5900738-PRO-010-A_Line List (DRAFT).xlsx'))
        self.assertIsNone(managed.get_entry(scope, f'{out}/5900738-PRO-010-A_Line List (DRAFT).xlsx'))
        self.assertEqual(owner.get(BASE + f'jobs/{job.pk}/').data['status'], 'completed')
        # Viewers cannot start jobs; outsiders cannot see them.
        with override_settings(FILE_REPLICA_MEMBER_ACCESS='viewer'):
            self.assertEqual(owner.post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list'}, format='json').status_code, 403)
        self.assertEqual(self.client_for(self.outsider).get(BASE + f'jobs/{job.pk}/').status_code, 404)
        self.assertEqual(owner.post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'delete_everything'}, format='json').status_code, 400)

    def test_chosen_model_reads_every_drawing_and_is_checked_against_the_menu(self):
        from unittest.mock import patch as mock_patch
        from apps.file_replica.models import ReplicaJob
        project = self.make_project(code='5900741', name='Model choice')
        scope = managed.project_scope(project)
        managed.ensure_folder(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-006 P&IDs')
        self.upload_pid(scope, 'C-0001.pdf', pid_pdf('10"-SG-AC3N-8133 TO V-806'))
        menu = ([{'provider': 'anthropic', 'model_id': 'claude-opus-test', 'label': 'Claude Opus'}], [], False)
        seen = {}

        def fake_vision(data, provider, key, model=None):
            seen.update(provider=provider, model=model)
            return {'model': model, 'tags': [{'tag': '10"-SG-AC3N-8133'}, {'tag': '2"-FL-AC6N-8726'}], 'token_usage': {}}
        owner = self.client_for(self.owner)
        with mock_patch('apps.core.ai_workspace_views.conversation_models', return_value=menu), \
                mock_patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=fake_vision):
            refused = owner.post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list',
                                                  'params': {'model': {'provider': 'openai', 'model_id': 'gpt-x'}}}, format='json')
            self.assertEqual(refused.status_code, 400)       # not in this person's model menu
            started = owner.post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list',
                                                  'params': {'model': {'provider': 'anthropic', 'model_id': 'claude-opus-test'}}}, format='json')
        self.assertEqual(started.status_code, 201, started.data)
        job = ReplicaJob.objects.get(pk=started.data['id'])
        self.assertEqual(job.status, 'completed', job.error)
        self.assertEqual(seen, {'provider': 'claude', 'model': 'claude-opus-test'})  # the chosen model, not a default
        self.assertEqual(job.result['pids'][0]['method'], 'drawing text + AI vision (claude-opus-test)')
        out = f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-010 Line List'
        book = load_workbook(io.BytesIO(managed.read_bytes(managed.get_entry(scope, f'{out}/5900741-PRO-010-A_Line List (DRAFT).xlsx'))))
        rows = {row[3]: row for row in book['Line List'].iter_rows(min_row=2, values_only=True)}
        self.assertEqual((rows['10"-SG-AC3N-8133'][15], rows['10"-SG-AC3N-8133'][17]), ('Confirmed twice', 'drawing text + claude-opus-test'))
        self.assertEqual(rows['2"-FL-AC6N-8726'][15], 'Verify')

    def test_auto_cross_checks_drawing_text_with_an_ai_model(self):
        from unittest.mock import patch as mock_patch
        from apps.file_replica.models import ReplicaJob
        project = self.make_project(code='5900742', name='Auto check')
        scope = managed.project_scope(project)
        managed.ensure_folder(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-006 P&IDs')
        self.upload_pid(scope, 'D-0001.pdf', pid_pdf('10"-SG-AC3N-8133 TO V-806'))
        calls = []

        def fake_vision(data, provider, key, model=None):
            calls.append(provider)
            if provider == 'claude':
                raise RuntimeError('no key')
            return {'model': 'gpt-vision', 'tags': [{'tag': '10"-SG-AC3N-8133'}], 'token_usage': {}}
        with mock_patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=fake_vision):
            started = self.client_for(self.owner).post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list'}, format='json')
        job = ReplicaJob.objects.get(pk=started.data['id'])
        self.assertEqual(job.status, 'completed', job.error)
        self.assertEqual(calls, ['claude', 'openai'])  # the next provider's key is used when one is missing
        self.assertEqual(job.result['pids'][0]['method'], 'drawing text + AI vision (gpt-vision)')

    def test_project_key_reads_drawings_and_stopped_ocr_is_reported(self):
        from unittest.mock import patch as mock_patch
        from apps.core.ai_consumer_clients import provider_api_key
        from apps.file_replica.models import ReplicaJob
        project = self.make_project(code='5900743', name='Own key')
        scope = managed.project_scope(project)
        managed.ensure_folder(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-006 P&IDs')
        self.upload_pid(scope, 'E-0001.pdf', pid_pdf('TITLE BLOCK ONLY'))
        used = []

        def rejected(data, provider, key, model=None):
            if provider == 'claude':
                used.append(provider_api_key('claude'))
            raise RuntimeError('rejected')

        def stopped(data, found, deadline=None):
            self.assertIsNotNone(deadline)
            return False
        with mock_patch('apps.ai_budget.hooks.dedicated_keys', return_value={'anthropic': 'synthetic-project-key'}),                 mock_patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=rejected),                 mock_patch('apps.pid_checker_v2.services.line_tag_extractor._extract_via_ocr', side_effect=stopped):
            started = self.client_for(self.owner).post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list'}, format='json')
        job = ReplicaJob.objects.get(pk=started.data['id'])
        self.assertEqual(used, ['synthetic-project-key'])
        self.assertIn('INCOMPLETE: stopped after 15 minutes', job.result['pids'][0]['method'])

    def test_line_list_without_pids_is_refused_clearly(self):
        scope = managed.project_scope(self.make_project(code='5900739', name='Empty'))
        response = self.client_for(self.admin).post(BASE + 'jobs/', {'scope': str(scope.pk), 'kind': 'line_list'}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_chat_gets_folder_index_file_text_and_action_rules(self):
        from apps.core.ai_project_files import project_file_context
        from apps.core.ai_workspace_models import AIWorkspace
        project = self.make_project(code='5900740', name='Chat project')
        scope = managed.project_scope(project)
        managed.ensure_folder(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-006 P&IDs')
        self.upload_pid(scope, 'P16093-1602_P&ID.pdf', pid_pdf('4"-VG-5345-011503-X-N', 'PIG RECEIVER'))
        workspace = AIWorkspace.objects.create(name='AI project', owner=self.owner, enterprise_project=project)
        context = project_file_context(self.owner, workspace, 'extract the line numbers from the P&ID')
        self.assertIn('P16093-1602_P&ID.pdf', context['text'])
        self.assertIn('4"-VG-5345-011503-X-N', context['text'])  # the P&ID's text was read
        self.assertIn('radai_action', context['domain_prompt'])
        self.assertEqual(context['sources'][0]['kind'], 'project_file')
        # Someone without access to the folder gets nothing from it.
        stranger = AIWorkspace.objects.create(name='Other', owner=self.outsider, enterprise_project=project)
        self.assertIsNone(project_file_context(self.outsider, stranger, 'what files are there'))


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class DefaultStandardTests(ManagedFilesBase):
    """A new installation (e.g. production) has no imported standard: the bundled one is used automatically."""

    def setUp(self):
        super().setUp()
        ReplicaSource.objects.filter(purpose='standard').delete()  # as on a fresh installation

    def test_new_project_gets_the_real_standard_without_any_import(self):
        project = self.make_project(code='5901234', name='The sample project')
        scope = managed.project_scope(project)
        self.assertEqual(scope.setup_status, 'completed')
        folders = ReplicaEntry.objects.filter(scope=scope, is_directory=True).count() - 1
        self.assertEqual(folders, 377)  # the bundled Project Setup Tool folder list
        self.assertIsNotNone(managed.get_entry(scope, f'{scope.relative_path}/2. Project Management/5901234 Deliverables Register.xlsx'))
        self.assertEqual(ReplicaEntry.objects.filter(scope=scope, is_directory=False).count(), 9)

    def test_admin_imports_standard_from_zip_or_built_in_and_sets_up_all(self):
        import zipfile
        admin = self.client_for(self.admin)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            for rel, data in standard_files().items():
                archive.writestr(f'Project Setup Tool/{rel}', data)
        buffer.seek(0)
        upload = SimpleUploadedFile('Project Setup Tool.zip', buffer.read(), content_type='application/zip')
        response = admin.post(BASE + 'managed/standard/import/', {'file': upload}, format='multipart')
        self.assertEqual((response.status_code, response.data['folders']), (200, len(FOLDERS)), response.data)
        self.assertEqual(self.client_for(self.owner).post(BASE + 'managed/standard/import/', {'source': 'default'}, format='json').status_code, 403)
        built_in = admin.post(BASE + 'managed/standard/import/', {'source': 'default'}, format='json')
        self.assertEqual((built_in.status_code, built_in.data['folders']), (200, 377))
        bad = admin.post(BASE + 'managed/standard/import/', {'file': SimpleUploadedFile('x.zip', b'not a zip')}, format='multipart')
        self.assertEqual(bad.status_code, 400)
        # Existing projects without a folder are set up in one go.
        with patch('apps.file_replica.signals._enabled', return_value=False), self.captureOnCommitCallbacks(execute=True):
            later = Project.objects.create(code='5901300', name='Older project', owner=self.owner)
        self.assertIsNone(managed.project_scope(later))
        queued = admin.post(BASE + 'managed/setup-all/')
        self.assertGreaterEqual(queued.data['queued'], 1)
        self.assertEqual(managed.project_scope(later).setup_status, 'completed')


class PlacementAndAdvisorTests(DefaultStandardTests):
    """Where files belong, and the project's next best actions, on a project set up from the real standard."""

    def test_upload_placement_advice(self):
        project = self.make_project(code='5901235', name='Placement')
        scope = managed.project_scope(project)
        names = ['5901235-PRO-006-B_P&IDs.pdf', 'Draft PRO-010 line list.xlsx', 'Cable Schedule v2.xlsx', 'MoM KOM.pdf',
                 'Client BOD rev2.pdf', 'holiday photo.jpg']
        response = self.client_for(self.owner).post(BASE + f'scopes/{scope.pk}/placement/', {'names': names}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        folder = {name: (row or {}).get('folder') for name, row in response.data['suggestions'].items()}
        self.assertEqual(folder['5901235-PRO-006-B_P&IDs.pdf'], '8. Deliverables & Transmittals/5.1 Process')
        self.assertEqual(folder['Draft PRO-010 line list.xlsx'], '5. Engineering/5.1 Process/PRO-010 Line List')
        self.assertEqual(response.data['suggestions']['Draft PRO-010 line list.xlsx']['rename'], '5901235-PRO-010-<Rev>_Line List.xlsx')
        self.assertEqual(folder['Cable Schedule v2.xlsx'], '5. Engineering/5.4 Electrical/ELE-019 Cable Schedule')
        self.assertEqual(folder['MoM KOM.pdf'], '2. Project Management/Meetings (MoM)')
        self.assertEqual(folder['Client BOD rev2.pdf'], '4. Client Input Data')
        self.assertIsNone(folder['holiday photo.jpg'])
        self.assertEqual(self.client_for(self.outsider).post(BASE + f'scopes/{scope.pk}/placement/', {'names': names}, format='json').status_code, 404)

    def test_next_best_actions(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.project_control.recommendations import build
        from apps.project_control.register_service import seed_from_standard, update_row
        project = self.make_project(code='5901236', name='Advisor')
        scope = managed.project_scope(project)
        seed_from_standard(project, self.owner)
        past = (timezone.localdate() - timedelta(days=4)).isoformat()
        update_row(project, 'PRO-001', {'planned_finish': past, 'status': 'in_progress', 'responsible': 'A. Engineer'}, self.owner)
        managed.put_file(scope, f'{scope.relative_path}/Draft PRO-010 line list.xlsx', b'x')       # loose in the root
        managed.put_file(scope, f'{scope.relative_path}/4. Client Input Data/Client BOD.pdf', b'x')  # Process BOD received
        result = build(project)
        kinds = {item['kind'] for item in result['items']}
        self.assertIn('late', kinds)
        late = next(item for item in result['items'] if item['kind'] == 'late')
        self.assertTrue(late['title'].startswith('PRO-001 Process Design Basis is 4 days late'))
        self.assertTrue(late['path'].endswith('5. Engineering/5.1 Process/PRO-001 Process Design Basis'))
        move = next(item for item in result['items'] if item['kind'] == 'misplaced')
        self.assertTrue(move['path'].endswith('PRO-010 Line List') and move['entry_id'])
        inputs = next(item for item in result['items'] if item['kind'] == 'input')
        missing = {row['label'] for row in inputs['checklist']}
        self.assertNotIn('Basis of Design / design basis data', missing)   # the BOD file was recognised
        self.assertIn('Topographic and geotechnical survey', missing)
        self.assertLess(result['score'], 85)


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class ChatKnowledgeTests(ManagedFilesBase):
    """Knowledge lives in the project folder: files pinned "Use in chat", one copy, one version history."""

    def test_pin_use_in_chat_and_chat_reads_pinned_files(self):
        from apps.core.ai_project_files import knowledge_folder, project_file_context
        from apps.core.ai_workspace_models import AIWorkspace
        project = self.make_project(code='5900750', name='Knowledge')
        scope = managed.project_scope(project)
        entry, _ = managed.put_file(scope, f'{scope.relative_path}/4. Client Input Data/Design Basis.txt',
                                    b'Design pressure 49 barg. Ambient 50 degC. Client standard DEP 31.38.')
        owner = self.client_for(self.owner)
        url = BASE + f'entries/{entry.pk}/chat/'
        self.assertEqual(self.client_for(self.outsider).post(url, {'use_in_chat': True}, format='json').status_code, 404)
        self.assertEqual(owner.post(url, {'use_in_chat': 'yes'}, format='json').status_code, 400)
        response = owner.post(url, {'use_in_chat': True}, format='json')
        self.assertEqual((response.status_code, response.data['use_in_chat']), (200, True))
        listed = owner.get(BASE + 'entries/', {'scope': str(scope.pk), 'use_in_chat': '1'}).data
        self.assertEqual([row['name'] for row in listed['results']], ['Design Basis.txt'])
        workspace = AIWorkspace.objects.create(name='AI', owner=self.owner, enterprise_project=project)
        context = project_file_context(self.owner, workspace, 'what is the weather')  # unrelated question
        self.assertIn('PROJECT KNOWLEDGE', context['cache_prefix'])                  # pinned text is always there
        self.assertIn('Design pressure 49 barg', context['cache_prefix'])
        self.assertTrue(any(source.get('pinned') for source in context['sources']))
        self.assertEqual(knowledge_folder(self.owner, workspace)['folder'], '4. Client Input Data')
        with override_settings(AI_KNOWLEDGE_USE_PROJECT_FILES=False):
            self.assertIsNone(knowledge_folder(self.owner, workspace))
        owner.post(url, {'use_in_chat': False}, format='json')
        self.assertNotIn('PROJECT KNOWLEDGE', project_file_context(self.owner, workspace, 'x')['cache_prefix'])

    def test_move_knowledge_command(self):
        from django.core.files.base import ContentFile
        from apps.core.ai_workspace_models import AIWorkspace, AIWorkspaceDocument
        project = self.make_project(code='5900751', name='Move')
        scope = managed.project_scope(project)
        linked = AIWorkspace.objects.create(name='Linked', owner=self.owner, enterprise_project=project)
        alone = AIWorkspace.objects.create(name='Alone', owner=self.owner)
        docs = []
        for workspace, version, body in ((linked, 1, b'old basis'), (linked, 2, b'new basis'), (alone, 1, b'general')):
            doc = AIWorkspaceDocument(workspace=workspace, name='Basis.txt', version=version, uploaded_by=self.owner, status='ready')
            doc.file.save('basis.txt', ContentFile(body), save=True)
            docs.append(doc)
        self.addCleanup(lambda: [d.file.delete(save=False) for d in docs])
        out = io.StringIO()
        call_command('move_knowledge_to_project_files', stdout=out)            # dry run
        self.assertIn('1 file(s) would move', out.getvalue())
        self.assertIsNone(managed.get_entry(scope, f'{scope.relative_path}/4. Client Input Data/Basis.txt'))
        call_command('move_knowledge_to_project_files', '--apply', stdout=io.StringIO())
        entry = managed.get_entry(scope, f'{scope.relative_path}/4. Client Input Data/Basis.txt')
        self.assertTrue(entry.use_in_chat)
        self.assertEqual(managed.read_bytes(entry), b'new basis')               # the latest Knowledge version
        self.assertFalse(AIWorkspaceDocument.objects.filter(workspace=linked, archived_at__isnull=True).exists())
        self.assertTrue(AIWorkspaceDocument.objects.filter(workspace=alone, archived_at__isnull=True).exists())  # no folder: stays
        self.assertEqual(AIWorkspaceDocument.objects.filter(workspace=linked).count(), 2)  # archived, not deleted
        self.assertTrue(scope.changes.filter(action='knowledge_move').exists())
        call_command('move_knowledge_to_project_files', '--apply', stdout=io.StringIO())  # nothing left to move
        self.assertEqual(scope.changes.filter(action='knowledge_move').count(), 1)


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class GovernanceAlignmentTests(ManagedFilesBase):
    """Project file work shows in the organization audit log; Auto drawing readers follow the approved models."""

    def test_file_changes_reach_the_organization_audit_log(self):
        from apps.rbac.models import AuditLog
        project = self.make_project(code='5900760', name='Audit')
        scope = managed.project_scope(project)
        entry, _ = managed.put_file(scope, f'{scope.relative_path}/3. Correspondence/Incoming/Letter.pdf', b'%PDF-1.4 x',
                                    actor=self.owner)
        row = AuditLog.objects.filter(resource_type='ProjectFile', resource_id=entry.pk).first()
        self.assertIsNotNone(row)
        self.assertEqual((row.action, row.user_id, row.metadata['project_files_action']), ('file_upload', self.owner.pk, 'upload'))
        self.client_for(self.owner).post(BASE + f'entries/{entry.pk}/chat/', {'use_in_chat': True}, format='json')
        self.assertTrue(AuditLog.objects.filter(resource_id=entry.pk, metadata__project_files_action='chat_pin',
                                                action='update').exists())
        with override_settings(FILE_REPLICA_AUDIT_TO_ORG_LOG=False):
            managed.put_file(scope, f'{scope.relative_path}/3. Correspondence/Incoming/Other.pdf', b'%PDF-1.4 y', actor=self.owner)
        self.assertFalse(AuditLog.objects.filter(resource_repr__endswith='Other.pdf').exists())

    def test_auto_readers_follow_the_approved_model_list(self):
        from types import SimpleNamespace
        from apps.file_replica.automation import auto_attempts, config
        cfg = config('line_list')
        job = SimpleNamespace(requested_by=self.owner)
        with patch('apps.enterprise.enforcement.active_policy', return_value=None):
            self.assertEqual(auto_attempts(cfg, job), [('claude', None), ('openai', None), ('gemini', None)])
        approved = [{'provider': 'gemini', 'model_id': 'gemini-approved', 'label': 'Gemini'}]
        with patch('apps.enterprise.enforcement.active_policy', return_value={'allowed_chat_models': ['gemini-approved']}), \
                patch('apps.core.ai_workspace_views.chat_models', return_value=approved):
            self.assertEqual(auto_attempts(cfg, job), [('gemini', 'gemini-approved')])  # Claude/OpenAI not approved: skipped


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class ProjectListingTests(ManagedFilesBase):
    """Project Files lists projects created in RADAI only; synced records and placeholders stay out unless shown."""

    def test_synced_and_placeholder_projects_are_not_listed(self):
        real = self.make_project(code='5900770', name='Real project')
        synced = self.make_project(code='5900771', name='Synced')
        synced.tags = ['qhse-sync']
        synced.save()
        placeholder = self.make_project(code='AGR-1', name='Agreement project')
        placeholder.custom_fields = {'agreement_setup': 'True'}
        placeholder.save()
        admin = self.client_for(self.admin)
        overview = admin.get(BASE + 'managed/overview/').data
        codes = {row['code'] for row in overview['projects']}
        self.assertIn('5900770', codes)
        self.assertFalse({'5900771', 'AGR-1'} & codes)
        self.assertEqual(overview['hidden_count'], 2)
        everything = admin.get(BASE + 'managed/overview/', {'include_hidden': '1'}).data['projects']
        reasons = {row['code']: row['hidden_reason'] for row in everything}
        self.assertEqual((reasons['5900771'], reasons['AGR-1'], reasons['5900770']),
                         ('synced from QHSE', 'automatic placeholder', ''))
        # The project list members see follows the same rule; a linked AI project still finds its folder by id.
        managed.setup_project(synced, self.admin)
        listed = admin.get(BASE + 'scopes/', {'purpose': 'projects'}).data['results']
        self.assertNotIn(synced.pk, {row['project'] for row in listed})
        by_id = admin.get(BASE + 'scopes/', {'purpose': 'projects', 'project': synced.pk}).data['results']
        self.assertEqual([row['project'] for row in by_id], [synced.pk])
        self.assertTrue(real.pk)

    def test_admin_hides_and_shows_projects(self):
        test_project = self.make_project(code='001', name='Test Project_1')
        synced = self.make_project(code='5900772', name='Real but synced')
        synced.tags = ['qhse-sync']
        synced.save()
        admin = self.client_for(self.admin)
        self.assertEqual(self.client_for(self.owner).post(BASE + f'managed/projects/{test_project.pk}/visibility/',
                                                          {'hidden': True}, format='json').status_code, 403)
        hidden = admin.post(BASE + f'managed/projects/{test_project.pk}/visibility/', {'hidden': True}, format='json')
        self.assertEqual((hidden.status_code, hidden.data['hidden_reason']), (200, 'hidden by an administrator'))
        shown = admin.post(BASE + f'managed/projects/{synced.pk}/visibility/', {'hidden': False}, format='json')
        self.assertFalse(shown.data['hidden'])  # an administrator's choice wins over the sync rule
        codes = {row['code'] for row in admin.get(BASE + 'managed/overview/').data['projects']}
        self.assertNotIn('001', codes)
        self.assertIn('5900772', codes)

    def test_synced_projects_get_no_automatic_folder(self):
        from apps.core.project_models import Project
        synced = Project.objects.create(name='From QHSE', code='5900773', status='active', owner=self.owner, tags=['qhse-sync'])
        self.assertIsNone(managed.project_scope(synced))


class TeamFolderWithoutModuleGrantsTests(ManagedFilesBase):
    """A project's team uses its own managed folder without module-wide grants (File Storage, Project Control)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.plain_role = Role.objects.create(name='No modules', code='managed-plain', level=5)
        cls.member = cls.make_user('managed-plain-member', cls.plain_role)
        cls.stranger = cls.make_user('managed-plain-stranger', cls.plain_role)

    def test_member_browses_downloads_and_uploads_only_in_their_own_project(self):
        project = self.make_project()
        other = self.make_project(code='7300998', name='Other project')
        ProjectMember.objects.create(project=project, user=self.member, role='engineer', is_active=True)
        scope, other_scope = managed.project_scope(project), managed.project_scope(other)
        client = self.client_for(self.member)
        found = client.get(BASE + 'scopes/', {'purpose': 'projects', 'project': project.pk})
        rows = found.data['results'] if isinstance(found.data, dict) else found.data
        self.assertEqual((found.status_code, len(rows)), (200, 1))
        mine = client.get(BASE + f'scopes/{scope.pk}/').data
        self.assertEqual((mine['can_upload'], mine['can_edit']), (True, False))
        listed = client.get(BASE + 'entries/', {'scope': str(scope.pk), 'parent_path': scope.relative_path})
        self.assertEqual(listed.status_code, 200)
        upload = client.post(BASE + 'entries/upload/', {'scope': str(scope.pk), 'parent_path': f'{scope.relative_path}/4. Client Input Data',
                                                        'file': SimpleUploadedFile('Spec.pdf', b'%PDF-1.4')}, format='multipart')
        self.assertEqual(upload.status_code, 201, upload.data)
        self.assertEqual(client.get(BASE + f"entries/{upload.data[0]['id']}/download/").status_code, 200)
        # Still closed: other projects, the full project list, folder administration.
        self.assertIn(client.get(BASE + f'scopes/{other_scope.pk}/').status_code, (403, 404))
        self.assertEqual(client.get(BASE + 'scopes/', {'purpose': 'projects'}).status_code, 403)
        self.assertEqual(client.get(BASE + f'scopes/{scope.pk}/audit/').status_code, 403)
        self.assertEqual(self.client_for(self.stranger).get(BASE + f'scopes/{scope.pk}/').status_code, 403)

    @override_settings(FILE_REPLICA_TEAM_ACCESS_WITHOUT_MODULE=False)
    def test_switching_team_access_off_restores_the_module_grant(self):
        project = self.make_project()
        ProjectMember.objects.create(project=project, user=self.member, role='engineer', is_active=True)
        scope = managed.project_scope(project)
        self.assertEqual(self.client_for(self.member).get(BASE + f'scopes/{scope.pk}/').status_code, 403)
