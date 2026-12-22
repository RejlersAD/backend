"""DEC-TP-004 tender analysis jobs: API, worker, isolation from copy sources and from AI.

Real authorization, jobs and audit; replaced boundaries are the analysed tender selection (invented
tender text, never a client document) and the AI provider (which must never be called).
"""
from datetime import date, timedelta
from decimal import Decimal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.routers import DefaultRouter
from rest_framework.test import APIClient

from apps.rbac.route_guard import secure_module_endpoints
from apps.sales.models import Client, Deal, ProposalBuildJob, Quote, QuoteTechnicalProposalVersion, QuoteTenderScope
from apps.sales.proposal_engine_service import (
    MAX_ATTEMPTS, _dispatch, _proposal_structure, _serialize_job, job_status, run_build_job,
)
from apps.sales.views import QuoteViewSet
from proposal_engine.precedence import apply_precedence

from .access_fixtures import grant_sales_actions

router = DefaultRouter()
router.register('quotes', QuoteViewSet, basename='tender-analysis-quotes')
urlpatterns = [path('api/v1/sales/', include(router.urls))]
secure_module_endpoints(urlpatterns)

RFQ_TEXT = ('Request for Quotation. RFQ No.: NWP-77-301. Title: Update of As-built Drawings for the Northwind '
            'Polymers Plant. The Contractor shall update 1,250 drawings to as-built status. Bids shall remain valid '
            'for 90 days. Closing date: 10 March 2027. Technical evaluation: technical 70% and commercial 30%.')
OUTLINE = 'TECHNICAL BID STRUCTURE\n1. QUALIFICATION STATEMENT\n2. TECHNICAL BID\n2.1. METHOD STATEMENT\n2.2. WORK SCHEDULE'
REQUIREMENTS = [
    {'id': 'REQ-1', 'requirement_text': 'The Contractor shall update 1,250 drawings to as-built status.',
     'source_file': 'Request for Tender.pdf', 'page': 1, 'clause_location': '2.1', 'requirement_categories': ['technical']},
    {'id': 'REQ-2', 'requirement_text': 'The Contractor shall provide CVs of the proposed draftsmen.',
     'source_file': 'Request for Tender.pdf', 'page': 1, 'clause_location': '3.1', 'requirement_categories': ['qualification']},
]
OLD_PROPOSAL = {'source_key': 'synthetic:old', 'source_name': 'Q-101234 Technical Proposal.pdf', 'folder': 'tender',
                'source_path': '02_Tender/Q-101234 Technical Proposal.pdf', 'parse_status': 'ready',
                'chunks': [{'location': 'Page 1', 'text': 'Technical Proposal. We are pleased to submit our proposal. '
                                                         'Rejlers shall execute the services in our Abu Dhabi office.'}]}


def tender(keys):
    sources = [{'source_key': 'synthetic:tender', 'source_id': 'synthetic:tender', 'source_identity': 'rft',
                'source_name': 'Request for Tender.pdf', 'source_path': '02_Tender/Request for Tender.pdf',
                'folder': 'tender', 'parse_status': 'ready',
                'chunks': [{'location': 'Page 1', 'text': RFQ_TEXT}, {'location': 'Page 2', 'text': OUTLINE}]}]
    if 'synthetic:old' in keys:
        sources.append(dict(OLD_PROPOSAL, source_id='synthetic:old', source_identity='old'))
    requirements = [dict(item, source_id='synthetic:tender', source_identity='rft') for item in REQUIREMENTS]
    if 'synthetic:old' in keys:
        requirements.append({'id': 'REQ-OLD', 'requirement_text': 'Rejlers shall execute the services in our Abu Dhabi office.',
                             'source_file': OLD_PROPOSAL['source_name'], 'source_id': 'synthetic:old',
                             'source_identity': 'old', 'page': 1, 'requirement_categories': ['technical']})
    precedence = apply_precedence(requirements, [], sources)
    return precedence['active'], sources, precedence


def no_ai(*args, **kwargs):
    raise AssertionError('The tender analysis must never call the AI service.')


@override_settings(ROOT_URLCONF=__name__, SALES_PROPOSAL_ENGINE='standard')
class TenderAnalysisServiceTests(TestCase):
    def setUp(self):
        storage = TemporaryDirectory(prefix='sales-tender-analysis-')
        self.addCleanup(storage.cleanup)
        settings = override_settings(SALES_ATTACHMENT_ROOT=storage.name)
        settings.enable()
        self.addCleanup(settings.disable)
        users = get_user_model().objects
        self.actor = users.create_user('analysis-preparer', email='analysis-preparer@example.test')
        self.outsider = users.create_user('analysis-outsider', email='analysis-outsider@example.test')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_proposals')
        customer = Client.objects.create(client_code='NWP-CLIENT', company_name='Northwind Polymers Company',
                                         industry_type='other', account_manager=self.actor, country='Qatar')
        self.deal = Deal.objects.create(deal_code='Q-109777', deal_name='As-built drafting', client=customer,
                                        owner=self.actor, submission_due_date=date(2027, 3, 10))
        self.quote = Quote.objects.create(
            quote_number='PROP-ANALYSIS-001', deal=self.deal, client=customer, prepared_by=self.actor,
            subtotal=Decimal('1'), total_amount=Decimal('1'), currency='QAR',
            issue_date=date(2027, 2, 1), valid_until=date(2027, 4, 30))
        self.api = APIClient()
        self.api.force_authenticate(self.actor)
        self.url = f'/api/v1/sales/quotes/{self.quote.pk}/workspace/tender-analysis/'
        self.selection = SimpleNamespace(source_keys=['synthetic:tender'])
        report = SimpleNamespace(snapshot='tender-snapshot', status='ready')
        for target, effect in (
            ('apps.sales.proposal_engine_service._selection', lambda quote, actor: (self.selection, report, [])),
            ('apps.sales.technical_proposal_authoring.gather_tender', lambda quote, actor, keys: tender(keys)),
            ('apps.sales.email_ai_provider.analyze_technical_proposal_sources', no_ai),
        ):
            patcher = patch(target, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def analyse(self, payload=None):
        response = self.api.post(self.url, payload or {}, format='json')
        self.assertEqual(response.status_code, 202, response.content)
        result = run_build_job(response.json()['job']['id'])
        return result, self.api.get(self.url).json()

    def test_analysis_is_stored_on_its_job_without_a_version_scope_or_ai(self):
        result, body = self.analyse()
        self.assertEqual(result['status'], 'succeeded', result)
        analysis = body['analysis']
        self.assertEqual(analysis['schema'], 'tender_analysis_v1')
        self.assertEqual(analysis['governing']['reference']['value'], 'NWP-77-301')
        self.assertEqual(analysis['fields']['client'][0]['value'], 'Northwind Polymers Company')
        self.assertTrue(any(row['id'] == 'REQ-2' and row['evidence_needed'] == ['CVs of proposed staff']
                            for row in analysis['matrix']))
        self.assertEqual(analysis['inputs'], {'tender_sources': 1, 'ai_used': False, 'earlier_proposals_used': False,
                                              'standard_text_used': False})
        self.assertFalse(QuoteTechnicalProposalVersion.objects.filter(quote=self.quote).exists())
        self.assertFalse(QuoteTenderScope.objects.filter(quote=self.quote).exists())
        self.assertNotIn('analysis', body['job']['summary'])   # the job status stays small
        self.assertNotIn('catalogued_requirements', body['job']['summary'])
        self.assertNotIn('read_sources', body['job']['summary'])
        latest = self.api.get(f'/api/v1/sales/quotes/{self.quote.pk}/workspace/jobs/latest/').json()
        self.assertIsNone(latest['job'])   # the build status ignores analysis jobs

    def test_optional_table_timeout_keeps_analysis_and_reports_the_review_gap(self):
        from apps.sales.tender_analysis import AnalysisStageTimeout

        with patch('apps.sales.tender_analysis.read_tender_pdfs',
                   side_effect=AnalysisStageTimeout('Read tender tables and forms', 420)):
            result, body = self.analyse()
        self.assertEqual(result['status'], 'succeeded')
        self.assertIn('exceeded 420 seconds', body['analysis']['table_errors'][0])
        self.assertEqual(body['analysis']['quantity_tables'], [])
        self.assertEqual(body['analysis']['client_forms'], {})
        self.assertEqual(body['job']['summary']['stage'], 'analysis_complete')
        self.assertNotIn('analysis', body['job']['summary'])

    def test_job_progress_is_visible_without_exposing_the_large_analysis(self):
        result, body = self.analyse()
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(body['job']['summary']['stage'], 'analysis_complete')
        self.assertEqual(body['job']['summary']['message'],
                         'Tender analysis complete; proposal writing can begin')
        self.assertNotIn('analysis', body['job']['summary'])

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_status_poll_retries_a_queued_job_without_waiting_for_beat(self):
        job = ProposalBuildJob.objects.create(
            quote=self.quote, requested_by=self.actor, status='queued',
            summary={'dispatch_attempt_at': (timezone.now() - timedelta(seconds=31)).isoformat()},
        )
        with patch('apps.sales.proposal_engine_service.proposal_task') as task:
            returned = job_status(self.actor, self.quote.pk, job.pk)
        task.return_value.delay.assert_called_once_with(str(job.pk))
        self.assertEqual(returned['summary']['stage'], 'queued_for_worker')
        self.assertNotIn('dispatch_attempt_at', returned['summary'])

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_status_poll_returns_a_running_job_with_an_expired_lease_to_the_worker(self):
        # The attempt failed (or its worker stopped): without Beat the page showed its last stage for ever.
        job = ProposalBuildJob.objects.create(
            quote=self.quote, requested_by=self.actor, status='running', attempts=1, error_code='build_failed',
            lease_until=timezone.now() - timedelta(seconds=1),
            summary={'stage': 'render_documents', 'message': 'Rendering the controlled Word and PDF proposal'},
        )
        with patch('apps.sales.proposal_engine_service.proposal_task') as task:
            job_status(self.actor, self.quote.pk, job.pk)
            job_status(self.actor, self.quote.pk, job.pk)   # a second poll within 30 s sends nothing more
        task.return_value.delay.assert_called_once_with(str(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, 'running')   # the worker's claim retries it or marks it failed

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_status_poll_leaves_a_running_job_with_a_live_lease_alone(self):
        job = ProposalBuildJob.objects.create(
            quote=self.quote, requested_by=self.actor, status='running', attempts=1,
            lease_until=timezone.now() + timedelta(minutes=10), summary={'stage': 'render_documents'},
        )
        with patch('apps.sales.proposal_engine_service.proposal_task') as task:
            job_status(self.actor, self.quote.pk, job.pk)
        task.return_value.delay.assert_not_called()

    def test_an_expired_job_that_spent_its_attempts_ends_failed_instead_of_running(self):
        job = ProposalBuildJob.objects.create(
            quote=self.quote, requested_by=self.actor, status='running', attempts=MAX_ATTEMPTS,
            error_code='build_failed', lease_until=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(run_build_job(job.pk), {'processed': False})
        job.refresh_from_db()
        self.assertEqual((job.status, job.error_code), ('failed', 'attempts_exhausted'))

    def test_dispatch_failure_is_visible_and_keeps_the_durable_job_retryable(self):
        job = ProposalBuildJob.objects.create(
            quote=self.quote, requested_by=self.actor, status='queued',
        )
        with patch('apps.sales.proposal_engine_service.proposal_task') as task:
            task.return_value.delay.side_effect = RuntimeError('synthetic broker unavailable')
            self.assertFalse(_dispatch(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, 'queued')
        self.assertEqual(job.summary['stage'], 'dispatch_retry')
        self.assertEqual(job.summary['message'], 'Worker queue unavailable; retrying automatically')
        visible = _serialize_job(job)['summary']
        self.assertNotIn('dispatch_attempt_at', visible)
        self.assertNotIn('dispatch_error', visible)

    def test_instruction_manifest_reaches_the_planner_only_for_the_current_snapshot(self):
        order = 'Technical proposal shall follow the below order:\n1. Work schedule\n2. Quality assurance'
        with patch(__name__ + '.OUTLINE', order):
            _, body = self.analyse()
            _, sources, _ = tender(self.selection.source_keys)
        manifest = body['analysis']['submission_manifest']
        self.assertEqual(manifest['basis'], 'tender_instructions')
        self.assertEqual([row['title'] for row in manifest['sections']], ['Work schedule', 'Quality assurance'])
        with patch('apps.sales.proposal_engine_service.tailored_engine_enabled', return_value=True), \
                patch('apps.sales.rft_structure.instruction_order', return_value=None) as read_order:
            planned = _proposal_structure(self.quote, self.actor, sources, 'tender-snapshot')
            read_order.assert_not_called()
            self.assertEqual(planned['derived'], 'tender_instructions')
            changed = _proposal_structure(self.quote, self.actor, sources, 'new-snapshot')
            self.assertEqual(changed['derived'], 'company_standard')

    def test_source_guard_leaves_out_an_unconfirmed_proposal_and_keeps_a_confirmed_one(self):
        self.selection.source_keys = ['synthetic:tender', 'synthetic:old']
        _, body = self.analyse()
        analysis = body['analysis']
        self.assertEqual(analysis['excluded_sources'], ['synthetic:old'])
        self.assertEqual([(item['source_key'], item['confirmed']) for item in analysis['source_guard']],
                         [('synthetic:old', False)])
        self.assertNotIn('REQ-OLD', [row['id'] for row in analysis['matrix']])
        _, body = self.analyse({'confirm_sources': ['synthetic:old']})
        self.assertEqual(body['analysis']['excluded_sources'], [])
        self.assertIn('REQ-OLD', [row['id'] for row in body['analysis']['matrix']])

    def test_confirming_a_file_outside_the_selection_is_refused(self):
        response = self.api.post(self.url, {'confirm_sources': ['synthetic:other']}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_a_copy_source_reached_during_analysis_fails_the_job(self):
        from apps.sales.technical_proposal_authoring import standard_pool

        def copying_analysis(*args, **kwargs):
            standard_pool('unused.json')

        with patch('proposal_engine.tender_analysis.analyse', side_effect=copying_analysis):
            response = self.api.post(self.url, {}, format='json')
            result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'failed')
        job = ProposalBuildJob.objects.get(quote=self.quote)
        self.assertEqual(job.error_code, 'prohibited_input')
        self.assertIn('DEC-TP-004', job.summary['message'])

    def test_outsider_cannot_request_or_read_the_analysis(self):
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertIn(outsider.post(self.url, {}, format='json').status_code, (403, 404))
        self.assertIn(outsider.get(self.url).status_code, (403, 404))
        self.assertFalse(ProposalBuildJob.objects.filter(quote=self.quote).exists())
