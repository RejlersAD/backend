from io import StringIO
from pathlib import Path
from zipfile import ZipFile

import pymupdf
from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.sales.models import Deal, OpportunityWorkspaceUpload
from apps.sales.management.commands.import_proposal_supporting_defaults import Command
from apps.sales.opportunity_workspace import _delete_stored_radai_objects
from apps.sales.proposal_folder_update import technical_proposal_files
from apps.sales.proposal_supporting_documents import ensure_defaults, selected_supporting_documents

from .test_private_attachments import PrivateFixtures
from .test_opportunity_workspace import CONFIG


@override_settings(**CONFIG)
class ProposalSupportingDefaultsTests(PrivateFixtures, TestCase):
    def test_company_reference_excludes_project_pages_and_archive_seal(self):
        from proposal_engine.authored import load_authored_config
        from proposal_engine.client_content import _stamp_digests

        config = load_authored_config()
        stamp = config['templates']['stamp']['image']
        digests = _stamp_digests(config)
        with pymupdf.open() as source:
            page = source.new_page()
            page.insert_text((50, 50), 'Corporate organization')
            page.insert_image(pymupdf.Rect(100, 100, 160, 160), filename=stamp)
            source.new_page().insert_text((50, 50), 'Prior project nominations')
            body = Command.company_reference(source, 1, 1, digests)
            self.assertEqual(len(source), 2)
            self.assertTrue(any(image['digest'] in digests for image in source[0].get_image_info(hashes=True)))
        with pymupdf.open(stream=body) as reference:
            self.assertEqual(len(reference), 1)
            self.assertIn('Corporate organization', reference[0].get_text())
            self.assertFalse(any(image['digest'] in digests for image in reference[0].get_image_info(hashes=True)))

    def publish(self, text):
        with pymupdf.open() as doc:
            doc.new_page().insert_text((72, 72), text)
            data = doc.tobytes()
        path = Path(self.private_root.name) / 'defaults.zip'
        with ZipFile(path, 'w') as archive:
            archive.writestr('Collection/2.1 Previous Experience/Experience.pdf', data)
        output = StringIO()
        call_command('import_proposal_supporting_defaults', str(path), stdout=output)
        return data, output.getvalue()

    def test_shared_defaults_and_opportunity_replacement_preserve_versions(self):
        initial, _ = self.publish('Initial company experience')
        repeated = StringIO()
        call_command('import_proposal_supporting_defaults', str(Path(self.private_root.name) / 'defaults.zip'),
                     stdout=repeated)
        self.assertIn('Registered 0', repeated.getvalue())
        folders = self.api.get(self.url + 'folders/proposal/files/', {'storage': 'radai'})
        self.assertEqual(folders.status_code, 200, folders.data)
        # Opening the folder adds only Company Evidence Library files, never past-bid defaults.
        self.assertFalse(OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.opportunity).exists())
        ensure_defaults(self.opportunity, self.actor)   # the default collection, provisioned explicitly
        folders = self.api.get(self.url + 'folders/proposal/files/', {'storage': 'radai'})
        self.assertIn('2. Technical Proposal', [row['name'] for row in folders.data['files']])
        self.assertNotIn('Supporting Documents', [row['name'] for row in folders.data['files']])
        first = OpportunityWorkspaceUpload.objects.get(workspace__opportunity=self.opportunity)
        self.assertEqual(first.subfolder.name, 'Relevant Project References')
        self.assertEqual(technical_proposal_files(self.opportunity), [])
        other = Deal.objects.create(deal_code='Q-TEST-SUPPORT-B', deal_name='Another opportunity',
                                    client=self.client_record, owner=self.actor)
        ensure_defaults(other, self.actor)
        other_first = OpportunityWorkspaceUpload.objects.get(workspace__opportunity=other)
        self.assertEqual(first.storage_name, other_first.storage_name)
        config = {'sections': [{'key': 'current-method', 'kind': 'authored', 'evidence_role': 'execution'}]}
        self.assertEqual(selected_supporting_documents(self.opportunity, config)[0]['current-method'], [first])
        url = self.url + f'folders/proposal/files/radai-{first.pk}/'
        detail = self.api.get(url)
        self.assertTrue(detail.data['proposal_support']['included'])
        self.assertEqual(b''.join(self.api.get(url + 'download/').streaming_content), initial)

        updated = self.api.patch(url, {'proposal_included': False, 'expected_token': detail.data['head_token']}, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertFalse(selected_supporting_documents(self.opportunity, config)[0])
        self.assertTrue(selected_supporting_documents(other, config)[0])
        replaced = self.upload(name=first.name, content=b'new opportunity-specific bytes',
                               subfolder=f'radai-folder-{first.subfolder_id}')
        self.assertEqual(replaced.status_code, 201, replaced.data)
        self.assertEqual(replaced.data['version'], '2')
        self.assertFalse(replaced.data['proposal_support']['included'])
        self.assertEqual([row[0].version_number for row in technical_proposal_files(self.opportunity)], [2])
        self.publish('New company experience release')
        ensure_defaults(self.opportunity, self.actor)
        ensure_defaults(other, self.actor)
        first.refresh_from_db()
        other_first.refresh_from_db()
        self.assertEqual(first.document.head_upload_id, first.document.revisions.get(version_number=2).pk)
        self.assertNotEqual(first.document.head_upload.sha256, other_first.document.head_upload.sha256)
        self.assertEqual(other_first.document.head_upload.version_number, 2)
        self.assertEqual(b''.join(self.api.get(url + 'download/').streaming_content), initial)
        _delete_stored_radai_objects(OpportunityWorkspaceUpload.objects.filter(workspace=first.workspace))
        self.assertEqual(b''.join(self.api.get(url + 'download/').streaming_content), initial)

    def test_provisioning_shared_company_files_keeps_tender_analysis_current(self):
        from apps.sales.opportunity_analysis import Report

        self.publish('Current company experience')
        report = Report.objects.create(opportunity=self.opportunity, requested_by=self.actor, dirty=False)
        with self.captureOnCommitCallbacks(execute=True):
            ensure_defaults(self.opportunity, self.actor)
        report.refresh_from_db()
        self.assertFalse(report.dirty)
