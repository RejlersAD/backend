"""Analysis engine v2, Phase 1: scan performance contracts (synthetic data only).

The rules run once per chunk (cached in chunk.claims), the stored report keeps chunk
references instead of copies of the text, and the email field parser reads emails only.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

import apps.sales.opportunity_analysis as oa
from apps.sales.analysis_models import (OpportunityAnalysis as Report, OpportunityAnalysisChunk as Chunk,
                                        OpportunityAnalysisSource as Source)
from apps.sales.evidence.stored_evidence import load_evidence_debug
from apps.sales.models import Client, Deal

from . import analysis_engine_fixtures as fx

SCOPE = 'Scope of work\nThe contractor shall inspect all pumping assets and submit a report by 29/11/2026.'
EMAIL = (f'Dear Bidder, please submit your offer for {fx.REFERENCE}.\n'
         f'Contact: Procurement Desk, tenders@{fx.CLIENT_DOMAIN}')


class ScanContractTests(TestCase):
    def setUp(self):
        actor = get_user_model().objects.create_user(username='engine-scan', email='engine-scan@example.test')
        client = Client.objects.create(client_code='ENGINE', company_name=fx.CLIENT, account_manager=actor)
        deal = Deal.objects.create(deal_code='Q-ENGINE', deal_name='Pumping inspection', client=client,
                                   owner=actor, stage='qualified')
        self.report = Report.objects.create(opportunity=deal, requested_by=actor, snapshot='s')

    def source(self, name, chunks, **metadata):
        source = Source.objects.create(report=self.report, source_key=f'upload:{name}', identity=name,
                                       metadata={'name': name, 'provider': 'radai', **metadata}, status='ready')
        for ordinal, (location, text) in enumerate(chunks):
            Chunk.objects.create(source=source, ordinal=ordinal, location=location, text=text, status='ready')
        return source

    def test_chunk_rules_are_cached_and_reused_by_the_final_step(self):
        source = self.source('scope.pdf', [('Page 1', SCOPE)])
        chunk = source.chunks.get()
        chunk.claims = oa._chunk_evidence(chunk, source)
        chunk.save()
        self.assertEqual(chunk.claims['v'], oa.VERSION)
        with patch.object(oa, 'extract_opportunity_evidence', side_effect=AssertionError('rules ran twice')):
            compiled = oa._compile(self.report)
        self.assertEqual(compiled['evidence_debug'][0]['evidence_extracted'], len(chunk.claims['extracted']))

    def test_stale_or_missing_cache_is_recomputed(self):
        source = self.source('scope.pdf', [('Page 1', SCOPE)])
        Chunk.objects.filter(source=source).update(claims={'v': 'older-rules', 'extracted': [{'kind': 'x'}]})
        compiled = oa._compile(self.report)
        kinds = {item['kind'] for item in compiled['evidence_debug'][0]['extracted']}
        self.assertNotIn('x', kinds)

    def test_report_stores_chunk_references_and_readers_load_the_text(self):
        source = self.source('scope.pdf', [('Page 1', SCOPE), ('Page 2', 'Second page')])
        compiled = oa._compile(self.report)
        stored = compiled['evidence_debug'][0]['chunks']
        self.assertEqual([set(item) for item in stored], [{'id', 'location', 'chars'}] * 2)
        self.assertEqual(stored[0]['chars'], len(SCOPE))
        loaded = load_evidence_debug(compiled)
        self.assertEqual([item['text'] for item in loaded[0]['chunks']], [SCOPE, 'Second page'])
        self.assertNotIn('text', compiled['evidence_debug'][0]['chunks'][0])  # stored result is not modified
        self.assertEqual(source.chunks.count(), 2)

    def test_inline_chunk_text_from_older_reports_is_kept(self):
        older = {'evidence_debug': [{'source_id': 1, 'chunks': [{'location': 'Page 1', 'text': SCOPE}, ('Email body', 'x')],
                                     'extracted': [{'text': 'a', 'excerpt': 'a longer excerpt'}]}]}
        self.assertIs(load_evidence_debug(older), older['evidence_debug'])

    def test_claims_are_stored_once_and_loaded_in_full(self):
        source = self.source('scope.pdf', [('Page 1', SCOPE)], file_id='f-1', folder='tender')
        compiled = oa._compile(self.report)
        stored = compiled['evidence_debug'][0]['extracted']
        self.assertTrue(stored)
        for claim in stored:
            self.assertFalse({'excerpt', 'name', 'source_name', 'source_id', 'file_id', 'reason'} & set(claim))
        loaded = load_evidence_debug(compiled, chunk_text=False)[0]['extracted'][0]
        self.assertEqual(loaded['excerpt'], loaded['text'])
        self.assertEqual((loaded['name'], loaded['source_id'], loaded['file_id'], loaded['folder']),
                         ('scope.pdf', source.pk, 'f-1', 'tender'))
        self.assertEqual(loaded['source_location'], 'Page 1')
        self.assertTrue(loaded['reason'])

    def test_rejected_candidates_are_capped_but_counted(self):
        source = self.source('scope.pdf', [('Page 1', SCOPE)])
        chunk = source.chunks.get()
        rejected = [{'text': f'candidate {index}'} for index in range(oa.REJECTED_KEPT * 3)]  # 150 found
        chunk.claims = {'v': oa.VERSION, 'extracted': [], 'rejected': rejected[:oa.REJECTED_KEPT],
                        'rejected_total': len(rejected), 'sections': []}
        chunk.save()
        diagnostics = oa._compile(self.report)['evidence_debug'][0]
        self.assertEqual(len(diagnostics['rejected']), oa.REPORT_REJECTED_KEPT)
        self.assertEqual(diagnostics['evidence_rejected'], len(rejected))

    def test_email_field_parser_reads_email_messages_only(self):
        self.source('scope.pdf', [('Page 1', EMAIL)])
        self.source('forward.msg', [('Message 1 of 1', EMAIL), ('Attachment scope.pdf › Page 1', EMAIL)],
                    ingest={'messages': [{'location': 'Message 1 of 1', 'subject': f'{fx.REFERENCE} invitation',
                                          'from_address': f'tenders@{fx.CLIENT_DOMAIN}'}]})
        calls = []
        real = oa.email_evidence_records

        def spy(subject, body_text, **kwargs):
            calls.append((kwargs['source_name'], subject))
            return real(subject, body_text, **kwargs)

        with patch.object(oa, 'email_evidence_records', side_effect=spy), \
                patch.object(oa, 'document_evidence_records', side_effect=AssertionError('document parsed as email')):
            oa._compile(self.report)
        self.assertEqual(calls, [('forward.msg', f'{fx.REFERENCE} invitation')])

    def test_email_saved_as_pdf_counts_as_email(self):
        source = self.source('printout.pdf', [('Message 1 of 1', EMAIL)],
                             ingest={'messages': [{'location': 'Message 1 of 1'}], 'email_printout': True})
        self.assertTrue(oa._is_email_source(source))
        self.assertFalse(oa._is_email_source(self.source('scope.pdf', [('Page 1', SCOPE)])))
