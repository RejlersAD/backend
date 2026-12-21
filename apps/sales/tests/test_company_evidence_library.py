"""DEC-TP-003: Company Evidence Library — approve once, reuse in every proposal, flag expiry."""
from datetime import timedelta
from types import SimpleNamespace

import pymupdf
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.rbac.models import AuditLog, RolePermission
from apps.sales.company_evidence_models import CompanyEvidenceDocument
from apps.sales.models import Deal, OpportunityWorkspaceUpload
from apps.sales.proposal_engine_service import bid_evidence, finalize_blockers
from apps.sales.proposal_evidence import attachment_record, pinned_evidence
from apps.sales.tailored_authoring import new_state, upload_pages
from apps.sales.proposal_supporting_documents import (default_draft_evidence, ensure_defaults,
                                                      selected_supporting_documents)

from .access_fixtures import grant_sales_actions
from .test_opportunity_workspace import CONFIG
from .test_private_attachments import PrivateFixtures

URL = '/api/v1/sales/company-evidence/'
# An RFT structure with an HSE section and a methodology section but no quality section.
STRUCTURE = {'sections': [{'key': 'method', 'title': '2.3 Methodology', 'kind': 'authored', 'evidence_role': 'execution'},
                          {'key': 'hse', 'title': '2.6 HSE', 'kind': 'authored', 'evidence_role': 'hse'}]}


def pdf(text):
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), text)
        return document.tobytes()


@override_settings(**CONFIG)
class CompanyEvidenceLibraryTests(PrivateFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()

    def grant(self):
        grant_sales_actions(self.actor, 'sales_company_evidence')

    def upload(self, name='ISO 9001 certificate.pdf', text='ISO 9001', content=None, **fields):
        body = content or (pdf(text) if text else b'not a pdf')
        data = {'file': SimpleUploadedFile(name, body, content_type='application/pdf'),
                'category': 'quality_certificate', 'title': 'ISO 9001 certificate',
                'valid_until': (self.today + timedelta(days=365)).isoformat()}
        data.update(fields)
        return self.api.post(URL, {key: value for key, value in data.items() if value is not None}, format='multipart')

    def approved(self, **fields):
        created = self.upload(**fields)
        self.assertEqual(created.status_code, 201, created.data)
        approved = self.api.post(f"{URL}{created.data['id']}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        return approved.data

    def library_upload(self, deal):
        return OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=deal, result__proposal_default__kind='library').select_related('document__head_upload')

    def test_service_permission_is_enforced_on_the_server(self):
        self.assertEqual(self.api.get(URL).status_code, 403)
        self.grant()
        listing = self.api.get(URL)
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertIn('quality_certificate', [row['code'] for row in listing.data['categories']])
        self.assertTrue(listing.data['permissions']['approve'])
        created = self.upload()
        RolePermission.objects.filter(permission__module__code='sales_company_evidence',
                                      permission__action='approve').delete()
        self.assertEqual(self.api.post(f"{URL}{created.data['id']}/approve/").status_code, 403)
        self.assertEqual(CompanyEvidenceDocument.objects.get().status, 'draft')
        RolePermission.objects.filter(permission__module__code='sales_company_evidence',
                                      permission__action='create').delete()
        self.assertEqual(self.upload(name='Other.pdf', text='Other').status_code, 403)

    def test_upload_and_approval_validation(self):
        self.grant()
        self.assertEqual(self.upload(name='scan.docx').status_code, 400)
        self.assertEqual(self.upload(name='broken.pdf', text=None).status_code, 400)
        self.assertEqual(self.upload(category='cv').status_code, 400)
        body = pdf('ISO 9001')
        missing = self.upload(valid_until='', content=body)
        self.assertEqual(missing.status_code, 201, missing.data)
        refused = self.api.post(f"{URL}{missing.data['id']}/approve/")
        self.assertEqual(refused.status_code, 400)
        self.assertIn('validity end date', str(refused.data))
        self.assertEqual(self.upload(name='Copy.pdf', content=body).status_code, 400)   # same bytes already in the library
        expired = self.api.patch(f"{URL}{missing.data['id']}/",
                                 {'valid_until': (self.today - timedelta(days=1)).isoformat()}, format='json')
        self.assertEqual(expired.status_code, 200, expired.data)
        self.assertEqual(expired.data['validity'], 'expired')
        self.assertEqual(self.api.post(f"{URL}{missing.data['id']}/approve/").status_code, 400)
        self.assertEqual(self.api.delete(f"{URL}{missing.data['id']}/").status_code, 204)
        self.assertFalse(CompanyEvidenceDocument.objects.exists())

    def test_new_version_supersedes_and_is_audited(self):
        self.grant()
        first = self.approved()
        self.assertEqual(self.api.patch(f"{URL}{first['id']}/", {'title': 'Changed'}, format='json').status_code, 400)
        second = self.upload(name='ISO 9001 certificate 2027.pdf', text='ISO 9001 renewed', series=first['series'],
                             title=None, category=None)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data['version'], 2)
        self.assertEqual(self.upload(name='Third.pdf', text='third', series=first['series']).status_code, 400)
        self.assertEqual(self.api.post(f"{URL}{second.data['id']}/approve/").status_code, 200)
        rows = {row.version: row for row in CompanyEvidenceDocument.objects.all()}
        self.assertEqual((rows[1].status, rows[2].status), ('retired', 'approved'))
        self.assertEqual(rows[1].retire_reason, 'Superseded by version 2')
        self.assertEqual(rows[2].approved_by, self.actor)
        self.assertEqual(AuditLog.objects.filter(resource_type='CompanyEvidenceDocument').count(), 5)
        self.assertEqual([row['version'] for row in self.api.get(URL).data['documents']], [2])
        self.assertEqual(len(self.api.get(URL, {'include_retired': 1}).data['documents']), 2)
        download = self.api.get(f"{URL}{second.data['id']}/download/")
        self.assertEqual(download.status_code, 200)
        self.assertIn(b'%PDF', b''.join(download.streaming_content)[:8])

    def test_approved_documents_are_reused_without_per_bid_approval(self):
        self.grant()
        quality = self.approved()
        hse = self.approved(name='HSE policy.pdf', text='HSE policy', category='hse_policy', title='HSE policy',
                            valid_until='')
        ensure_defaults(self.opportunity, self.actor)
        other = Deal.objects.create(deal_code='Q-TEST-LIBRARY-B', deal_name='Another opportunity',
                                    client=self.client_record, owner=self.actor)
        ensure_defaults(other, self.actor)
        uploads = {row.result['proposal_default']['library']['title']: row for row in self.library_upload(self.opportunity)}
        self.assertEqual(set(uploads), {quality['title'], hse['title']})
        self.assertEqual(uploads['HSE policy'].subfolder.name, 'Project Execution Plan')
        self.assertEqual(self.library_upload(other).count(), 2)
        issues = []
        mapped, _ = selected_supporting_documents(self.opportunity, STRUCTURE, issues)
        # No quality section in this tender: the certificate falls back to the methodology section.
        self.assertEqual(mapped, {'method': [uploads[quality['title']]], 'hse': [uploads['HSE policy']]})
        self.assertEqual(issues, [])
        for upload in uploads.values():
            self.assertEqual(default_draft_evidence(upload)['reuse_status'], 'company_reference')

    def test_expired_expiring_retired_and_unplaced_documents_are_reported(self):
        self.grant()
        certificate = self.approved(category='hse_certificate', title='ISO 45001 certificate')
        profile = self.approved(name='Company profile.pdf', text='Profile', category='company_profile',
                                title='Company profile', valid_until='')
        ensure_defaults(self.opportunity, self.actor)

        CompanyEvidenceDocument.objects.filter(pk=certificate['id']).update(valid_until=self.today + timedelta(days=10))
        issues = []
        mapped, _ = selected_supporting_documents(self.opportunity, STRUCTURE, issues)
        self.assertEqual(len(mapped['hse']), 1)
        self.assertEqual([(i['severity'], i['code'], i['section']) for i in issues],
                         [('WARN', 'STATIC_ASSET_EXPIRING', 'hse')])

        CompanyEvidenceDocument.objects.filter(pk=certificate['id']).update(valid_until=self.today - timedelta(days=1))
        issues = []
        mapped, _ = selected_supporting_documents(self.opportunity, STRUCTURE, issues)
        self.assertNotIn('hse', mapped)
        self.assertEqual([(i['severity'], i['code']) for i in issues], [('ERROR', 'STATIC_ASSET_EXPIRED')])

        # No HSE section in the tender structure: reported, not enclosed anywhere.
        issues = []
        selected_supporting_documents(self.opportunity, {'sections': STRUCTURE['sections'][:1]}, issues)
        self.assertIn('STATIC_ASSET_NOT_PLACED', [i['code'] for i in issues])

        retired = self.api.post(f"{URL}{profile['id']}/retire/", {'reason': 'Replaced by the 2027 brochure'}, format='json')
        self.assertEqual(retired.status_code, 200, retired.data)
        issues = []
        mapped, _ = selected_supporting_documents(self.opportunity, STRUCTURE, issues)
        self.assertNotIn('method', mapped)
        self.assertIn(('WARN', 'STATIC_ASSET_RETIRED'), [(i['severity'], i['code']) for i in issues])
        other = Deal.objects.create(deal_code='Q-TEST-LIBRARY-C', deal_name='New opportunity',
                                    client=self.client_record, owner=self.actor)
        ensure_defaults(other, self.actor)
        self.assertEqual([row.result['proposal_default']['library']['title'] for row in self.library_upload(other)],
                         ['ISO 45001 certificate'])

    def test_bid_exclusion_suppresses_library_findings(self):
        self.grant()
        certificate = self.approved(category='hse_certificate', title='ISO 14001 certificate')
        ensure_defaults(self.opportunity, self.actor)
        CompanyEvidenceDocument.objects.filter(pk=certificate['id']).update(valid_until=self.today - timedelta(days=1))
        upload = self.library_upload(self.opportunity).get()
        root = upload.document.root_upload if upload.document_id else upload
        root.result = {**root.result, 'proposal_included': False}
        root.save(update_fields=['result'])
        issues = []
        mapped, _ = selected_supporting_documents(self.opportunity, STRUCTURE, issues)
        self.assertEqual((mapped, issues), ({}, []))

    def tailored(self, *requests):
        cfg = {'rft_driven': True, 'submission_form': True, 'sections': [
            {'key': f'rft-{i}', 'kind': 'evidence', 'number': str(i), 'title': names[0], 'evidence': list(names)}
            for i, names in enumerate(requests, 1)]}
        state, issues = new_state(), []
        evidence, _ = bid_evidence(SimpleNamespace(deal=self.opportunity), cfg, tailored=True,
                                   state=state, issues=issues)
        blocks = [upload_pages(section, [{'type': 'placeholder', 'text': '[Company evidence]'}], state)
                  for section in cfg['sections']]
        return evidence, [[b['text'] for b in group] for group in blocks], issues

    def test_tailored_reuse_once_partial_missing_and_expiry_after_generation(self):
        self.grant()
        approved = self.approved()
        ensure_defaults(self.opportunity, self.actor, library_only=True)
        requests = (('ISO 9001 certificate', 'Company profile'), ('Copy of ISO 9001 certificate',))
        evidence, texts, _ = self.tailored(*requests)
        self.assertEqual(sum(map(len, evidence.values())), 1)
        self.assertEqual(texts, [['Upload the Company profile'], ['See item 1 (ISO 9001 certificate).']])
        record = attachment_record(evidence['rft-1'][0])
        content = {'sections': [{'attachments': [record]}], 'signing': {'place': False},
                   'build_meta': {'missing_sections': [{'title': 'Company profile', 'number': '1'}]}}
        self.assertIn('Upload Company profile (item 1)', finalize_blockers(content))
        CompanyEvidenceDocument.objects.filter(pk=approved['id']).update(valid_until=self.today - timedelta(days=1))
        self.assertTrue(any('ISO 9001' in message for message in finalize_blockers(content)))
        evidence, texts, _ = self.tailored(*requests)
        self.assertFalse(any(evidence.values()))
        self.assertIn('Upload the ISO 9001 certificate', texts[0])

    def test_tailored_exclusion_and_distinct_certificate_numbers(self):
        self.grant()
        self.approved(name='ISO 45001.pdf', text='Safety', title='ISO 45001 certificate', category='hse_certificate')
        ensure_defaults(self.opportunity, self.actor, library_only=True)
        evidence, texts, _ = self.tailored(('ISO 14001 certificate',), ('ISO 45001 certificate',))
        self.assertEqual(texts[0], ['Upload the ISO 14001 certificate'])
        self.assertEqual(len(evidence['rft-2']), 1)
        sections = [{'key': 'rft-2', 'attachments': [attachment_record(evidence['rft-2'][0])]}]
        self.assertEqual(pinned_evidence(self.opportunity, sections)['rft-2'], evidence['rft-2'])
        upload = self.library_upload(self.opportunity).get()
        root = upload.document.root_upload if upload.document_id else upload
        root.result = {**root.result, 'proposal_included': False}
        root.save(update_fields=['result'])
        with self.assertRaises(ValidationError):
            pinned_evidence(self.opportunity, sections)
        evidence, texts, _ = self.tailored(('ISO 45001 certificate',))
        self.assertFalse(any(evidence.values()))
        self.assertEqual(texts, [['Upload the ISO 45001 certificate']])

    def test_tied_documents_are_not_silently_selected(self):
        self.grant()
        for name in ('North', 'South'):
            self.approved(name=f'{name}.pdf', text=name, title=f'{name} corporate profile',
                          category='company_profile', valid_until='')
        ensure_defaults(self.opportunity, self.actor, library_only=True)
        evidence, texts, issues = self.tailored(('Company profile',))
        self.assertFalse(any(evidence.values()))
        self.assertEqual(texts, [['Upload the Company profile']])
        self.assertIn('STATIC_ASSET_AMBIGUOUS', [issue['code'] for issue in issues])

    def test_new_approved_version_replaces_the_bid_copy(self):
        self.grant()
        first = self.approved()
        ensure_defaults(self.opportunity, self.actor)
        second = self.upload(name='ISO 9001 certificate.pdf', text='ISO 9001 renewed', series=first['series'])
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(self.api.post(f"{URL}{second.data['id']}/approve/").status_code, 200)
        ensure_defaults(self.opportunity, self.actor)
        root = self.library_upload(self.opportunity).get(version_number=1)
        head = root.document.head_upload
        self.assertEqual(head.version_number, 2)
        self.assertEqual(head.result['proposal_default']['library']['version'], 2)
        issues = []
        mapped, _ = selected_supporting_documents(self.opportunity, STRUCTURE, issues)
        self.assertEqual((mapped['method'], issues), ([head], []))
