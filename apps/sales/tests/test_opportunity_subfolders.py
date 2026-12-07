"""User-created subfolders inside the six standard opportunity folders."""
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from apps.rbac.models import RolePermission
from apps.sales.models import (Deal, OpportunityAuditEvent, OpportunityDocument, OpportunityFolder,
                               OpportunityWorkspaceUpload)
from apps.sales.opportunity_workspace import MAX_SUBFOLDER_DEPTH, delete_opportunity_with_workspace_guard
from apps.sales.tests.test_opportunity_workspace import CONFIG
from apps.sales.tests.test_private_attachments import PrivateFixtures


@override_settings(**CONFIG)
class RadaiSubfolderTests(PrivateFixtures, TestCase):
    def create(self, name, parent=None, key='proposal'):
        return self.api.post(self.url + f'folders/{key}/subfolders/',
                             {'storage': 'radai', 'name': name, **({'parent': parent} if parent else {})}, format='json')

    def listing(self, subfolder=None, key='proposal'):
        return self.api.get(self.url + f'folders/{key}/files/',
                            {'storage': 'radai', **({'subfolder': subfolder} if subfolder else {})})

    def test_create_nested_list_and_upload_into_subfolder(self):
        drafts = self.create('Drafts')
        self.assertEqual(drafts.status_code, 201, drafts.data)
        self.assertTrue(drafts.data['id'].startswith('radai-folder-'))
        self.assertEqual(drafts.data['path'], [{'id': drafts.data['id'], 'name': 'Drafts'}])
        nested = self.create('Rev 1', drafts.data['id'])
        self.assertEqual(nested.status_code, 201, nested.data)
        self.assertEqual([part['name'] for part in nested.data['path']], ['Drafts', 'Rev 1'])

        root_file = self.upload(name='Scope.pdf')
        sub_file = self.upload(name='Scope.pdf', subfolder=drafts.data['id'])
        # The same name is allowed in a different subfolder.
        self.assertEqual((root_file.status_code, sub_file.status_code), (201, 201), sub_file.data)
        self.assertEqual(sub_file.data['subfolder_id'], drafts.data['id'])
        self.assertEqual(self.upload(name='Scope.pdf', subfolder=drafts.data['id']).status_code, 201)
        self.assertEqual(OpportunityDocument.objects.filter(normalized_name__isnull=False).count(), 2)

        root = self.listing()
        self.assertEqual(root.status_code, 200)
        self.assertEqual([(row['name'], row['is_folder']) for row in root.data['files']],
                         [('Drafts', True), ('Scope.pdf', False)])
        # Listings show each ready version as a row: two versions plus one subfolder.
        self.assertEqual(root.data['files'][0]['item_count'], 3)
        self.assertIsNone(root.data['subfolder'])
        self.assertEqual(root.data['path'], [])
        inside = self.listing(drafts.data['id'])
        self.assertEqual([(row['name'], row['is_folder']) for row in inside.data['files']],
                         [('Rev 1', True), ('Scope.pdf', False), ('Scope.pdf', False)])
        self.assertEqual(inside.data['files'][1]['version'], '2')
        self.assertEqual(inside.data['subfolder']['name'], 'Drafts')
        self.assertEqual(inside.data['item_count'], 3)
        # File operations still address the standard folder and work for nested files.
        detail = self.api.get(self.url + 'folders/proposal/files/' + sub_file.data['id'] + '/')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(self.api.get(self.url).data['radai_storage']['folders'][2]['item_count'], 3)
        self.assertTrue(OpportunityAuditEvent.objects.filter(event_type='workspace_subfolder_created').exists())

    def test_duplicate_invalid_and_foreign_names_are_rejected(self):
        self.assertEqual(self.create('Drafts').status_code, 201)
        self.assertEqual(self.create('drafts').status_code, 409)
        self.assertEqual(self.create('Drafts', key='tender').status_code, 201)
        for name in ('', '   ', 'a/b', 'bad:name', 'trailing.', 'x' * 201):
            self.assertEqual(self.create(name).status_code, 400, name)
        tender = OpportunityFolder.objects.get(folder_key='tender')
        # A subfolder from another standard folder cannot be used as a parent or destination.
        self.assertEqual(self.create('Child', 'radai-folder-' + str(tender.pk)).status_code, 404)
        self.assertEqual(self.upload(subfolder='radai-folder-' + str(tender.pk)).status_code, 404)
        self.assertEqual(self.listing('radai-folder-' + str(uuid4())).status_code, 404)
        self.assertEqual(self.listing('not-a-folder').status_code, 400)

    def test_other_opportunity_subfolder_is_not_reachable(self):
        drafts = self.create('Drafts').data['id']
        other = Deal.objects.create(deal_code='Q-102102', deal_name='Other', client=self.client_record, owner=self.actor)
        url = f'/api/v1/sales/deals/{other.pk}/workspace/folders/proposal/'
        self.assertEqual(self.api.get(url + 'files/', {'storage': 'radai', 'subfolder': drafts}).status_code, 404)
        self.assertEqual(self.api.post(url + 'subfolders/', {'storage': 'radai', 'name': 'X', 'parent': drafts},
                                       format='json').status_code, 404)

    def test_depth_is_bounded(self):
        parent = None
        for level in range(MAX_SUBFOLDER_DEPTH):
            response = self.create(f'L{level}', parent)
            self.assertEqual(response.status_code, 201, response.data)
            parent = response.data['id']
        self.assertEqual(self.create('Too deep', parent).status_code, 400)

    def test_create_requires_create_permission_and_record_access(self):
        RolePermission.objects.filter(permission__module__code='sales_opportunities', permission__action='create').delete()
        self.assertEqual(self.create('Drafts').status_code, 403)
        self.api.force_authenticate(self.other)
        self.assertIn(self.create('Drafts').status_code, (403, 404))
        self.assertFalse(OpportunityFolder.objects.exists())

    def test_opportunity_deletion_purges_subfolders(self):
        drafts = self.create('Drafts').data['id']
        self.create('Nested', drafts)
        self.assertEqual(self.upload(subfolder=drafts).status_code, 201)
        delete_opportunity_with_workspace_guard(self.opportunity)
        self.assertFalse(OpportunityFolder.objects.exists())
        self.assertFalse(OpportunityWorkspaceUpload.objects.exists())


@override_settings(**CONFIG)
class SharePointSubfolderTests(PrivateFixtures, TestCase):
    def setUp(self):
        super().setUp()
        settings = override_settings(SALES_WORKSPACE_ENABLED=True)
        settings.enable()
        self.addCleanup(settings.disable)
        self.workspace = self.ready()
        self.folder_id = self.workspace.folders['proposal']['id']

    def create(self, name, parent=None):
        return self.api.post(self.url + 'folders/proposal/subfolders/',
                             {'name': name, **({'parent': parent} if parent else {})}, format='json')

    def test_create_navigate_upload_and_open_nested_file(self):
        drafts = self.create('Drafts')
        self.assertEqual(drafts.status_code, 201, drafts.data)
        self.assertEqual(self.graph.items[drafts.data['id']]['parentReference']['id'], self.folder_id)
        nested = self.create('Rev 1', drafts.data['id'])
        self.assertEqual([part['name'] for part in nested.data['path']], ['Drafts', 'Rev 1'])
        self.assertEqual(self.create('Drafts').status_code, 409)

        upload = self.api.post(self.url + 'folders/proposal/upload/', {
            'upload_request_id': str(uuid4()), 'subfolder': nested.data['id'],
            'file': SimpleUploadedFile('Plan.pdf', b'nested', content_type='application/pdf')}, format='multipart')
        self.assertEqual(upload.status_code, 201, upload.data)
        self.assertEqual(self.graph.items[upload.data['id']]['parentReference']['id'], nested.data['id'])

        listing = self.api.get(self.url + 'folders/proposal/files/', {'subfolder': nested.data['id']})
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual([row['name'] for row in listing.data['files']], ['Plan.pdf'])
        self.assertEqual([part['name'] for part in listing.data['path']], ['Drafts', 'Rev 1'])
        root = self.api.get(self.url + 'folders/proposal/files/')
        self.assertEqual([(row['name'], row['is_folder']) for row in root.data['files']], [('Drafts', True)])
        detail = self.api.get(self.url + 'folders/proposal/files/' + upload.data['id'] + '/')
        self.assertEqual(detail.status_code, 200, detail.data)

    def test_folder_outside_the_standard_folder_is_rejected(self):
        tender = self.workspace.folders['tender']['id']
        self.assertEqual(self.api.get(self.url + 'folders/proposal/files/', {'subfolder': tender}).status_code, 424)
        self.assertEqual(self.create('X', tender).status_code, 424)
        self.assertEqual(self.create('bad/name').status_code, 400)
