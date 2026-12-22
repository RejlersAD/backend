"""Technical proposal generation from tender documents (DEC-TP-001, authored mode).

Real authorization, private storage, document versioning, review binding, jobs, versions and
LibreOffice rendering. Replaced boundaries: the analysis-backed tender selection (synthetic tender
text) and the AI provider (a deterministic writer that cites the excerpts it is given).
"""
from datetime import date
from decimal import Decimal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db.models import F, Q
from django.test import TestCase, override_settings
from django.urls import include, path
from rest_framework.routers import DefaultRouter
from rest_framework.test import APIClient

from apps.rbac.route_guard import secure_module_endpoints
from apps.sales.models import (
    Client, Deal, OpportunityWorkspaceUpload, ProposalBuildJob, Quote, QuoteTechnicalProposalVersion,
)
from apps.sales.proposal_engine_service import run_build_job
from proposal_engine.precedence import apply_precedence
from apps.sales.views import QuoteViewSet

from .access_fixtures import deny_sales_action, grant_sales_actions

router = DefaultRouter()
router.register('quotes', QuoteViewSet, basename='proposal-engine-quotes')
urlpatterns = [path('api/v1/sales/', include(router.urls))]
secure_module_endpoints(urlpatterns)

REQUIREMENTS = [
    {'id': 'REQ-1', 'requirement_text': 'The Contractor shall perform a FEED study for the replacement of the firewater network.',
     'source_file': 'Request for Tender.pdf', 'page': 3, 'clause_location': '2.1', 'requirement_categories': ['technical']},
    {'id': 'REQ-2', 'requirement_text': 'The Contractor shall comply with Company HSE requirements during site visits.',
     'source_file': 'Request for Tender.pdf', 'page': 5, 'clause_location': '4.2', 'requirement_categories': ['hse']},
    {'id': 'REQ-3', 'requirement_text': 'The Contractor shall submit the deliverables for review and approval.',
     'source_file': 'Scope of Work.pdf', 'page': 2, 'clause_location': '3', 'requirement_categories': ['submission']},
]
TENDER_TEXT = ('RFT Number: 6000123456. The bid shall remain valid for 120 days. Scope 1: FEED for replacement of the '
               'firewater network at the field. Scope 2: study for vibration control of the pipe rack. Deliverables '
               'include reports, drawings and datasheets. The schedule shall not exceed 6 months.')
OUTLINE = (
    'TECHNICAL BID STRUCTURE\n1. QUALIFICATION STATEMENT\n2. TECHNICAL BID\n'
    '2.1. PREVIOUS EXPERIENCE\n2.2. RESOURCES\n2.3. METHOD STATEMENT / EXECUTION\n'
    '2.4. WORK SCHEDULE\n2.5. PROPOSED SUBCONTRACTORS\n2.6. SPECIFIC HSE REQUIREMENTS\n'
    '7. COMPLIANCE MATRIX'
)


def fake_provider(payload, schema, *, instructions='', output_token_limit=3500):
    ids = [item['id'] for item in payload['excerpts']]
    if 'packages' in schema['properties']:
        return {'status': 'completed', 'proposal': {'packages': [
            {'title': 'FEED for replacement of the firewater network', 'citations': ids[:1]},
            {'title': 'Vibration control study of the pipe rack', 'citations': ids[:1]}], 'open_points': []}}
    return {'status': 'completed', 'proposal': {'open_points': ['Confirm site access dates'], 'blocks': [
        {'type': 'heading', 'text': 'Approach', 'items': [], 'columns': [], 'rows': [], 'citations': []},
        {'type': 'paragraph', 'text': f"Rejlers will deliver {payload['part']['heading'].lower()} as required.",
         'items': [], 'columns': [], 'rows': [], 'citations': ids[:2]},
        {'type': 'paragraph', 'text': 'An unsupported claim with no source.', 'items': [], 'columns': [], 'rows': [],
         'citations': ['NOT-AN-EXCERPT']},
        {'type': 'table', 'text': '', 'items': [], 'columns': ['Item', 'Detail'], 'rows': [['FEED', 'Report']],
         'citations': ids[:1]},
    ]}}


@override_settings(ROOT_URLCONF=__name__, SALES_PROPOSAL_ENGINE='standard', SALES_PROPOSAL_CONVERTER='libreoffice')
def tender(requirements, sources):
    """gather_tender's result for fixed requirements: (active, sources, precedence)."""
    requirements = [dict(item, source_id=item.get('source_id') or item['source_file'],
                         source_identity=item.get('source_identity') or item['source_file']) for item in requirements]
    sources = structured_sources(sources)
    precedence = apply_precedence(requirements, [], sources)
    return precedence['active'], sources, precedence


def structured_sources(sources):
    result = []
    for index, source in enumerate(sources):
        chunks = list(source['chunks'])
        governing = source.get('source_name') == 'Request for Tender.pdf'
        if governing and not any('TECHNICAL BID STRUCTURE' in chunk['text'] for chunk in chunks):
            chunks.append({'location': 'page 2', 'text': OUTLINE})
        key = source.get('source_key') or ('synthetic:tender' if governing else f'synthetic:{index}')
        result.append({'parse_status': 'ready', **source, 'source_key': key, 'chunks': chunks})
    return result


# The standard engine is opt-in (DEC-TP-001 default 'legacy'); these tests exercise it explicitly.
@override_settings(SALES_PROPOSAL_ENGINE='standard', SALES_PROPOSAL_CONVERTER='libreoffice')
class AuthoredProposalTests(TestCase):
    def setUp(self):
        storage = TemporaryDirectory(prefix='sales-proposal-authored-')
        self.addCleanup(storage.cleanup)
        settings = override_settings(SALES_ATTACHMENT_ROOT=storage.name)
        settings.enable()
        self.addCleanup(settings.disable)
        users = get_user_model().objects
        self.actor = users.create_user('authored-preparer', email='authored-preparer@example.test')
        self.outsider = users.create_user('authored-outsider', email='authored-outsider@example.test')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_proposals')
        customer = Client.objects.create(client_code='AUTHORED-CLIENT', company_name='Synthetic Operator',
                                         industry_type='other', account_manager=self.actor)
        self.deal = Deal.objects.create(deal_code='Q-109002', deal_name='Firewater FEED Works', client=customer,
                                        owner=self.actor, submission_due_date=date(2026, 12, 1))
        self.quote = Quote.objects.create(
            quote_number='PROP-AUTHORED-001', deal=self.deal, client=customer, prepared_by=self.actor,
            subtotal=Decimal('1'), total_amount=Decimal('1'), currency='AED',
            issue_date=date(2026, 11, 1), valid_until=date(2026, 12, 31))
        self.api = APIClient()
        self.api.force_authenticate(self.actor)
        self.url = f'/api/v1/sales/quotes/{self.quote.pk}/workspace/'

        selection = SimpleNamespace(source_keys=['synthetic:tender'])
        report = SimpleNamespace(snapshot='tender-snapshot', status='ready')
        for target, effect in (
            ('apps.sales.proposal_engine_service._selection', lambda quote, actor: (selection, report, [])),
            ('apps.sales.technical_proposal_authoring.gather_tender', lambda quote, actor, keys: tender(REQUIREMENTS, [
                {'source_name': 'Request for Tender.pdf', 'chunks': [{'location': 'page 1', 'text': TENDER_TEXT}]}])),
            ('apps.sales.email_ai_provider.analyze_technical_proposal_sources', fake_provider),
        ):
            patcher = patch(target, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def generate(self, api=None):
        return (api or self.api).post(self.url + 'generate/', {}, format='json')

    def build(self):
        response = self.generate()
        self.assertEqual(response.status_code, 202, response.content)
        result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        return QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])

    def proposal_documents(self):
        # Files at the top of the Proposal folder plus the generated PDF, which is filed in
        # "2. Technical Proposal" next to the topic subfolders each build fills (DEC-TP-001).
        from django.db.models import Q
        return OpportunityWorkspaceUpload.objects.filter(
            Q(subfolder__isnull=True) | Q(subfolder__name='2. Technical Proposal', subfolder__parent__isnull=True,
                                          name__endswith='Technical Proposal.pdf'),
            workspace__opportunity=self.deal, folder_key='proposal', status='ready')

    def test_each_version_produces_one_pdf_deliverable_as_a_document_version(self):
        first = self.build()
        second = self.build()
        uploads = self.proposal_documents()
        current = uploads.filter(Q(document__isnull=True) | Q(document__head_upload_id=F('pk')))
        self.assertEqual(current.count(), 1)                       # one proposal document
        self.assertEqual(current.get().name, 'Q-109002 Technical Proposal.pdf')
        self.assertEqual(sorted(uploads.values_list('version_number', flat=True)), [1, 2])  # V1, V2
        self.assertEqual((first.version, second.version), (1, 2))
        response = self.api.get(self.url + 'pdf/', {'version': 2})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF'))
        word = self.api.get(self.url + 'docx/', {'version': 2})
        self.assertEqual(word.status_code, 200)
        self.assertTrue(b''.join(word.streaming_content).startswith(b'PK'))
        self.assertEqual(self.proposal_documents().filter(name__endswith='.docx').count(), 0)  # Word not in folder

    def test_ai_usage_evidence_is_kept_in_the_version_and_the_ai_budget_ledger(self):
        from apps.ai_budget.models import AISpend

        def metered(payload, schema, **kwargs):
            return {**fake_provider(payload, schema, **kwargs), 'provider': 'anthropic', 'model': 'claude-sonnet-5-5',
                    'usage': {'available': True, 'input_tokens': 1000, 'output_tokens': 500}}

        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=metered):
            meta = self.build().content['build_meta']
        usage = meta['ai_usage']
        self.assertGreater(usage['requests'], 0)
        self.assertEqual((usage['completed'], usage['input_tokens']), (usage['requests'], 1000 * usage['requests']))
        self.assertEqual([m['model'] for m in usage['models']], ['claude-sonnet-5-5'])
        self.assertEqual(Decimal(usage['cost_usd']), Decimal('0.007') * usage['requests'])
        spend = AISpend.objects.filter(source='technical-proposal', request_id=meta['job_id'])
        self.assertEqual(spend.count(), usage['requests'])
        self.assertEqual(sum(row.cost_usd for row in spend), Decimal(usage['cost_usd']))

    def test_content_is_traceable_and_unsupported_statements_are_removed(self):
        content = self.build().content
        self.assertEqual(content['template_version'], 'rejlers_authored_v1')
        self.assertEqual([s['key'] for s in content['sections']], [
            'cover', 'letter', 'qs', 'rft-2', 'experience', 'resources', 'execution',
            'schedule', 'subcontractors', 'hse', 'compliance',
        ])
        execution = next(s for s in content['sections'] if s['key'] == 'execution')
        self.assertIn('SCOPE 1: FEED FOR REPLACEMENT OF THE FIREWATER NETWORK',
                      [b['text'] for b in execution['blocks'] if b['type'] == 'heading'])
        texts = ' '.join(p['text'] for s in content['sections'] for p in s['paragraphs'])
        self.assertNotIn('unsupported claim', texts)
        self.assertTrue(all(p['evidence_ids'] for p in execution['paragraphs']))
        codes = {f['code'] for f in content['build_findings']}
        self.assertTrue({'UNSUPPORTED_STATEMENT_REMOVED', 'EVIDENCE_REQUIRED', 'OPEN_POINT'} <= codes)
        self.assertEqual(content['build_meta']['facts']['rft_number']['value'], '6000123456')
        self.assertTrue(any(row['compliance_status'] == 'Addressed' for row in content['compliance_matrix']))
        self.assertFalse(content['publication_validation']['ready'])  # evidence + approvals outstanding
        self.assertIn('REQ-1', content['evidence_registry'])

    def test_generated_pdf_is_attached_to_the_review_canvas(self):
        self.build()
        review = self.api.get(f'/api/v1/sales/quotes/{self.quote.pk}/review/')
        self.assertEqual(review.status_code, 200, review.content)
        self.assertIn('Q-109002 Technical Proposal.pdf', str(review.content))

    def test_section_rebuild_keeps_other_sections_and_their_approvals(self):
        version = self.build()
        response = self.api.post(self.url + 'review/', {
            'expected_version': version.version, 'section_key': 'qs', 'approved': True,
            'reason': 'checked', 'compliance_matrix': version.content['compliance_matrix']}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        latest = QuoteTechnicalProposalVersion.objects.filter(quote=self.quote).order_by('-version').first()
        rebuild = self.api.post(self.url + 'sections/schedule/regenerate/',
                                {'expected_version': latest.version, 'reason': 'Use months, not weeks'}, format='json')
        self.assertEqual(rebuild.status_code, 202, rebuild.content)
        result = run_build_job(rebuild.json()['job']['id'])
        rebuilt = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])
        sections = {s['key']: s for s in rebuilt.content['sections']}
        self.assertTrue(sections['qs']['approved'])
        self.assertFalse(sections['schedule']['approved'])
        self.assertEqual(self.proposal_documents().count(), 2)  # same document, next version

    def test_ai_service_failure_fails_the_build_instead_of_storing_empty_sections(self):
        rejected = {'status': 'failed', 'error_code': 'provider_request', 'proposal': None}
        response = self.generate()
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', return_value=rejected),                 patch('apps.sales.technical_proposal_authoring.RETRY_DELAY_SECONDS', 0):
            result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(QuoteTechnicalProposalVersion.objects.filter(quote=self.quote).exists())
        job = self.api.get(self.url + f"jobs/{response.json()['job']['id']}/").json()
        self.assertEqual((job.get('job') or job).get('error_code'), 'ai_provider_unavailable')

    def test_a_part_the_ai_service_cannot_draft_keeps_the_previous_text(self):
        version = self.build()
        schedule = next(s for s in version.content['sections'] if s['key'] == 'schedule')

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            if (payload.get('part') or {}).get('heading') == 'WORK SCHEDULE':
                return {'status': 'unavailable', 'error_code': 'provider_unavailable', 'proposal': None}
            return fake_provider(payload, schema, instructions=instructions)
        response = self.generate()
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider),                 patch('apps.sales.technical_proposal_authoring.RETRY_DELAY_SECONDS', 0):
            result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        rebuilt = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])
        kept = next(s for s in rebuilt.content['sections'] if s['key'] == 'schedule')
        self.assertEqual(kept['blocks'], schedule['blocks'])
        self.assertIn('PART_KEPT_FROM_PREVIOUS', [f['code'] for f in kept['findings']])
        self.assertNotIn('SECTION_NOT_DRAFTED', [f['code'] for f in kept['findings']])

    def out_of_credit_from(self, heading):
        """A provider that writes normally until `heading`, then reports an exhausted account.
        Records every request sent after the first billing refusal."""
        state = {'tripped': False, 'after': [], 'calls': 0}

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            state['calls'] += 1
            if state['tripped']:
                state['after'].append((payload.get('part') or {}).get('heading'))
            if state['tripped'] or (payload.get('part') or {}).get('heading') == heading:
                state['tripped'] = True
                return {'status': 'failed', 'error_code': 'provider_billing', 'proposal': None}
            return fake_provider(payload, schema, instructions=instructions)
        return provider, state

    def run_with(self, provider, body=None):
        response = self.api.post(self.url + 'generate/', body or {}, format='json')
        self.assertEqual(response.status_code, 202, response.content)
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider), \
                patch('apps.sales.technical_proposal_authoring.RETRY_DELAY_SECONDS', 0):
            result = run_build_job(response.json()['job']['id'])
        return result, ProposalBuildJob.objects.get(pk=response.json()['job']['id'])

    def test_out_of_credit_stops_requests_keeps_drafted_content_and_blocks_publication(self):
        provider, state = self.out_of_credit_from('WORK SCHEDULE')
        result, job = self.run_with(provider)
        self.assertEqual(result['status'], 'succeeded', result)
        self.assertEqual(state['after'], [])                       # nothing sent after the refusal
        self.assertEqual((job.status, job.error_code), ('succeeded', 'ai_provider_billing'))
        self.assertEqual(job.summary['incomplete']['reason'], 'provider_billing')
        content = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version']).content
        incomplete = content['build_meta']['ai_incomplete']
        self.assertEqual(incomplete['reason'], 'provider_billing')
        self.assertIn('schedule', incomplete['sections'])
        self.assertNotIn('execution', incomplete['sections'])
        sections = {s['key']: s for s in content['sections']}
        # Drafted before the refusal: kept. Deterministic parts are unaffected.
        self.assertTrue(any(b['type'] == 'paragraph' for b in sections['execution']['blocks']))
        self.assertIn('SECTION_NOT_DRAFTED', [f['code'] for f in sections['schedule']['findings']])
        self.assertTrue(any('(provider_billing)' in f['message'] for f in sections['schedule']['findings']))
        billing = [f for f in content['build_findings'] if f['code'] == 'AI_PROVIDER_BILLING']
        self.assertEqual([f['severity'] for f in billing], ['ERROR'])
        self.assertIn('insufficient credit', billing[0]['message'])
        self.assertNotIn('credit balance', str(content))           # no provider wording stored
        self.assertFalse(content['publication_validation']['ready'])
        shown = self.api.get(self.url + f'jobs/{job.pk}/').json()
        self.assertEqual((shown.get('job') or shown)['error_code'], 'ai_provider_billing')

    def test_out_of_credit_on_every_request_saves_no_version_and_sends_fewer_requests(self):
        calls = []

        def counting(payload, schema, *, instructions='', output_token_limit=3500):
            calls.append(1)
            return fake_provider(payload, schema, instructions=instructions)
        version = self.run_with(counting)[0]['version']
        provider, state = self.out_of_credit_from(None)
        state['tripped'] = True
        result, job = self.run_with(provider)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual((job.status, job.error_code), ('failed', 'ai_provider_billing'))
        self.assertEqual(list(QuoteTechnicalProposalVersion.objects.filter(quote=self.quote)
                              .values_list('version', flat=True)), [version])   # current version unchanged
        self.assertLess(state['calls'], len(calls))

    def test_retry_after_credit_is_restored_drafts_only_incomplete_sections_and_keeps_approvals(self):
        provider, _ = self.out_of_credit_from('WORK SCHEDULE')
        first = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=self.run_with(provider)[0]['version'])
        response = self.api.post(self.url + 'review/', {
            'expected_version': first.version, 'section_key': 'qs', 'approved': True,
            'reason': 'checked', 'compliance_matrix': first.content['compliance_matrix']}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        approved = QuoteTechnicalProposalVersion.objects.filter(quote=self.quote).order_by('-version').first()
        incomplete = set(approved.content['build_meta']['ai_incomplete']['sections'])
        sent = []

        def funded(payload, schema, *, instructions='', output_token_limit=3500):
            sent.append((payload.get('part') or {}).get('heading'))
            return fake_provider(payload, schema, instructions=instructions)
        result, job = self.run_with(funded, {'retry_incomplete': True})
        self.assertEqual((result['status'], job.error_code), ('succeeded', ''), result)
        self.assertEqual(set(job.summary['retry_sections']), incomplete)
        retried = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version']).content
        sections = {s['key']: s for s in retried['sections']}
        before = {s['key']: s for s in approved.content['sections']}
        self.assertTrue(sections['qs']['approved'])                                      # approval kept
        self.assertEqual(sections['execution']['blocks'], before['execution']['blocks'])  # drafted text kept
        self.assertNotIn('ai_incomplete', retried['build_meta'])
        self.assertNotIn('AI_PROVIDER_BILLING', [f['code'] for f in retried['build_findings']])
        self.assertFalse(any('(provider_' in f['message'] for f in retried['build_findings']))
        self.assertIn('WORK SCHEDULE', sent)
        kept_parts = {b['text'] for b in before['execution']['blocks'] if b['type'] == 'part'}
        self.assertTrue(kept_parts)
        self.assertFalse(kept_parts & set(sent))                   # complete sections are not re-sent

    def test_retry_incomplete_is_refused_when_nothing_is_incomplete_or_malformed(self):
        self.build()
        for body in ({'retry_incomplete': True}, {'retry_incomplete': 'yes'}):
            with self.subTest(body=body):
                response = self.api.post(self.url + 'generate/', body, format='json')
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(ProposalBuildJob.objects.filter(status__in=('queued', 'running')).exists())

    def test_latest_tender_bulletin_replaces_the_rft_requirement_everywhere(self):
        from apps.sales.tender_requirements import extract_tender_requirements

        def doc(pk, path, text):
            return {'source_id': pk, 'source_identity': f'id-{pk}', 'source_name': path.rsplit('/', 1)[-1],
                    'source_path': path, 'folder': 'tender', 'parse_status': 'ready',
                    'chunks': [{'location': 'page 1', 'text': text}]}

        sources = [
            doc(1, '02_RFT/Request for Tender.pdf',
                'RFT Number: 6000123456. The bid shall remain valid for 90 days.\n'
                '4.2 The Contractor shall submit the FEED report within 8 weeks of award.\n'
                '4.3 The Contractor shall provide a monthly progress report to the Company.\n'),
            doc(2, '03_TBs/TB-02/Tender Bulletin Form-Final.docx',
                'Tender Bulletin No. 2. The bid shall remain valid for 120 days.\n'
                '1. Clause 4.2 is replaced as follows: The Contractor shall submit the FEED report within '
                '12 weeks of award.\n'),
        ]

        def gather(quote, actor, keys):
            selected = structured_sources(sources)
            requirements, amendments, _ = extract_tender_requirements(selected)
            precedence = apply_precedence(requirements, amendments, selected)
            return precedence['active'], selected, precedence

        with patch('apps.sales.technical_proposal_authoring.gather_tender', side_effect=gather):
            version = self.build()
        content = version.content
        texts = [row['requirement_text'] for row in content['requirement_matrix']]
        self.assertFalse(any('8 weeks' in text for text in texts), texts)
        self.assertTrue(any('12 weeks' in text for text in texts), texts)
        self.assertTrue(content['requirement_matrix'][0]['authority'].startswith('Tender Bulletin 2'))
        self.assertTrue(any('8 weeks' in row['requirement_text'] for row in content['superseded_requirements']))
        self.assertEqual(content['tender_bulletins'][0]['authority'], 'Tender Bulletin 2')
        self.assertTrue(content['amendments'] and content['amendments'][0]['applied'])
        self.assertEqual(content['build_meta']['facts']['validity_days']['value'], '120')
        codes = [f['code'] for f in content['build_findings']]
        self.assertIn('TB_REQUIREMENTS_SUPERSEDED', codes)
        self.assertIn('TB_FACT_OVERRIDE', codes)
        matrix_sources = {row['requirement_id']: row['authority'] for row in content['compliance_matrix']}
        self.assertIn('Tender Bulletin 2', matrix_sources.values())

    def test_technical_proposal_folder_is_updated_in_place_as_new_document_versions(self):
        from io import BytesIO
        from uuid import uuid4

        from django.core.files.uploadedfile import SimpleUploadedFile
        from docx import Document

        from apps.sales.models import OpportunityWorkspaceUpload
        from apps.sales.private_attachments import (create_private_subfolder, download_private_file,
                                                    private_file_versions, upload_private_file)

        root = create_private_subfolder(self.deal, self.actor, 'proposal', '2. Technical Proposal')
        cover = create_private_subfolder(self.deal, self.actor, 'proposal', '0_Cover', parent_id=root['id'])
        letter = Document()
        letter.add_paragraph('Our Ref. No. Q-101505 Rev. 0 Technical Proposal')
        letter.add_paragraph('RFT Number: 6000116210')
        buffer = BytesIO()
        letter.save(buffer)
        upload_private_file(self.deal, self.actor, 'proposal', SimpleUploadedFile(
            'Letter T Q1505.docx', buffer.getvalue()), uuid4(), subfolder_id=cover['id'])
        cover_page = Document()
        cover_page.add_paragraph('TECHNICAL PROPOSAL Q-101505 SUBMITTED TO ADNOC ONSHORE')
        cover_page.add_paragraph('REV 0, 1st October 2025')
        buffer = BytesIO()
        cover_page.save(buffer)
        upload_private_file(self.deal, self.actor, 'proposal', SimpleUploadedFile(
            'Cov Page Q-101505.docx', buffer.getvalue()), uuid4(), subfolder_id=cover['id'])
        url = self.url + 'folder-update/'

        preview = self.api.get(url)
        self.assertEqual(preview.status_code, 200, preview.content)
        files = {item['path']: item for item in preview.json()['files']}
        self.assertEqual(files['0_Cover/Letter T Q1505.docx']['status'], 'updated')
        self.assertEqual(files['0_Cover/Letter T Q1505.docx']['output'], '0_Cover/Letter T Q9002.docx')
        self.assertEqual(preview.json()['new']['rft_number'], '6000123456')     # from the tender
        letter_row = OpportunityWorkspaceUpload.objects.get(name='Letter T Q1505.docx')
        self.assertEqual(OpportunityWorkspaceUpload.objects.filter(document=letter_row.document).count(), 1)

        self.assertEqual(self.api.post(url, {}, format='json').status_code, 400)   # request_id required
        request_id = str(uuid4())
        applied = self.api.post(url, {'request_id': request_id}, format='json')
        self.assertEqual(applied.status_code, 200, applied.content)
        self.assertEqual(len(applied.json()['stored']), 2)
        letter_row.refresh_from_db()
        head = letter_row.document.head_upload
        self.assertEqual((head.version_number, head.name), (2, 'Letter T Q9002.docx'))
        self.assertEqual(head.previous_upload_id, letter_row.pk)   # the original stays as version 1
        versions = private_file_versions(self.deal, self.actor, 'proposal', f'radai-{head.pk}')
        self.assertEqual(len(versions['versions']), 2)
        handle, _ = download_private_file(self.deal, self.actor, 'proposal', f'radai-{head.pk}')
        with handle:
            texts = [p.text for p in Document(handle).paragraphs]
        self.assertEqual(texts, ['Our Ref. No. Q-109002 Rev. 0 Technical Proposal', 'RFT Number: 6000123456'])
        # A retried apply with the same request id stores nothing new.
        again = self.api.post(url, {'request_id': request_id}, format='json')
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(OpportunityWorkspaceUpload.objects.filter(document=letter_row.document).count(), 2)

        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertIn(outsider.get(url).status_code, (400, 403, 404))
        self.assertIn(outsider.post(url, {'request_id': str(uuid4())}, format='json').status_code, (400, 403, 404))

    def test_a_new_bid_starts_its_folder_from_a_past_bid_and_generation_fills_it(self):
        from io import BytesIO
        from uuid import uuid4

        from django.core.files.uploadedfile import SimpleUploadedFile
        from docx import Document

        from apps.sales.models import OpportunityWorkspaceUpload
        from apps.sales.private_attachments import create_private_subfolder, download_private_file, upload_private_file

        past = Deal.objects.create(deal_code='Q-101505', deal_name='Past study', client=self.deal.client,
                                   owner=self.actor, submission_due_date=date(2025, 9, 1))
        root = create_private_subfolder(past, self.actor, 'proposal', '2. Technical Proposal')
        bid = create_private_subfolder(past, self.actor, 'proposal', '2_ Technical bid', parent_id=root['id'])
        plan = Document()
        for heading in ('INTRODUCTION', 'QUALITY MANAGEMENT PLAN', 'HEALTH, SAFETY AND ENVIRONMENT (HSE) PLAN'):
            plan.add_heading(heading, 1)
            plan.add_paragraph(f'Q-101505 previous bid {heading.lower()} text.')
        buffer = BytesIO()
        plan.save(buffer)
        upload_private_file(past, self.actor, 'proposal', SimpleUploadedFile('Execution Plan (Q-101505).docx',
                                                                            buffer.getvalue()), uuid4(), subfolder_id=bid['id'])
        url = self.url + 'folder-source/'

        listed = self.api.get(url).json()
        self.assertFalse(listed['has_folder'])
        self.assertEqual([c['deal_code'] for c in listed['candidates']], ['Q-101505'])
        copied = self.api.post(url, {'source_deal_id': listed['candidates'][0]['deal_id'],
                                     'request_id': str(uuid4())}, format='json')
        self.assertEqual(copied.status_code, 201, copied.content)
        names = {item['name'] for item in copied.json()['documents']}
        self.assertTrue({'Understanding of Scope/Understanding of Scope.docx',
                         'Project Execution Plan/Project Execution Plan.docx'} <= names, names)
        self.assertIn('Appendices/SoF.docx', names)   # not in the past bid: company template
        self.assertTrue(self.api.get(url).json()['has_folder'])
        self.assertEqual(self.api.post(url, {'source_deal_id': listed['candidates'][0]['deal_id'],
                                             'request_id': str(uuid4())}, format='json').status_code, 400)

        # Generating writes the drafted chapters and this bid's reference into the copied documents.
        response = self.generate()
        result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        from apps.sales.models import ProposalBuildJob
        self.assertEqual(ProposalBuildJob.objects.get(pk=response.json()['job']['id']).summary['folder']['status'],
                         'updated')
        qaqc = OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.deal,
                                                         name='Project Execution Plan.docx').first()
        head = qaqc.document.head_upload
        self.assertEqual(head.version_number, 2)
        handle, _ = download_private_file(self.deal, self.actor, 'proposal', f'radai-{head.pk}')
        with handle:
            texts = [p.text for p in Document(handle).paragraphs]
        self.assertIn('QUALITY MANAGEMENT PLAN', texts)
        self.assertNotIn('Q-101505 previous bid quality management plan text.', texts)
        self.assertTrue(any('Rejlers' in text for text in texts), texts)

    def test_generating_a_bid_without_a_folder_creates_and_fills_thomas_folder(self):
        from docx import Document

        from apps.sales.models import OpportunityFolder, OpportunityWorkspaceUpload, ProposalBuildJob
        from apps.sales.private_attachments import download_private_file

        response = self.generate()
        result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        folder = ProposalBuildJob.objects.get(pk=response.json()['job']['id']).summary['folder']
        self.assertEqual((folder['status'], folder['created_from']), ('updated', 'rejlers_template'))
        self.assertTrue(OpportunityFolder.objects.filter(workspace__opportunity=self.deal,
                                                         name='2. Technical Proposal').exists())
        uploads = OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.deal, status='ready')
        paths = {(upload.subfolder.name, upload.name) for upload in uploads.filter(
            folder_key='proposal', subfolder__parent__name='2. Technical Proposal').select_related('subfolder')}
        # Only the drafted topics get a document, in Word and as a PDF copy; the other topic folders
        # are there, empty, for the company's own documents.
        documents = {('Cover Letter', 'Cover Letter'), ('Understanding of Scope', 'Understanding of Scope'),
                     ('Methodology & Approach', 'Methodology & Approach'),
                     ('Project Execution Plan', 'Project Execution Plan'), ('Deliverables', 'Deliverables'),
                     ('Project Schedule', 'Project Schedule'), ('Appendices', 'Appendices'), ('Appendices', 'SoF')}
        self.assertEqual(paths, {(folder, f'{stem}.{kind}') for folder, stem in documents for kind in ('docx', 'pdf')})
        topics = set(OpportunityFolder.objects.filter(workspace__opportunity=self.deal,
                                                      parent__name='2. Technical Proposal').values_list('name', flat=True))
        self.assertTrue({'Executive Summary', 'Project Organization Chart', 'Key Personnel & CVs', 'Company Profile',
                         'Relevant Project References', 'Assumptions & Exclusions'} <= topics, topics)
        self.assertFalse(uploads.filter(folder_key='internal').exists())   # nothing generated in Internal
        # The bid folder structure (03_Proposal / 04_Internal) and the PDF filed in 2. Technical Proposal.
        roots = set(OpportunityFolder.objects.filter(workspace__opportunity=self.deal, parent__isnull=True)
                    .values_list('folder_key', 'name'))
        self.assertEqual(roots, {('proposal', '1. Budgetary Proposal'), ('proposal', '2. Technical Proposal'),
                                 ('proposal', '4. Bid Review'), ('internal', '1. Discipline Inputs'),
                                 ('internal', '2. KOM Presentation'), ('internal', '3. Sub-Contractor Quotes'),
                                 ('internal', '4. Costing Sheet'), ('internal', "5. TQ's")})
        self.assertEqual(list(uploads.filter(subfolder__name='2. Technical Proposal', subfolder__parent__isnull=True)
                              .values_list('name', flat=True)), [f'{self.deal.deal_code} Technical Proposal.pdf'])

        def text(name):
            upload = OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.deal, name=name).first()
            handle, _ = download_private_file(self.deal, self.actor, 'proposal', f'radai-{upload.document.head_upload_id}')
            with handle:
                document = Document(handle)
            return [p.text for p in document.paragraphs], document

        qaqc, _ = text('Project Execution Plan.docx')
        self.assertIn('QUALITY MANAGEMENT PLAN', qaqc)
        self.assertNotIn('[To be written for this tender]', qaqc)
        self.assertTrue(any('Rejlers' in line for line in qaqc), qaqc)
        _, sof = text('SoF.docx')
        cells = [cell.text for table in sof.tables for row in table.rows for cell in row.cells]
        self.assertNotIn('[Work package]', cells)          # filled from the drafted deliverables
        self.assertTrue(all(not any(ch.isdigit() for ch in cell) or cell.isdigit() for cell in cells), cells)

    def test_a_past_bids_folder_uploaded_as_zip_becomes_the_thomas_layout(self):
        import io
        import zipfile
        from uuid import uuid4

        from django.core.files.uploadedfile import SimpleUploadedFile
        from docx import Document

        from apps.sales.models import OpportunityWorkspaceUpload

        plan = Document()
        for heading in ('INTRODUCTION', 'QUALITY MANAGEMENT PLAN'):
            plan.add_heading(heading, 1)
            plan.add_paragraph('Q-101505 previous bid text.')
        docx_bytes = io.BytesIO()
        plan.save(docx_bytes)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as handle:
            base = 'Q-101505/03_Proposal/2. Technical Proposal/'
            handle.writestr(base + '2_ Technical bid/2.1 Project Execution Strategy/Execution Plan (Q-101505).docx',
                            docx_bytes.getvalue())
            handle.writestr(base + '0_Cover/Letter T Q1505.docx', docx_bytes.getvalue())
            handle.writestr('Q-101505/04_Internal/Costing.xlsx', b'not part of the technical proposal')
        url = self.url + 'folder-source/'
        response = self.api.post(url, {'file': SimpleUploadedFile('Q-101505 Technical Proposal.zip', archive.getvalue(),
                                                                  content_type='application/zip'),
                                       'request_id': str(uuid4())}, format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        names = set(OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.deal, folder_key='proposal',
                                                              status='ready').values_list('name', flat=True))
        self.assertTrue({'Understanding of Scope.docx', 'Project Execution Plan.docx', 'Cover Letter.docx'} <= names, names)
        self.assertNotIn('Letter T Q1505.docx', names)   # the past bid's letter became the Cover Letter
        self.assertNotIn('Costing.xlsx', names)
        self.assertNotIn('Execution Plan (Q-101505).docx', names)
        bad = self.api.post(url, {'file': SimpleUploadedFile('notes.txt', b'x'), 'request_id': str(uuid4())},
                            format='multipart')
        self.assertEqual(bad.status_code, 400)

    def test_the_sales_proposal_engineering_rules_reach_every_ai_drafted_part(self):
        seen = []

        def capture(payload, schema, *, instructions='', output_token_limit=3500):
            seen.append(instructions)
            return fake_provider(payload, schema, instructions=instructions, output_token_limit=output_token_limit)

        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=capture):
            self.build()
        self.assertTrue(seen)
        self.assertTrue(all('Senior Proposal Manager' in text and 'Tender Bulletin' in text
                            and 'never assume or invent' in text for text in seen))

    def test_a_proposal_can_be_built_without_ai(self):
        self.assertEqual(self.api.post(self.url + 'generate/', {'author': 'magic'}, format='json').status_code, 400)
        response = self.api.post(self.url + 'generate/', {'author': 'deterministic'}, format='json')
        self.assertEqual(response.status_code, 202, response.content)
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources',
                   side_effect=AssertionError('a no-AI build must not call the AI provider')):
            result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        version = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])
        self.assertEqual(version.content['build_meta']['author_mode'], 'deterministic')
        codes = [f['code'] for f in version.content['build_findings']]
        self.assertIn('DRAFTED_WITHOUT_AI', codes)
        self.assertIn('EDITORIAL_REVIEW_REQUIRED', codes)
        execution = next(s for s in version.content['sections'] if s['key'] == 'execution')
        # Approved standard text is used verbatim and cited.
        self.assertTrue(any(c.startswith('STD-') for b in execution['blocks'] for c in b.get('citations') or []))
        # Requirements are "Addressed" only where a section quotes them, never by keyword guess.
        blocks = [b for s in version.content['sections'] for b in s['blocks']]
        cited = {c for b in blocks for c in b.get('citations') or []}
        written = ' '.join(' '.join([str(b.get('text') or '')] + [str(i) for i in b.get('items') or []]
                                    + [' '.join(r) for r in b.get('rows') or []]) for b in blocks)
        texts = {row['id']: row['requirement_text'] for row in version.content['requirement_matrix']}
        for row in version.content['compliance_matrix']:
            if row['compliance_status'] == 'Addressed':
                self.assertTrue(row['requirement_id'] in cited
                                or ' '.join(texts[row['requirement_id']].split())[:60] in ' '.join(written.split()),
                                row['requirement_id'])
        summary = self.api.get(self.url + 'artifacts/review-summary/').json()
        self.assertIn('no AI', summary['proposal']['drafted_with'])

    def tender_pdf_with_figure(self):
        """A tender TOR (scope package P11111) with a captioned plot plan, uploaded to the Tender folder."""
        import io
        from uuid import uuid4

        import pymupdf
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image, ImageDraw

        from apps.sales.private_attachments import upload_private_file

        picture = Image.new('RGB', (640, 420), 'white')
        draw = ImageDraw.Draw(picture)
        for offset in range(0, 640, 40):
            draw.line([(offset, 0), (640 - offset, 420)], fill=(30, 60, 120), width=3)
        png = io.BytesIO()
        picture.save(png, format='PNG')
        document = pymupdf.open()
        page = document.new_page()
        page.insert_text((72, 72), 'Terms of reference: FEED for replacement of the firewater network.')
        page.insert_image(pymupdf.Rect(72, 100, 520, 400), stream=png.getvalue())
        page.insert_text((72, 420), 'Figure 2: Plot plan of the existing firewater network')
        upload, _ = upload_private_file(self.deal, self.actor, 'tender', SimpleUploadedFile(
            'TOR Firewater FEED.pdf', document.tobytes(), content_type='application/pdf'), uuid4())
        return upload['id'].removeprefix('radai-')

    def test_tender_figure_is_placed_in_the_method_statement_as_issued(self):
        pk = self.tender_pdf_with_figure()
        sources = [{'source_key': f'upload:{pk}', 'source_name': 'TOR Firewater FEED.pdf',
                    'source_path': 'RFT/1. SOW - P11111/TOR Firewater FEED.pdf',
                    'chunks': [{'location': 'page 1', 'text': 'Terms of reference: FEED for replacement of the '
                                                              'firewater network, scope of work and deliverables.'}]},
                   {'source_name': 'Request for Tender.pdf', 'chunks': [{'location': 'page 1', 'text': TENDER_TEXT}]}]
        with patch('apps.sales.technical_proposal_authoring.gather_tender',
                   side_effect=lambda quote, actor, keys: tender(REQUIREMENTS, sources)):
            version = self.build()
        execution = next(s for s in version.content['sections'] if s['key'] == 'execution')
        figures = [b for b in execution['blocks'] if b['type'] == 'figure']
        self.assertEqual(len(figures), 1, [b['type'] for b in execution['blocks']])
        figure = figures[0]
        self.assertEqual(figure['text'], 'Figure 1: Plot plan of the existing firewater network')
        self.assertEqual((figure['source'], figure['page']), ('RFT/1. SOW - P11111/TOR Firewater FEED.pdf', 1))
        self.assertTrue(figure['file_id'].startswith('figure:proposal-figures/'))
        # Kept in private storage, never as an opportunity document (no FIG-*.png in Internal).
        self.assertFalse(OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.deal,
                                                                   name__endswith='.png').exists())
        self.assertEqual(version.content['evidence_registry'][figure['figure_id']]['kind'], 'tender_figure')
        self.assertIn('TENDER_FIGURES_USED', [f['code'] for f in version.content['build_findings']])
        self.assertIn('Plot plan of the existing firewater network', self.pdf_text(version))
        # A reviewer may change the caption or remove the figure, but cannot add one.
        blocks = [dict(block, ref=index) for index, block in enumerate(execution['blocks'])]
        at = next(i for i, b in enumerate(blocks) if b['type'] == 'figure')
        url = self.url + 'sections/execution/content/'
        invented = {'expected_version': version.version, 'reason': 'x',
                    'blocks': blocks + [{'type': 'figure', 'text': 'Invented figure'}]}
        self.assertEqual(self.api.post(url, invented, format='json').status_code, 400)
        blocks[at]['text'] = 'Figure 1: Existing firewater network (tender plot plan)'
        edited = self.run_edit(self.api.post(url, {'expected_version': version.version, 'reason': 'Caption',
                                                   'blocks': blocks}, format='json'))
        kept = next(b for s in edited.content['sections'] if s['key'] == 'execution'
                    for b in s['blocks'] if b['type'] == 'figure')
        self.assertEqual((kept['text'], kept['file_id']), (blocks[at]['text'], figure['file_id']))
        self.assertIn('Existing firewater network (tender plot plan)', self.pdf_text(edited))

    def test_review_summary_and_unpriced_schedule_gate(self):
        from io import BytesIO
        from uuid import uuid4

        from django.core.files.uploadedfile import SimpleUploadedFile
        from docx import Document

        from apps.sales.private_attachments import create_private_subfolder, upload_private_file
        from apps.sales.proposal_workspace_service import publication_status

        from apps.sales.models import OpportunityFolder
        from apps.sales.private_attachments import SUBFOLDER_PREFIX

        self.build()   # creates and fills 2. Technical Proposal from the Rejlers template
        existing = OpportunityFolder.objects.get(workspace__opportunity=self.deal, name='2. Technical Proposal')
        root = {'id': SUBFOLDER_PREFIX + str(existing.pk)}
        self.assertTrue(create_private_subfolder)   # still available for bids that add their own folder
        schedule = Document()
        schedule.add_paragraph('PACKAGE-1 (OLD FACILITIES)')
        table = schedule.add_table(rows=2, cols=4)
        for cell, text in zip(table.rows[0].cells, ('ITEM', 'DESCRIPTION', 'RATE', 'TOTAL (USD)')):
            cell.text = text
        for cell, text in zip(table.rows[1].cells, ('1', 'Design', '1,250', 'Quoted')):
            cell.text = text
        buffer = BytesIO()
        schedule.save(buffer)
        upload_private_file(self.deal, self.actor, 'proposal', SimpleUploadedFile(
            'Pricing Schedule Rev 1.docx', buffer.getvalue()), uuid4(), subfolder_id=root['id'])

        summary = self.api.get(self.url + 'artifacts/review-summary/')
        self.assertEqual(summary.status_code, 200, summary.content)
        data = summary.json()
        self.assertEqual(data['proposal']['quote_ref'], 'Q-109002')
        self.assertEqual(data['proposal']['technical_proposal_folder'], '2. Technical Proposal')
        self.assertIn('SOF_CONTAINS_PRICING', [row['code'] for row in data['risks_and_deviations']])
        for heading in ('Documents reviewed and updated', 'Documents retained without changes',
                        'not applicable', 'could not be updated', 'Tender Bulletin requirements incorporated',
                        'Missing information requiring internal input', 'Deviations, risks'):
            self.assertIn(heading, data['markdown'])
        status = publication_status(self.actor, self.quote.pk)
        self.assertFalse(status['ready'])
        self.assertTrue(any(b.startswith('sof_contains_pricing:') for b in status['blockers']), status['blockers'])

    def test_scope_packages_follow_the_tender_sow_folders_and_the_client_is_named_as_in_the_tender(self):
        def chunk(text):
            return [{'location': 'page 1', 'text': text}]
        sources = [
            {'source_name': 'Request for Tender.pdf', 'chunks': chunk(
                TENDER_TEXT + ' The Company is ADNOC Onshore. ADNOC ONSHORE invites the Contractor to bid.')},
            {'source_name': 'RFT/1. SOW - P11111/TOR Firewater FEED.pdf', 'chunks': chunk(
                'Terms of reference: FEED for replacement of the firewater network, scope of work and deliverables.')},
            {'source_name': 'RFT/2. SOW - P22222/TOR Pipe rack vibration.pdf', 'chunks': chunk(
                'Terms of reference: study for vibration control of the pipe rack, scope of work and deliverables.')},
            {'source_name': 'TB-01/TOR FOR CORE LAB WORKS.pdf', 'chunks': chunk(
                'Terms of reference for modification works at the core lab, scope of work and design engineering.')},
            {'source_name': 'RFT/TOR FOR CORE LAB WORKS.pdf', 'chunks': chunk(
                'Terms of reference for modification works at the core lab, scope of work and design engineering.')},
        ]
        with patch('apps.sales.technical_proposal_authoring.gather_tender',
                   side_effect=lambda quote, actor, keys: tender(REQUIREMENTS, sources)):
            version = self.build()
        execution = next(s for s in version.content['sections'] if s['key'] == 'execution')
        scopes = [b['text'] for b in execution['blocks'] if b['type'] == 'heading' and b['text'].startswith('SCOPE ')]
        self.assertEqual(len(scopes), 6, scopes)          # 3 packages x (scope of services + deliverables)
        self.assertTrue(any('P22222' in title for title in scopes), scopes)
        self.assertTrue(any('CORE LAB' in title for title in scopes), scopes)
        cover = next(s for s in version.content['sections'] if s['key'] == 'cover')
        self.assertIn('SUBMITTED TO ADNOC ONSHORE', [b['text'] for b in cover['blocks']])
        self.assertIn('CLIENT_NAME_MISMATCH', [f['code'] for f in version.content['build_findings']])

    def test_method_statement_has_its_own_contents_and_appendices(self):
        version = self.build()
        execution = next(s for s in version.content['sections'] if s['key'] == 'execution')
        parts = [b['text'] for b in execution['blocks'] if b['type'] == 'part']
        self.assertEqual(parts[-2:], ['APPENDIX I – EXECUTION OVERVIEW', 'APPENDIX II – LIST OF DELIVERABLES'])
        appendix = execution['blocks'][[b.get('text') for b in execution['blocks']].index(parts[-2]) + 2]
        self.assertEqual(appendix['type'], 'table')
        self.assertEqual(appendix['rows'][0][0], 'Early phase – contract award and mobilisation')
        self.assertTrue(all(c.startswith('STD-APX-') for c in appendix['citations']))
        text = self.pdf_text(version)
        self.assertIn('PROJECT EXECUTION METHODOLOGY TABLE OF CONTENTS', text)
        self.assertRegex(text, r'1 DEFINITIONS ?\.{3,} ?\d+')          # entries carry page numbers
        self.assertIn('APPENDIX I – EXECUTION OVERVIEW', text)

    def test_deliverable_discipline_rows_are_bold(self):
        from apps.sales.technical_proposal_authoring import _clean_blocks
        blocks, _, _ = _clean_blocks([{'type': 'table', 'text': '', 'columns': ['Sr. No', 'Deliverable Title', 'Remarks'],
                                       'rows': [['A.', 'Process', ''], ['1.', 'Process design basis', '']],
                                       'citations': ['E1']}], {'E1'})
        self.assertEqual(blocks[0]['cell_runs'], {'0:0': [{'text': 'A.', 'bold': True}],
                                                  '0:1': [{'text': 'Process', 'bold': True}]})

    def test_the_connected_planning_project_feeds_the_work_schedule(self):
        version = self.build()
        self.assertIn('PLANNING_NOT_CONNECTED', [f['code'] for f in version.content['build_findings']])
        project = SimpleNamespace(name='Firewater FEED plan', phase='FEED', location='Bab', duration_months=Decimal('6.0000'),
                                  effective_date=date(2027, 1, 10), planned_end_date=None, scope_summary='FEED works.')
        seen = []

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            if (payload.get('part') or {}).get('heading') == 'WORK SCHEDULE':
                seen.extend(item['id'] for item in payload['excerpts'])
            return fake_provider(payload, schema, instructions=instructions)
        response = self.generate()
        with patch('apps.sales.bid_preparation._connection', return_value=(object(), project)),                 patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider):
            result = run_build_job(response.json()['job']['id'])
        rebuilt = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])
        self.assertIn('PLAN-1', seen)
        codes = [f['code'] for f in rebuilt.content['build_findings']]
        self.assertIn('PLANNING_CONNECTED', codes)
        self.assertNotIn('PLANNING_NOT_CONNECTED', codes)
        self.assertIn('Planned duration: 6 months', rebuilt.content['evidence_registry']['PLAN-1']['excerpt'])

    # --- DEC-TP-002: persisted tender scope and quality blockers ---------------------------

    def test_generation_records_one_tender_scope_per_distinct_scope(self):
        from apps.sales.models import QuoteTenderScope

        first = self.build()
        self.build()
        scopes = QuoteTenderScope.objects.filter(quote=self.quote)
        self.assertEqual(scopes.count(), 1)   # same tender and selection: no new scope
        scope = scopes.get()
        self.assertEqual(scope.proposal_version_id, first.pk)
        self.assertEqual((scope.source_snapshot, scope.source_keys), ('tender-snapshot', ['upload:tender']))
        content = scope.content
        self.assertEqual(content['facts']['rft_number']['value'], '6000123456')
        self.assertEqual((content['completion_period']['text'], content['completion_period']['days']), ('6 months', 183))
        self.assertTrue(content['scope_packages_derived'])
        self.assertEqual(len(content['scope_packages']), 2)
        self.assertIn('Piping', [item['name'] for item in content['disciplines']])
        self.assertTrue(content['deliverables'])
        self.assertEqual(content['requirements']['primary'], len(first.content['requirement_matrix']))
        with self.assertRaises(ValueError):
            scope.save()   # immutable

        response = self.api.get(self.url + 'tender-scope/')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data['scope']['version'], 1)
        self.assertEqual(data['scope']['content']['completion_period']['days'], 183)
        self.assertEqual([row['version'] for row in data['history']], [1])
        self.assertEqual(self.api.get(self.url + 'tender-scope/', {'version': 1}).status_code, 400)
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertEqual(outsider.get(self.url + 'tender-scope/').status_code, 403)

    def test_reviewer_edits_record_no_tender_scope(self):
        from apps.sales.models import QuoteTenderScope

        version = self.build()
        response = self.api.post(self.url + 'sections/schedule/content/', self.edit_payload(version), format='json')
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(run_build_job(response.json()['job']['id'])['status'], 'succeeded')
        self.assertEqual(QuoteTenderScope.objects.filter(quote=self.quote).count(), 1)

    def test_submitted_bid_defects_are_errors_that_block_publication(self):
        from apps.sales.proposal_workspace_service import publication_status

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            result = fake_provider(payload, schema, instructions=instructions)
            heading = (payload.get('part') or {}).get('heading') or ''
            cite = [item['id'] for item in payload['excerpts']][:1]
            if heading == 'WORK SCHEDULE':   # the tender says 6 months (Q-101505: 12 months vs 193 days)
                result['proposal']['blocks'].append({'type': 'paragraph', 'items': [], 'columns': [], 'rows': [],
                    'text': 'The overall project duration is 12 months.', 'citations': cite})
                # Q-101699: an empty numbered row "1." in a drafted assumptions table.
                result['proposal']['blocks'].append({'type': 'table', 'text': '', 'items': [], 'citations': cite,
                    'columns': ['No.', 'Assumption'], 'rows': [['1.', ''], ['2.', 'Site data by COMPANY']]})
            if heading == 'QUALIFICATION STATEMENT':   # an item without text is dropped, never a blank row
                result['proposal'] = {'open_points': [], 'commercial': [], 'technical': [
                    {'reference': '', 'qualification': '', 'justification': '', 'citations': cite},
                    {'reference': 'Site data', 'qualification': 'The Bidder assumes site data by COMPANY.',
                     'justification': 'Not in the tender.', 'citations': cite}]}
            if heading.startswith('APPENDIX II'):   # Q-101699: Appendix II with a title only
                result['proposal']['blocks'] = [{'type': 'paragraph', 'items': [], 'columns': [], 'rows': [],
                    'text': 'The deliverables are listed below.', 'citations': cite}]
            return result

        response = self.generate()
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider):
            result = run_build_job(response.json()['job']['id'])
        version = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])
        errors = {f['code']: f for f in version.content['build_findings'] if f['severity'] == 'ERROR'}
        self.assertIn('DURATION_MISMATCH', errors)
        self.assertIn('tender: 6 months', errors['DURATION_MISMATCH']['message'])
        self.assertIn('12 months', errors['DURATION_MISMATCH']['message'])
        self.assertIn('QUALIFICATION_BLANK_ROW', errors)
        self.assertEqual(errors['QUALIFICATION_BLANK_ROW'].get('section'), 'schedule')
        qs = next(s for s in version.content['sections'] if s['key'] == 'qs')
        qs_tables = [b for b in qs['blocks'] if b['type'] == 'table']
        self.assertEqual(qs_tables[0]['rows'], [['1.', 'Site data', 'The Bidder assumes site data by COMPANY.',
                                                 'Not in the tender.']])
        self.assertIn('DELIVERABLES_EMPTY', errors)
        blockers = publication_status(self.actor, self.quote.pk)['blockers']
        for code in ('DURATION_MISMATCH', 'QUALIFICATION_BLANK_ROW', 'DELIVERABLES_EMPTY'):
            self.assertTrue(any(b.startswith(f'build_{code}:') for b in blockers), (code, blockers))

    def test_planning_changes_after_a_build_are_checked_when_sending(self):
        from rest_framework.exceptions import PermissionDenied

        from apps.sales.proposal_workspace_service import publication_status

        self.build()
        def planning_blockers():
            return [b for b in publication_status(self.actor, self.quote.pk)['blockers']
                    if b.startswith(('duration_mismatch', 'effective_date', 'planning_'))]

        self.assertEqual(planning_blockers(), [])   # not connected: nothing to compare
        plan = SimpleNamespace(name='Firewater FEED plan', duration_months=Decimal('12.0000'),
                               effective_date=date(2026, 11, 20))   # bid due 1 December 2026
        with patch('apps.sales.bid_preparation._connection', return_value=(object(), plan)):
            self.assertEqual(planning_blockers(), ['duration_mismatch:Firewater FEED plan',
                                                   'effective_date_before_submission:Firewater FEED plan'])
        aligned = SimpleNamespace(name='Firewater FEED plan', duration_months=Decimal('6'),
                                  effective_date=date(2027, 1, 10))
        with patch('apps.sales.bid_preparation._connection', return_value=(object(), aligned)):
            self.assertEqual(planning_blockers(), [])
        with patch('apps.sales.bid_preparation._connection', side_effect=PermissionDenied('no planning access')):
            self.assertEqual(planning_blockers(), ['planning_not_verified'])

    def edit_payload(self, version, key='schedule'):
        section = next(s for s in version.content['sections'] if s['key'] == key)
        blocks = [dict(block, ref=index) for index, block in enumerate(section['blocks'])]
        paragraph = next(i for i, b in enumerate(blocks) if b['type'] == 'paragraph')
        blocks[paragraph]['text'] = 'Rejlers will complete the study within six months of kick-off.'
        blocks.append({'type': 'paragraph', 'text': 'Reviewer note added by the proposal manager.'})
        return {'expected_version': version.version, 'reason': 'Clarify the duration', 'blocks': blocks}

    def test_reviewer_edit_re_renders_the_pdf_without_ai_and_keeps_other_approvals(self):
        import pymupdf
        version = self.build()
        approved = self.api.post(self.url + 'review/', {
            'expected_version': version.version, 'section_key': 'qs', 'approved': True,
            'reason': 'checked', 'compliance_matrix': version.content['compliance_matrix']}, format='json')
        self.assertEqual(approved.status_code, 201, approved.content)
        latest = QuoteTechnicalProposalVersion.objects.filter(quote=self.quote).order_by('-version').first()
        response = self.api.post(self.url + 'sections/schedule/content/', self.edit_payload(latest), format='json')
        self.assertEqual(response.status_code, 202, response.content)
        self.assertNotIn('blocks', response.json()['job']['summary'])
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources',
                   side_effect=AssertionError('an edit must not call the AI provider')):
            result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        edited = QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])
        sections = {s['key']: s for s in edited.content['sections']}
        self.assertTrue(sections['qs']['approved'])
        self.assertFalse(sections['schedule']['approved'])
        blocks = sections['schedule']['blocks']
        self.assertEqual(blocks[-1]['source'], 'reviewer')
        self.assertEqual(blocks[-1]['citations'], [])
        original = next(b for b in latest.content['sections'] if b['key'] == 'schedule')['blocks']
        kept = next(b for b in blocks if b.get('text', '').startswith('Rejlers will complete'))
        self.assertEqual(kept['citations'], next(b for b in original if b['type'] == 'paragraph')['citations'])
        self.assertIn('reviewer', {p['kind'] for p in sections['schedule']['paragraphs']})
        pdf = self.api.get(self.url + 'pdf/', {'version': edited.version})
        text = ''.join(p.get_text() for p in pymupdf.open(stream=b''.join(pdf.streaming_content), filetype='pdf'))
        self.assertIn('within six months of kick-off', ' '.join(text.split()))
        self.assertEqual(self.proposal_documents().count(), 2)  # same document, next version

    def test_reviewer_edit_is_validated_and_authorised(self):
        version = self.build()
        url = self.url + 'sections/schedule/content/'
        html = self.edit_payload(version)
        html['blocks'][-1]['text'] = '<script>alert(1)</script>'
        self.assertEqual(self.api.post(url, html, format='json').status_code, 400)
        stale = self.edit_payload(version)
        stale['expected_version'] = version.version + 5
        self.assertEqual(self.api.post(url, stale, format='json').status_code, 400)
        unknown = self.edit_payload(version)
        unknown['blocks'].append({'type': 'image', 'text': 'x'})
        self.assertEqual(self.api.post(url, unknown, format='json').status_code, 400)
        toc = {'expected_version': version.version, 'reason': 'x', 'blocks': [{'type': 'paragraph', 'text': 'x'}]}
        self.assertEqual(self.api.post(self.url + 'sections/toc/content/', toc, format='json').status_code, 400)
        for run in ({'text': 'x', 'color': 'red'}, {'text': 'x', 'font': '<b>'}, {'text': 'x', 'size': 400},
                    {'text': '<img src=x>'}, {'text': 'x', 'onclick': 'y'}):
            bad = self.edit_payload(version)
            bad['blocks'][-1]['runs'] = [run]
            self.assertEqual(self.api.post(url, bad, format='json').status_code, 400, run)
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertEqual(outsider.post(url, self.edit_payload(version), format='json').status_code, 403)

    def run_edit(self, response):
        self.assertEqual(response.status_code, 202, response.content)
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources',
                   side_effect=AssertionError('an edit must not call the AI provider')):
            result = run_build_job(response.json()['job']['id'])
        self.assertEqual(result['status'], 'succeeded', result)
        return QuoteTechnicalProposalVersion.objects.get(quote=self.quote, version=result['version'])

    def pdf_text(self, version):
        import pymupdf
        pdf = self.api.get(self.url + 'pdf/', {'version': version.version})
        return ' '.join(''.join(p.get_text() for p in pymupdf.open(stream=b''.join(pdf.streaming_content),
                                                                    filetype='pdf')).split())

    def test_reviewer_formatting_is_kept_and_rendered_in_word_and_pdf(self):
        import io
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        version = self.build()
        payload = self.edit_payload(version)
        payload['blocks'][-1] = {'type': 'paragraph', 'text': 'ignored', 'align': 'center', 'indent': {'left': 18, 'first': 0},
                                 'runs': [{'text': 'Formatted ', 'bold': True, 'color': '#c00000', 'size': 14},
                                          {'text': 'reviewer text', 'italic': True, 'font': 'Times New Roman',
                                           'highlight': '#ffff00'}]}
        payload['blocks'].append({'type': 'bullets', 'text': '', 'items': ['First step', 'Detail', 'Second step'],
                                  'markers': ['number', 'bullet', 'number'], 'levels': [0, 1, 0]})
        payload['blocks'].append({'type': 'table', 'text': '', 'header': False, 'columns': ['', ''],
                                  'rows': [['Label', 'Value']], 'cell_runs': {'0:0': [{'text': 'Label', 'bold': True}]}})
        edited = self.run_edit(self.api.post(self.url + 'sections/schedule/content/', payload, format='json'))
        blocks = next(s for s in edited.content['sections'] if s['key'] == 'schedule')['blocks']
        formatted = next(b for b in blocks if b.get('text') == 'Formatted reviewer text')
        self.assertEqual(formatted['runs'][0], {'text': 'Formatted ', 'bold': True, 'color': '#C00000', 'size': 14.0})
        self.assertEqual((formatted['align'], formatted['indent']), ('center', {'left': 18.0, 'first': 0.0}))
        self.assertEqual(blocks[-2]['markers'], ['number', 'bullet', 'number'])
        self.assertEqual(blocks[-1]['header'], False)
        text = self.pdf_text(edited)
        self.assertIn('Formatted reviewer text', text)
        self.assertIn('2. Second step', text)                       # numbering continues at its level
        word = self.api.get(self.url + 'docx/', {'version': edited.version})
        document = Document(io.BytesIO(b''.join(word.streaming_content)))
        paragraph = next(p for p in document.paragraphs if p.text == 'Formatted reviewer text')
        self.assertEqual(paragraph.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        self.assertTrue(paragraph.runs[0].bold)
        self.assertEqual(str(paragraph.runs[0].font.color.rgb), 'C00000')
        self.assertTrue(paragraph.runs[1].italic)
        self.assertEqual(paragraph.runs[1].font.name, 'Times New Roman')

    def test_generated_pages_can_be_overridden_kept_on_regeneration_and_reset(self):
        version = self.build()
        letter = next(s for s in version.content['sections'] if s['key'] == 'letter')
        self.assertFalse(letter['override'])
        self.assertEqual(letter['blocks'][0]['type'], 'table')         # generated letter as editable blocks
        cover = next(s for s in version.content['sections'] if s['key'] == 'cover')
        self.assertIn('Q-109002', [b['text'] for b in cover['blocks']])
        blocks = [dict(block, ref=index) for index, block in enumerate(letter['blocks'])]
        blocks.insert(1, {'type': 'paragraph', 'text': 'Corrected covering letter wording for this tender.'})
        edited = self.run_edit(self.api.post(self.url + 'sections/letter/content/', {
            'expected_version': version.version, 'reason': 'Fix the letter', 'blocks': blocks}, format='json'))
        letter = next(s for s in edited.content['sections'] if s['key'] == 'letter')
        self.assertTrue(letter['override'])
        self.assertIn('Corrected covering letter wording for this tender.', self.pdf_text(edited))
        regenerated = self.build()                                    # a full AI regeneration keeps the override
        self.assertTrue(next(s for s in regenerated.content['sections'] if s['key'] == 'letter')['override'])
        self.assertIn('Corrected covering letter wording', self.pdf_text(regenerated))
        reset = self.run_edit(self.api.post(self.url + 'sections/letter/content/', {
            'expected_version': regenerated.version, 'reason': 'Back to the template', 'reset': True}, format='json'))
        letter = next(s for s in reset.content['sections'] if s['key'] == 'letter')
        self.assertFalse(letter['override'])
        self.assertNotIn('Corrected covering letter wording', self.pdf_text(reset))
        again = self.api.post(self.url + 'sections/letter/content/', {
            'expected_version': reset.version, 'reason': 'x', 'reset': True}, format='json')
        self.assertEqual(again.status_code, 400)                      # nothing to reset

    def test_versions_built_before_generated_blocks_show_their_generated_pages(self):
        version = self.build()
        content = version.content
        for section in content['sections']:
            if section['kind'] in ('cover', 'letter', 'compliance'):
                section['blocks'] = []
                section.pop('override', None)
        content.pop('layout', None)
        content.pop('layout_override', None)
        QuoteTechnicalProposalVersion.objects.filter(pk=version.pk).update(content=content)   # as stored by older builds
        shown = self.api.get(self.url).json()['current']['content']
        sections = {s['key']: s for s in shown['sections']}
        self.assertIn('Q-109002', [b['text'] for b in sections['cover']['blocks']])
        self.assertEqual(sections['letter']['blocks'][0]['type'], 'table')
        self.assertTrue(sections['compliance']['blocks'])
        self.assertEqual(shown['layout']['header_lines'], ['Technical Proposal', 'Confidential'])
        stored = QuoteTechnicalProposalVersion.objects.get(pk=version.pk).content
        self.assertEqual(next(s for s in stored['sections'] if s['key'] == 'cover')['blocks'], [])  # read-only fill
        blocks = [dict(block, ref=index) for index, block in enumerate(sections['cover']['blocks'])]
        blocks[0]['text'] = 'TECHNICAL PROPOSAL DOCUMENT'
        blocks[0].pop('runs', None)
        edited = self.run_edit(self.api.post(self.url + 'sections/cover/content/', {
            'expected_version': version.version, 'reason': 'Cover wording', 'blocks': blocks}, format='json'))
        self.assertIn('TECHNICAL PROPOSAL DOCUMENT', self.pdf_text(edited))

    def test_header_footer_are_editable_and_rft_titles_require_structure_correction(self):
        version = self.build()
        defaults = version.content['layout']
        self.assertEqual(defaults['header_lines'], ['Technical Proposal', 'Confidential'])
        layout = {'header_lines': ['Technical Proposal', 'Strictly Confidential'],
                  'footer_lines': ['Rejlers Abu Dhabi Branch'] + defaults['footer_lines'][1:]}
        edited = self.run_edit(self.api.post(self.url + 'layout/', {
            'expected_version': version.version, 'reason': 'Client classification', 'layout': layout}, format='json'))
        self.assertEqual(edited.content['layout']['header_lines'][1], 'Strictly Confidential')
        text = self.pdf_text(edited)
        self.assertIn('Strictly Confidential', text)
        self.assertIn('Rejlers Abu Dhabi Branch', text)
        titled = self.api.post(self.url + 'sections/schedule/content/', {
            'expected_version': edited.version, 'reason': 'Client wording', 'title': 'Programme of works'}, format='json')
        self.assertEqual(titled.status_code, 400, titled.content)
        wrong = dict(layout, header_lines=['only one'])
        self.assertEqual(self.api.post(self.url + 'layout/', {
            'expected_version': edited.version, 'reason': 'x', 'layout': wrong}, format='json').status_code, 400)
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertEqual(outsider.post(self.url + 'layout/', {
            'expected_version': edited.version, 'reason': 'x', 'layout': layout}, format='json').status_code, 403)

    def test_different_rft_drives_pdf_word_and_review_with_internal_compliance(self):
        from io import BytesIO
        from docx import Document
        import pymupdf

        sources = [{'source_name': 'Request for Tender.pdf', 'chunks': [{'location': 'page 2', 'text':
                   'APPENDIX 7\nTECHNICAL BID STRUCTURE\n3. Quality assurance\n'
                   '5. Work schedule (If applicable)\n' + TENDER_TEXT}]}]
        with patch('apps.sales.technical_proposal_authoring.gather_tender', return_value=tender(REQUIREMENTS, sources)):
            version = self.build()
        expected = ['3 Quality assurance', '5 Work schedule']
        response = self.api.get(self.url)
        sections = response.json()['current']['content']['sections']
        self.assertEqual([s['title'] for s in sections if s.get('rft')], expected)
        pdf = self.api.get(self.url + 'pdf/', {'version': version.version})
        with pymupdf.open(stream=b''.join(pdf.streaming_content), filetype='pdf') as document:
            self.assertEqual([row[1] for row in document.get_toc()][-2:], expected)
            toc = ' '.join(document[2].get_text().split())
            self.assertTrue(all(title in toc for title in expected))
            self.assertNotIn('COMPLIANCE MATRIX', toc)
        word = self.api.get(self.url + 'docx/', {'version': version.version})
        master = Document(BytesIO(b''.join(word.streaming_content)))
        self.assertEqual([p.text for p in master.paragraphs if p.text in expected], expected * 2)
        self.assertTrue(version.content['compliance_matrix'])
        self.assertFalse(version.content['publication_validation']['ready'])

        quality = next(section for section in sections if section['key'] == 'quality')
        paragraph = next(p for p in quality['paragraphs'] if p['kind'] == 'paragraph')
        requirement = version.content['requirement_matrix'][0]
        decision = {'requirement_id': requirement['id'], 'disposition': 'proposal_content',
                    'basis': paragraph['id'], 'note': 'Compared the proposal commitment and cited requirement.'}
        payload = {'expected_version': version.version, 'section_key': 'quality', 'approved': True,
                   'reason': 'Quality requirement review', 'requirement_reviews': [decision]}
        invalid = self.api.post(self.url + 'review/', {**payload, 'requirement_reviews': [
            {**decision, 'basis': 'PAR-missing'}]}, format='json')
        self.assertEqual(invalid.status_code, 400, invalid.content)
        self.api.force_authenticate(self.outsider)
        forbidden = self.api.post(self.url + 'review/', payload, format='json')
        self.assertIn(forbidden.status_code, (403, 404), forbidden.content)
        self.api.force_authenticate(self.actor)
        approval = self.api.post(self.url + 'review/', payload, format='json')
        self.assertEqual(approval.status_code, 201, approval.content)
        self.assertEqual(approval.json()['content']['requirement_coverage']['substantively_addressed'], 1)
        returned = self.api.post(self.url + 'review/', {'expected_version': approval.json()['version'],
                                 'section_key': 'quality', 'approved': False, 'reason': 'Reopen review'}, format='json')
        self.assertEqual(returned.status_code, 201, returned.content)
        self.assertEqual(returned.json()['content']['requirement_coverage']['substantively_addressed'], 0)

    def test_chapter_headings_cannot_be_renamed(self):
        version = self.build()
        execution = next(s for s in version.content['sections'] if s['key'] == 'execution')
        blocks = [dict(block, ref=index) for index, block in enumerate(execution['blocks'])]
        part = next(b for b in blocks if b['type'] == 'part')
        part['text'] = 'RENAMED'
        part['ref'] = None
        response = self.api.post(self.url + 'sections/execution/content/', {
            'expected_version': version.version, 'reason': 'x', 'blocks': blocks}, format='json')
        self.assertEqual(response.status_code, 400, response.content)

    def test_check_documents_reports_sources_without_writing(self):
        response = self.api.get(self.url + 'plan/')
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        execution = next(entry for entry in body['plan'] if entry['key'] == 'execution')
        self.assertEqual(execution['kind'], 'authored')
        self.assertIn('Request for Tender.pdf', execution['documents'])
        self.assertIn('EVIDENCE_REQUIRED', {f['code'] for f in body['findings']})
        self.assertFalse(ProposalBuildJob.objects.filter(quote=self.quote).exists())
        self.assertFalse(self.proposal_documents().exists())

    def test_unauthorized_user_cannot_generate_or_read(self):
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertEqual(self.generate(outsider).status_code, 403)
        self.assertEqual(outsider.get(self.url + 'jobs/latest/').status_code, 403)
        self.assertEqual(outsider.get(self.url + 'plan/').status_code, 403)

    def evidence_pdf(self, text='SYNTHETIC EVIDENCE PAGE', name='Project references.pdf'):
        import pymupdf
        from django.core.files.uploadedfile import SimpleUploadedFile
        document = pymupdf.open()
        document.new_page().insert_text((72, 72), text)
        return SimpleUploadedFile(name, document.tobytes(), content_type='application/pdf')

    def upload_evidence(self, section='experience', file=None, api=None):
        from uuid import uuid4
        return (api or self.api).post(self.url + f'evidence/{section}/', {
            'file': file or self.evidence_pdf(), 'upload_request_id': str(uuid4())}, format='multipart')

    def test_an_org_chart_uploaded_to_its_folder_is_enclosed_in_resources(self):
        from uuid import uuid4

        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.sales.private_attachments import upload_private_file
        from apps.sales.proposal_folder_copy import _subfolder_id, ensure_bid_structure
        from apps.sales.private_attachments import create_private_subfolder

        ensure_bid_structure(self.actor, self.deal)
        folder = _subfolder_id(self.actor, self.deal, 'proposal', ('2. Technical Proposal', 'Project Organization Chart'),
                               create_private_subfolder)
        upload_private_file(self.deal, self.actor, 'proposal',
                            SimpleUploadedFile('Q-109002 Org Chart.pdf', self.evidence_pdf().read()), uuid4(),
                            subfolder_id=folder)
        listed = self.api.get(self.url + 'evidence/resources/').json()
        self.assertEqual([(f['name'], f.get('folder')) for f in listed['files']],
                         [('Q-109002 Org Chart.pdf', 'Project Organization Chart')])
        resources = next(s for s in self.build().content['sections'] if s['key'] == 'resources')
        self.assertEqual([a['name'] for a in resources['attachments']], ['Q-109002 Org Chart.pdf'])
        # No organization chart document is generated next to it.
        names = set(OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.deal, status='ready',
                                                              subfolder__name='Project Organization Chart')
                    .values_list('name', flat=True))
        self.assertEqual(names, {'Q-109002 Org Chart.pdf'})

        # An org chart uploaded in the section is filed in the same folder.
        response = self.upload_evidence('resources', SimpleUploadedFile('Organization Chart Rev 1.pdf',
                                                                         self.evidence_pdf().read()))
        self.assertEqual(response.status_code, 201, response.content)
        stored = OpportunityWorkspaceUpload.objects.get(workspace__opportunity=self.deal, name='Organization Chart Rev 1.pdf')
        self.assertEqual(stored.subfolder.name, 'Project Organization Chart')

    def test_add_evidence_files_earlier_internal_evidence_in_its_topic_folder(self):
        from uuid import uuid4

        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.sales.private_attachments import upload_private_file

        # Evidence uploaded before the Sales Proposal Engineering structure sits in Internal.
        result, _ = upload_private_file(self.deal, self.actor, 'internal',
                                        SimpleUploadedFile('FEED Experience List.pdf', self.evidence_pdf().read()), uuid4())
        OpportunityWorkspaceUpload.objects.filter(pk=result['id'][len('radai-'):]).update(
            source_path='Proposal evidence/experience/FEED Experience List.pdf')
        response = self.api.post(self.url + 'evidence-include/experience/', {'request_id': str(uuid4())}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['moved'], 1)
        self.assertEqual([f['name'] for f in response.json()['files']], ['FEED Experience List.pdf'])
        current = OpportunityWorkspaceUpload.objects.get(workspace__opportunity=self.deal, status='ready',
                                                         name='FEED Experience List.pdf')
        self.assertEqual((current.folder_key, current.subfolder.name, current.subfolder.parent.name),
                         ('proposal', 'Relevant Project References', '2. Technical Proposal'))
        self.assertEqual(current.source_path, 'Proposal evidence/experience/FEED Experience List.pdf')
        self.assertEqual(self.api.post(self.url + 'evidence-include/experience/', {'request_id': str(uuid4())},
                                       format='json').json()['moved'], 0)   # nothing left to move

    def test_insert_evidence_preserves_reviewed_text_and_prior_version(self):
        import pymupdf
        from .test_rft_structure_submission import TENDER_TEXT as instructions, binder, row, source
        from apps.sales.rft_structure import extract_structure

        data = binder([row(1, 'Project references'), row(2, 'Work schedule')],
                      [row(3, 'Copy of valid Tax Card'), row(4, 'Method statement')])
        outline = extract_structure([source('synthetic:tender', 'RFT.pdf', instructions)], lambda _: data)
        with patch('apps.sales.proposal_engine_service._rft_structure', return_value=outline):
            draft = self.build()
        reviewed = self.run_edit(self.api.post(self.url + 'sections/rft-2/content/',
                                               self.edit_payload(draft, 'rft-2'), format='json'))
        file = self.evidence_pdf()
        with pymupdf.open(stream=file.read(), filetype='pdf') as original:
            pixmap = original[0].get_pixmap(dpi=150)
            dimensions = pixmap.width, pixmap.height
        file.seek(0)
        self.assertEqual(self.upload_evidence('rft-1', file=file).status_code, 201)
        url = self.url + 'sections/rft-1/regenerate/'
        payload = {'expected_version': reviewed.version, 'reason': 'Add references', 'evidence_only': True}
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertEqual(outsider.post(url, payload, format='json').status_code, 403)
        with patch('apps.sales.proposal_engine_service._generate', side_effect=AssertionError('unexpected redraft')):
            updated = self.run_edit(self.api.post(url, payload, format='json'))
        reviewed.refresh_from_db()
        before = {s['key']: s for s in reviewed.content['sections']}
        after = {s['key']: s for s in updated.content['sections']}
        self.assertEqual(list(before), list(after))
        self.assertTrue(after['rft-2']['reviewer_edited'])
        self.assertEqual(before['rft-2']['blocks'], after['rft-2']['blocks'])
        self.assertFalse(before['rft-1']['attachments'])
        self.assertEqual(len(after['rft-1']['attachments']), 1)
        missing = {item['key'] for item in updated.content['build_meta']['missing_sections']}
        self.assertNotIn('rft-1', missing)
        self.assertIn('rft-3', missing)
        self.assertIn('mandatory_evidence_missing', updated.content['publication_validation']['blockers'])
        pdf = self.api.get(self.url + 'pdf/', {'version': updated.version})
        with pymupdf.open(stream=b''.join(pdf.streaming_content), filetype='pdf') as doc:
            start, end = after['rft-1']['pages']
            pages = [page.number + 1 for page in doc for image in page.get_image_info()
                     if (image['width'], image['height']) == dimensions]
            self.assertEqual(len(pages), 1)
            self.assertTrue(start <= pages[0] <= end)
            self.assertIn('Reviewer note added', ''.join(p.get_text() for p in doc))
        payload['expected_version'] = updated.version
        self.assertEqual(self.api.post(url, payload, format='json').status_code, 400)

    def test_uploaded_evidence_is_enclosed_in_its_section_instead_of_a_placeholder(self):
        import pymupdf
        response = self.upload_evidence()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual([f['name'] for f in response.json()['files']], ['Project references.pdf'])
        preview = self.api.get(self.url + 'plan/')
        self.assertEqual(preview.status_code, 200, preview.content)
        preview_missing = {f.get('section') for f in preview.json()['findings'] if f['code'] == 'EVIDENCE_REQUIRED'}
        self.assertNotIn('experience', preview_missing)
        self.assertIn('resources', preview_missing)
        stored = OpportunityWorkspaceUpload.objects.get(workspace__opportunity=self.deal, name='Project references.pdf')
        # Filed in its topic folder: Proposal / 2. Technical Proposal / Relevant Project References.
        self.assertEqual((stored.folder_key, stored.subfolder.name, stored.subfolder.parent.name, stored.source_path),
                         ('proposal', 'Relevant Project References', '2. Technical Proposal',
                          'Proposal evidence/experience/Project references.pdf'))
        content = self.build().content
        experience = next(s for s in content['sections'] if s['key'] == 'experience')
        self.assertEqual([a['name'] for a in experience['attachments']], ['Project references.pdf'])
        codes = {(f.get('section'), f['code']) for f in content['build_findings']}
        self.assertNotIn(('experience', 'EVIDENCE_REQUIRED'), codes)
        self.assertIn(('resources', 'EVIDENCE_REQUIRED'), codes)   # still missing
        pdf = self.api.get(self.url + 'pdf/', {'version': 1})
        text = ''.join(page.get_text() for page in pymupdf.open(stream=b''.join(pdf.streaming_content), filetype='pdf'))
        self.assertIn('SYNTHETIC EVIDENCE PAGE', text)
        self.assertNotIn('Company evidence to be inserted: Relevant project references', text)
        self.assertEqual(self.proposal_documents().filter(name='Project references.pdf').count(), 0)

        listed = self.api.get(self.url + 'evidence/experience/').json()
        removed = self.api.delete(self.url + f"evidence/experience/{listed['files'][0]['id']}/")
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertEqual(removed.json()['files'], [])

    def file_eoi(self, text):
        import io
        import pymupdf
        from uuid import uuid4
        from django.core.files.uploadedfile import SimpleUploadedFile
        from docx import Document
        from apps.sales.private_attachments import upload_private_file
        pdf = pymupdf.open()
        pdf.new_page().insert_text((72, 72), f'{text} PDF')
        word, buffer = Document(), io.BytesIO()
        word.add_paragraph(f'{text} WORD')
        table = word.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text, table.rows[0].cells[1].text = 'To:', 'Synthetic Operator'
        word.save(buffer)
        for name, content, kind in (('Q-109002-eoi.pdf', pdf.tobytes(), 'application/pdf'),
                                    ('Q-109002-eoi.docx', buffer.getvalue(), 'application/octet-stream')):
            upload_private_file(self.deal, self.actor, 'correspondence',
                                SimpleUploadedFile(name, content, content_type=kind), uuid4())

    def test_submission_letter_uses_current_proposal_even_when_eoi_exists(self):
        import io
        from docx import Document
        self.file_eoi('EOI LETTER FIRST ISSUE')
        self.file_eoi('EOI LETTER SECOND ISSUE')
        version = self.build()
        text = self.pdf_text(version)
        self.assertIn('Q-109002 Rev. 0 Technical Proposal', text)
        self.assertIn('opportunity to submit our Technical Proposal', text)
        self.assertNotIn('EOI LETTER SECOND ISSUE', text)
        self.assertNotIn('EOI LETTER FIRST ISSUE', text)
        letter = next(s for s in version.content['sections'] if s['kind'] == 'letter')
        self.assertIn(['Our Ref.:', 'Q-109002 Rev. 0 Technical Proposal'], letter['blocks'][0]['rows'])
        word = self.api.get(self.url + 'docx/', {'version': version.version})
        if word.status_code == 200:
            body = ' '.join(p.text for p in Document(io.BytesIO(b''.join(word.streaming_content))).paragraphs)
            self.assertIn('opportunity to submit our Technical Proposal', body)
            self.assertNotIn('EOI LETTER SECOND ISSUE', body)
        # A reviewer's own letter still replaces the generated submission letter.
        blocks = [dict(block, ref=index) for index, block in enumerate(letter['blocks'])]
        index = next(i for i, block in enumerate(blocks) if block['type'] == 'paragraph')
        blocks[index]['text'] = 'REVIEWER LETTER'
        edited = self.run_edit(self.api.post(self.url + f"sections/{letter['key']}/content/", {
            'expected_version': version.version, 'reason': 'Letter wording', 'blocks': blocks}, format='json'))
        edited_text = self.pdf_text(edited)
        self.assertIn('REVIEWER LETTER', edited_text)
        self.assertNotIn('EOI LETTER SECOND ISSUE PDF', edited_text)

    def test_hse_documents_are_enclosed_after_the_drafted_hse_text(self):
        response = self.upload_evidence(section='hse', file=self.evidence_pdf('SYNTHETIC HSE QUESTIONNAIRE'))
        self.assertEqual(response.status_code, 201, response.content)
        version = self.build()
        hse = next(s for s in version.content['sections'] if s['key'] == 'hse')
        self.assertTrue(hse['blocks'])                                   # drafted text is kept
        # Only this bid's own upload is enclosed: the questionnaire made for another bid is retired
        # (RADAI_PROPOSAL_RULES §6).
        self.assertEqual([a['name'] for a in hse['attachments']], ['Project references.pdf'])
        text = self.pdf_text(version)
        self.assertIn('SYNTHETIC HSE QUESTIONNAIRE', text)
        self.assertNotIn('HSE Bid Technical Evaluation Questionnaire', text)
        first, last = hse['pages']
        self.assertGreater(last, first)                                  # text page(s) + the document
        self.assertIn('hse', self.api.get(self.url).json()['current']['evidence_sections'])
        # A later edit of the HSE text keeps the enclosed document.
        blocks = [dict(block, ref=index) for index, block in enumerate(hse['blocks'])]
        edited = self.run_edit(self.api.post(self.url + 'sections/hse/content/', {
            'expected_version': version.version, 'reason': 'HSE wording', 'blocks': blocks + [
                {'type': 'paragraph', 'text': 'Reviewer HSE note.'}]}, format='json'))
        self.assertIn('SYNTHETIC HSE QUESTIONNAIRE', self.pdf_text(edited))

    def test_signed_qualification_statement_replaces_the_text_and_the_schedule_follows_the_table(self):
        self.assertEqual(self.upload_evidence(section='qs', file=self.evidence_pdf('SIGNED QS PAGE', 'Signed QS.pdf')).status_code, 201)
        self.assertEqual(self.upload_evidence(section='schedule', file=self.evidence_pdf('PRIMAVERA GANTT', 'Schedule.pdf')).status_code, 201)
        version = self.build()
        sections = {s['key']: s for s in version.content['sections']}
        self.assertEqual(sections['qs']['blocks'], [])
        self.assertTrue(sections['schedule']['blocks'])
        text = self.pdf_text(version)
        self.assertIn('SIGNED QS PAGE', text)
        self.assertNotIn('Rejlers will deliver qualification statement', text)
        self.assertIn('Rejlers will deliver work schedule', text)
        self.assertIn('PRIMAVERA GANTT', text)
        shown = self.api.get(self.url).json()['current']
        self.assertEqual(shown['evidence_replaces'], ['qs'])
        self.assertTrue({'qs', 'schedule', 'hse'} <= set(shown['evidence_sections']))

    def test_evidence_upload_is_limited_to_evidence_sections_types_and_authorised_users(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.assertEqual(self.upload_evidence(section='execution').status_code, 400)
        text = SimpleUploadedFile('notes.txt', b'plain text', content_type='text/plain')
        self.assertEqual(self.upload_evidence(file=text).status_code, 400)
        outsider = APIClient()
        outsider.force_authenticate(self.outsider)
        self.assertEqual(self.upload_evidence(api=outsider).status_code, 403)
        self.assertEqual(outsider.get(self.url + 'evidence/experience/').status_code, 403)

    def test_worker_rechecks_authority(self):
        job_id = self.generate().json()['job']['id']
        deny_sales_action(self.actor, 'sales_proposals', 'update')
        self.assertEqual(run_build_job(job_id)['status'], 'failed')
        self.assertEqual(ProposalBuildJob.objects.get(pk=job_id).error_code, 'authority_changed')
        self.assertFalse(self.proposal_documents().exists())

    def test_deliverable_is_excluded_from_document_analysis(self):
        from apps.sales.opportunity_analysis import inventory

        self.build()
        names = {item['metadata']['name'] for item in inventory(self.deal, self.actor)}
        self.assertNotIn('Q-109002 Technical Proposal.pdf', names)

    @override_settings(SALES_PROPOSAL_ENGINE='legacy')
    def test_legacy_mode_keeps_existing_builder(self):
        self.assertEqual(self.api.get(self.url + 'plan/').status_code, 400)
        self.assertFalse(ProposalBuildJob.objects.exists())


class AuthoringRetryTests(TestCase):
    def test_output_cap_is_retried_once_with_shorter_instructions(self):
        from apps.sales import technical_proposal_authoring as authoring

        calls = []

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            calls.append(instructions)
            if len(calls) == 1:
                return {'status': 'failed', 'error_code': 'provider_incomplete', 'proposal': None}
            return {'status': 'completed', 'error_code': '', 'proposal': {'blocks': []}}

        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider):
            result = authoring._call({}, {}, 'Write the part.')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(calls), 2)
        self.assertIn('at most 250 words', calls[1])


class ProposalPresentationTests(TestCase):
    def test_compliance_rows_drop_fragments_and_duplicate_documents(self):
        from apps.sales.technical_proposal_authoring import compliance_requirements
        rows = [{'id': '1', 'requirement_text': 'The Consultant shall prepare the drawing deliverable list.'},
                {'id': '2', 'requirement_text': 'The  Consultant shall prepare the drawing deliverable list.'},
                {'id': '3', 'requirement_text': 'SHALL'},
                {'id': '4', 'requirement_text': 'shall be final and binding on the parties.'}]
        self.assertEqual([row['id'] for row in compliance_requirements(rows)], ['1'])

    def test_package_drafts_do_not_repeat_the_package_heading(self):
        from apps.sales.technical_proposal_authoring import _clean_blocks
        raw = [{'type': 'heading', 'text': 'SCOPE OF SERVICES: P58025 Replacement of Fire Water GRE Line'},
               {'type': 'heading', 'text': 'List of Deliverables'},
               {'type': 'heading', 'text': 'Project background'}]
        blocks, _, _ = _clean_blocks(raw, set(), 'P58025 Replacement of Fire Water GRE Line')
        self.assertEqual([b['text'] for b in blocks], ['Project background'])
