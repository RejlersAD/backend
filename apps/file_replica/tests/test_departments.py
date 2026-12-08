"""Which departments a project's folder gets: chosen at creation, changed later."""

from django.test import override_settings

from apps.core.project_models import Project, ProjectMember
from apps.file_replica import departments, managed
from apps.file_replica.models import ReplicaChange, ReplicaSource
from apps.file_replica.tests.test_managed import BASE, FOLDERS, ManagedFilesBase, standard_files

PROCESS, PIPING = '5.1 Process', '5.3 Piping'
ALL = [*FOLDERS, '5. Engineering/5.3 Piping/PIP-001 Plot Plan', '8. Deliverables & Transmittals/5.1 Process',
       '8. Deliverables & Transmittals/5.3 Piping', '8. Deliverables & Transmittals/Transmittals']


class DepartmentTests(ManagedFilesBase):
    def setUp(self):
        super().setUp()
        managed.import_standard({**standard_files(), '_Setup/Folder Structure.csv': ('Path\r\n' + '\r\n'.join(ALL)).encode()})

    def project(self, chosen=None, code='7400001'):
        fields = {'department': 'kept'} if chosen is None else {'department': 'kept', departments.FIELD: chosen}
        with self.captureOnCommitCallbacks(execute=True):
            project = Project.objects.create(code=code, name='Departments', owner=self.owner, custom_fields=fields)
        return project, managed.project_scope(project)

    def has(self, scope, path):
        return managed.get_entry(scope, f'{scope.relative_path}/{path}') is not None

    def post(self, user, scope, names):
        return self.client_for(user).post(f'{BASE}scopes/{scope.pk}/departments/', {'departments': names}, format='json')

    def test_new_project_gets_only_the_chosen_departments(self):
        project, scope = self.project([PIPING])
        self.assertTrue(self.has(scope, '5. Engineering/5.3 Piping/PIP-001 Plot Plan'))
        self.assertTrue(self.has(scope, '8. Deliverables & Transmittals/5.3 Piping'))
        self.assertTrue(self.has(scope, '8. Deliverables & Transmittals/Transmittals'))
        self.assertTrue(self.has(scope, '9. Archive'))
        self.assertFalse(self.has(scope, '5. Engineering/5.1 Process'))
        self.assertFalse(self.has(scope, '8. Deliverables & Transmittals/5.1 Process'))
        self.assertEqual(managed.setup_project(project)['folders'], 0)  # running setup again keeps the choice

    def test_no_or_unusable_choice_means_every_department(self):
        for index, value in enumerate([None, [], ['9.9 Gone'], 'Piping', [3]]):
            _, scope = self.project(value, code=f'740010{index}')
            self.assertTrue(self.has(scope, '5. Engineering/5.1 Process') and self.has(scope, '5. Engineering/5.3 Piping'), value)

    def test_choice_survives_a_renamed_department(self):
        self.assertEqual(departments.chosen(Project(custom_fields={departments.FIELD: ['5.3 Piping']}),
                                            ['5.1 Process', '5.3 Piping & Layout']), ['5.3 Piping & Layout'])

    def test_owner_adds_and_removes_departments_later(self):
        project, scope = self.project([PIPING])
        managed.trash(managed.get_entry(scope, f'{scope.relative_path}/9. Archive'))
        result = self.post(self.owner, scope, [PROCESS])
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual((result.data['added'], result.data['removed'], result.data['kept']), ([PROCESS], [PIPING], []))
        self.assertTrue(self.has(scope, '5. Engineering/5.1 Process/00 Templates/HMB Template.xlsx'))
        self.assertFalse(self.has(scope, '5. Engineering/5.3 Piping') or self.has(scope, '8. Deliverables & Transmittals/5.3 Piping'))
        self.assertFalse(self.has(scope, '9. Archive'))  # a common folder someone deleted is not brought back
        project.refresh_from_db()
        self.assertEqual(project.custom_fields, {'department': 'kept', departments.FIELD: [PROCESS]})
        self.assertTrue(ReplicaChange.objects.filter(scope=scope, action='departments', actor=self.owner).exists())
        # Standard templates alone do not hold a department; choosing every department clears the restriction.
        self.assertEqual(self.post(self.owner, scope, [PIPING]).data['removed'], [PROCESS])
        self.post(self.owner, scope, [PROCESS, PIPING])
        project.refresh_from_db()
        self.assertNotIn(departments.FIELD, project.custom_fields)

    def test_department_with_files_is_kept(self):
        project, scope = self.project()
        managed.put_file(scope, f'{scope.relative_path}/8. Deliverables & Transmittals/5.1 Process/issued.pdf', b'x')
        result = self.post(self.admin, scope, [PIPING])
        self.assertEqual((result.data['removed'], result.data['kept']), ([], [{'name': PROCESS, 'files': 1}]))
        self.assertTrue(self.has(scope, '5. Engineering/5.1 Process'))
        self.assertEqual({row['name']: row['files'] for row in result.data['departments']}, {PROCESS: 1, PIPING: 0})
        project.refresh_from_db()
        self.assertNotIn(departments.FIELD, project.custom_fields)

    def test_edited_template_counts_as_a_file(self):
        _, scope = self.project()
        managed.put_file(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/00 Templates/HMB Template.xlsx', b'edited')
        self.assertEqual(self.post(self.admin, scope, [PIPING]).data['kept'], [{'name': PROCESS, 'files': 1}])

    def test_who_may_choose(self):
        project, scope = self.project()
        ProjectMember.objects.create(project=project, user=self.viewer, role='engineer')
        ProjectMember.objects.create(project=project, user=self.editor, role='project_manager')
        self.assertEqual(self.post(self.viewer, scope, [PIPING]).status_code, 403)
        self.assertIn(self.post(self.outsider, scope, [PIPING]).status_code, (403, 404))
        self.assertEqual(self.post(self.editor, scope, [PIPING]).status_code, 200)
        for user, expected in ((self.viewer, False), (self.editor, True), (self.owner, True)):
            row = self.client_for(user).get(f'{BASE}scopes/{scope.pk}/').data
            self.assertIs(row['can_choose_departments'], expected)

    def test_bad_choices_are_refused(self):
        _, scope = self.project()
        for names in ([], None, ['9.9 Gone'], 'Piping'):
            self.assertEqual(self.post(self.admin, scope, names).status_code, 400, names)

    def test_administrator_setup_with_departments(self):
        project = Project.objects.create(code='7400002', name='Later', owner=self.owner)
        result = self.client_for(self.admin).post(f'{BASE}managed/projects/{project.pk}/setup/', {'departments': [PIPING]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(self.has(managed.project_scope(project), '5. Engineering/5.1 Process'))

    def test_catalogue(self):
        rows = self.client_for(self.outsider).get(BASE + 'managed/departments/')
        self.assertEqual(rows.status_code, 200)
        self.assertEqual([(row['name'], row['folders']) for row in rows.data['departments']], [(PROCESS, 3), (PIPING, 3)])
        self.assertEqual(rows.data['common_folders'], len(ALL) - 6)
        self.assertIn(self.client_class().get(BASE + 'managed/departments/').status_code, (401, 403))
        ReplicaSource.objects.filter(purpose='standard').delete()
        self.assertEqual(len(departments.catalogue()['departments']), 9)  # the bundled standard
        with override_settings(FILE_REPLICA_USE_DEFAULT_STANDARD=False):
            self.assertEqual(departments.catalogue()['departments'], [])
