"""Files made for another bid stay out of a proposal; the tender analysis runs as its own job.

1. Opening the Proposal folder adds only approved Company Evidence Library files.
2. Every file made for another bid is left out, whatever its type; library files and the bid team's
   own uploads stay; nothing already in the folders is deleted.
3. Check before generating uses the build's file filter.
4. Generate on a tender not yet analysed: the analysis is its own job and then starts the build.

Invented tender text and file names only (no client documents).
"""
import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import pymupdf
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.sales.models import Deal, OpportunityWorkspaceUpload, ProposalBuildJob, Quote
from apps.sales.proposal_supporting_documents import ensure_defaults, made_for_another_bid

from .access_fixtures import grant_sales_actions
from .test_opportunity_workspace import CONFIG
from .test_private_attachments import PrivateFixtures
from .test_proposal_engine_builds import OUTLINE as BUILD_OUTLINE
from .test_tender_analysis_service import REQUIREMENTS, RFQ_TEXT

TAILORED = {'RADAI_TAILORED_PROPOSALS': '1'}


def pdf(text):
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), text)
        return document.tobytes()


def tender(keys):
    from proposal_engine.precedence import apply_precedence

    sources = [{'source_key': 'synthetic:tender', 'source_id': 'synthetic:tender', 'source_identity': 'rft',
                'source_name': 'Request for Tender.pdf', 'source_path': '02_Tender/Request for Tender.pdf',
                'folder': 'tender', 'parse_status': 'ready',
                'chunks': [{'location': 'Page 1', 'text': RFQ_TEXT}, {'location': 'Page 2', 'text': BUILD_OUTLINE}]}]
    requirements = [dict(item, source_id='synthetic:tender', source_identity='rft') for item in REQUIREMENTS]
    precedence = apply_precedence(requirements, [], sources)
    return precedence['active'], sources, precedence


@override_settings(**CONFIG, SALES_PROPOSAL_ENGINE='standard')
class PastBidFileTests(PrivateFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()

    def publish_past_bid_defaults(self):
        """The ZIP-imported default collection, taken from past bid folders."""
        path = Path(self.private_root.name) / 'defaults.zip'
        with ZipFile(path, 'w') as archive:
            archive.writestr('Collection/2.1 Previous Experience/Experience.pdf', pdf('Past bid project list'))
        call_command('import_proposal_supporting_defaults', str(path), stdout=StringIO())

    def approve_library_document(self):
        grant_sales_actions(self.actor, 'sales_company_evidence')
        created = self.api.post('/api/v1/sales/company-evidence/', {
            'file': SimpleUploadedFile('ISO 9001 certificate.pdf', pdf('ISO 9001'), content_type='application/pdf'),
            'category': 'quality_certificate', 'title': 'ISO 9001 certificate',
            'valid_until': (self.today + timedelta(days=365)).isoformat()}, format='multipart')
        self.assertEqual(created.status_code, 201, created.data)
        approved = self.api.post(f"/api/v1/sales/company-evidence/{created.data['id']}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)

    def defaults_in_folder(self, kind):
        return OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=self.opportunity, result__proposal_default__kind=kind)

    def test_1_opening_the_proposal_folder_adds_only_library_files(self):
        self.publish_past_bid_defaults()
        self.approve_library_document()
        listing = self.api.get(self.url + 'folders/proposal/files/', {'storage': 'radai'})
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(self.defaults_in_folder('library').count(), 1)
        self.assertFalse(self.defaults_in_folder('support').exists())   # no past-bid copy
        self.assertFalse(OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=self.opportunity, name='Experience.pdf').exists())

    def test_2_every_file_made_for_another_bid_is_left_out_and_kept_in_the_folder(self):
        self.publish_past_bid_defaults()
        self.approve_library_document()
        ensure_defaults(self.opportunity, self.actor)   # an older folder: past-bid defaults already in it
        Deal.objects.create(deal_code='Q-100001', deal_name='Earlier bid', client=self.client_record, owner=self.actor)
        for name in ('Project Schedule.pdf', 'Q-100001 Project Schedule.pdf',
                     f'{self.opportunity.deal_code} Organisation chart.pdf'):
            self.assertEqual(self.upload(name=name, content=pdf(name)).status_code, 201)
        uploads = {row.name: row for row in OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=self.opportunity, status='ready')}
        decided = {name: made_for_another_bid(row, self.opportunity) for name, row in uploads.items()}
        self.assertTrue(decided['Experience.pdf'])                       # past-bid project references
        self.assertTrue(decided['Q-100001 Project Schedule.pdf'])        # another bid's work schedule
        self.assertFalse(decided['ISO 9001 certificate.pdf'])            # approved company file stays
        self.assertFalse(decided['Project Schedule.pdf'])                # the bid team's own upload
        self.assertFalse(decided[f'{self.opportunity.deal_code} Organisation chart.pdf'])
        self.assertTrue(uploads['Experience.pdf'].status == 'ready')     # left out, never deleted

    def test_3_check_before_generating_uses_the_build_file_filter(self):
        from apps.sales.proposal_engine_service import bid_evidence, config, preview_plan
        from apps.sales.rft_structure import structure_config

        self.publish_past_bid_defaults()
        ensure_defaults(self.opportunity, self.actor)   # past-bid project references already in the folder
        grant_sales_actions(self.actor, 'sales_proposals')
        quote = Quote.objects.create(
            quote_number='PROP-PAST-BID-001', deal=self.opportunity, client=self.client_record, prepared_by=self.actor,
            subtotal=Decimal('1'), total_amount=Decimal('1'), currency='AED',
            issue_date=date(2027, 2, 1), valid_until=date(2027, 4, 30))
        selection = SimpleNamespace(source_keys=['synthetic:tender'])
        report = SimpleNamespace(snapshot='tender-snapshot', status='ready')
        with patch.dict(os.environ, TAILORED), \
                patch('apps.sales.proposal_engine_service._selection', return_value=(selection, report, [])), \
                patch('apps.sales.technical_proposal_authoring.gather_tender',
                      side_effect=lambda quote, actor, keys: tender(keys)):
            plan = preview_plan(self.actor, quote.pk)
            cfg = structure_config(config(), plan['rft_structure'])
            built, left_out = bid_evidence(quote, cfg, tailored=True)   # what the build encloses
        self.assertEqual(plan['left_out'], ['Experience.pdf'])
        self.assertEqual(plan['left_out'], sorted({row.name for row in left_out}))
        self.assertIn('PAST_BID_DOCUMENT_LEFT_OUT', [item['code'] for item in plan['findings']])
        enclosed = {entry['key']: entry['enclosed'] for entry in plan['plan']}
        self.assertEqual(enclosed, {key: [row.name for row in built.get(key, [])] for key in enclosed})
        self.assertNotIn('Experience.pdf', [name for names in enclosed.values() for name in names])
        self.assertTrue(self.defaults_in_folder('support').exists())   # nothing deleted


@override_settings(SALES_PROPOSAL_ENGINE='standard')
class AnalysisThenBuildTests(TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory

        from django.contrib.auth import get_user_model

        from apps.sales.models import Client

        storage = TemporaryDirectory(prefix='sales-analysis-chain-')
        self.addCleanup(storage.cleanup)
        settings = override_settings(SALES_ATTACHMENT_ROOT=storage.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.actor = get_user_model().objects.create_user('chain-preparer', email='chain-preparer@example.test')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_proposals')
        customer = Client.objects.create(client_code='CHAIN-CLIENT', company_name='Northwind Polymers Company',
                                         industry_type='other', account_manager=self.actor, country='Qatar')
        deal = Deal.objects.create(deal_code='Q-109778', deal_name='As-built drafting', client=customer,
                                   owner=self.actor, submission_due_date=date(2027, 3, 10))
        self.quote = Quote.objects.create(
            quote_number='PROP-CHAIN-001', deal=deal, client=customer, prepared_by=self.actor,
            subtotal=Decimal('1'), total_amount=Decimal('1'), currency='QAR',
            issue_date=date(2027, 2, 1), valid_until=date(2027, 4, 30))
        selection = SimpleNamespace(source_keys=['synthetic:tender'])
        report = SimpleNamespace(snapshot='tender-snapshot', status='ready')
        for patcher in (patch.dict(os.environ, TAILORED),
                        patch('apps.sales.proposal_engine_service._selection', return_value=(selection, report, [])),
                        patch('apps.sales.technical_proposal_authoring.gather_tender',
                              side_effect=lambda quote, actor, keys: tender(keys))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_4b_the_analysis_job_has_its_own_longer_time_budget(self):
        from apps.sales.proposal_engine_service import (ANALYSIS_LEASE_SECONDS, LEASE_SECONDS, _claim, proposal_task,
                                                        request_build)
        from apps.sales.tasks import analyse_tender_for_proposal, build_technical_proposal

        requested, _ = request_build(self.actor, self.quote.pk, author='deterministic')
        self.assertIs(proposal_task(requested['id']), analyse_tender_for_proposal)
        # The task's hard limit stays below the lease, so a slow analysis is never claimed twice.
        self.assertLess(analyse_tender_for_proposal.time_limit, ANALYSIS_LEASE_SECONDS)
        self.assertGreater(analyse_tender_for_proposal.soft_time_limit, build_technical_proposal.soft_time_limit)
        claimed = _claim(requested['id'])
        self.assertGreater((claimed.lease_until - timezone.now()).total_seconds(), LEASE_SECONDS)
        ProposalBuildJob.objects.filter(pk=requested['id']).update(status='failed', lease_until=None)
        build = ProposalBuildJob.objects.create(quote=self.quote, requested_by=self.actor, summary={'tailored': True})
        self.assertIs(proposal_task(build.pk), build_technical_proposal)

    def test_4_generate_runs_the_analysis_as_its_own_job_then_starts_the_build(self):
        from apps.sales.proposal_engine_service import job_status, request_build, run_build_job
        from apps.sales.tender_analysis import ANALYSIS_MODE, ensure_analysis

        requested, created = request_build(self.actor, self.quote.pk, author='deterministic')
        self.assertTrue(created)
        self.assertEqual(requested['summary']['mode'], ANALYSIS_MODE)   # the analysis goes first
        self.assertNotIn('next_build', requested['summary'])
        result = run_build_job(requested['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        analysis = ProposalBuildJob.objects.get(pk=requested['id'])
        self.assertTrue(analysis.summary['analysis'])                 # its result is saved
        build = ProposalBuildJob.objects.get(pk=result['next_build_job'])
        self.assertEqual((build.status, build.attempts), ('queued', 0))   # a second job, never a retry
        self.assertTrue(build.summary['tailored'])
        self.assertEqual(build.summary['author'], 'deterministic')
        # Every audit name fits its column (SQLite does not check lengths; PostgreSQL does).
        from apps.sales.models import OpportunityAuditEvent
        limit = OpportunityAuditEvent._meta.get_field('event_type').max_length
        for name in OpportunityAuditEvent.objects.values_list('event_type', flat=True):
            self.assertLessEqual(len(name), limit, name)
        # The page following the job Generate returned is led to the build.
        self.assertEqual(job_status(self.actor, self.quote.pk, requested['id'])['id'], str(build.pk))
        # The build uses the saved analysis instead of analysing again.
        with patch('apps.sales.tender_analysis.run_analysis', side_effect=AssertionError('analysed twice')):
            self.assertEqual(ensure_analysis(self.quote, self.actor, build).pk, analysis.pk)
        # The build itself: the tender's Qualification Statement form (two options and printing
        # instructions) is not printed; the item keeps the company layout.
        client_form = {'source': 'Request for Tender.pdf', 'pages': [9, 9], 'blocks': [
            {'type': 'heading', 'text': '[OPTION 1 – TO BE USED IF BIDDER HAS NO QUALIFICATIONS]'},
            {'type': 'paragraph', 'text': '[To be printed on Bidder’s Letterhead]'},
            {'type': 'paragraph', 'text': 'We hereby confirm that our Bid is in full and strict compliance.'},
            {'type': 'heading', 'text': '[OPTION 2 – TO BE USED IF BIDDER HAS QUALIFICATIONS]'}]}

        analysis.refresh_from_db()
        analysis.summary['analysis']['client_forms'] = {'1': [client_form]}
        analysis.save(update_fields=['summary'])
        with patch('apps.sales.proposal_engine_service._tender',
                   side_effect=AssertionError('completed analysis was reprocessed')):
            built = run_build_job(str(build.pk))
        self.assertEqual(built['status'], 'succeeded', built)
        version = self.quote.technical_proposal_versions.get(version=built['version'])
        qs = next(s for s in version.content['sections'] if s['key'] == 'qs')
        texts = [str(block.get('text') or '') for block in qs['blocks']]
        self.assertFalse([text for text in texts if 'OPTION' in text or 'Letterhead' in text])
        tables = [block for block in qs['blocks'] if block['type'] == 'table']
        self.assertEqual(len(tables), 2)   # Technical and Commercial Qualifications
        self.assertEqual(tables[0]['columns'], ['No.', 'Ref. No.', 'Qualification', 'Justification'])
        self.assertTrue(tables[0]['caption_rows'][0].startswith('RFT No:'))
        self.assertIn('Signed by:', texts)
        # An explicit gap is a return for correction, never approval or a generation request.
        from copy import deepcopy
        from apps.sales.proposal_workspace_service import _digest, review_workspace
        from apps.sales.tender_requirement_intelligence import update_matrix
        from rest_framework.exceptions import ValidationError

        content = deepcopy(version.content)
        requirement = content['requirement_matrix'][0]
        requirement.update(source_role='scope', kind='technical_scope', evidence_needed=[], applicability='mandatory')
        rid = requirement['id']
        update_matrix(content, {}, responses={})
        self.assertTrue(content['compliance_matrix'][0]['can_confirm_gap'])
        content['revision'] = version.version + 1
        fixture = self.quote.technical_proposal_versions.create(
            version=content['revision'], content=content, content_sha256=_digest(content),
            created_by=self.actor, reason='Synthetic unmatched scope for review')
        target = next(s for s in content['sections'] if s['kind'] == 'authored')
        decision = dict(requirement_id=rid, disposition='confirmed_gap', basis=rid, note='No response in this draft.')
        payload = dict(expected_version=fixture.version, section_key=target['key'], reason=decision['note'],
                       approved=False, requirement_reviews=[decision])
        with self.assertRaises(ValidationError):
            review_workspace(self.actor, self.quote.pk, {**payload, 'approved': True})
        returned = review_workspace(self.actor, self.quote.pk, payload)['content']
        self.assertEqual(returned['requirement_coverage']['confirmed_gaps'], 1)
        self.assertFalse(returned['compliance_matrix'][0]['release_resolved'])
        self.assertFalse(next(s for s in returned['sections'] if s['key'] == target['key'])['approved'])
        fixture.refresh_from_db()
        self.assertEqual(fixture.content['requirement_coverage']['confirmed_gaps'], 0)
        # With a current analysis, Generate queues the build directly.
        ProposalBuildJob.objects.filter(pk=build.pk).update(status='failed')
        direct, _ = request_build(self.actor, self.quote.pk, author='deterministic')
        self.assertTrue(direct['summary']['tailored'])
        self.assertNotEqual(direct['summary'].get('mode'), ANALYSIS_MODE)
