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
        self.assertEqual(chunk.claims['v'], oa.CHUNK_RULES)
        self.assertTrue(chunk.claims['clauses'])
        with patch.object(oa, 'extract_opportunity_evidence', side_effect=AssertionError('rules ran twice')):
            compiled = oa._compile(self.report)
        self.assertEqual(compiled['evidence_debug'][0]['evidence_extracted'], len(chunk.claims['extracted']))

    def test_report_groups_carry_the_document_role(self):
        self.source('Q-ENGINE-eoi.pdf', [('Page 1', SCOPE)], folder='correspondence')
        self.source('Scope of Work.pdf', [('Page 1', SCOPE)], folder='tender')
        roles = [(group['role'], group['role_rule']) for group in
                 load_evidence_debug(oa._compile(self.report), chunk_text=False)]
        self.assertEqual(roles, [('own_document', 'role.own_reference_in_name'), ('scope', 'role.name.scope')])

    def test_deadline_fields_are_sourced_and_own_documents_ignored(self):
        due = 'Submission is due by 29.11.2026 at 10 PM GST.'
        tender = self.source('Instructions to Bidders.pdf', [('Page 4', f'Bid preparation\n{due}')], folder='tender')
        self.source('Q-ENGINE-eoi.pdf', [('Page 1', 'Submission due 01.12.2026.')], folder='correspondence')
        self.source('forward.msg', [('Message 2 of 2', f'Dear Bidder,\n{due}')],
                    ingest={'messages': [{'location': 'Message 2 of 2'}]})
        field = oa._compile(self.report)['engine']['fields']['submission_deadline']
        self.assertEqual((field['status'], field['selected']),
                         ('agreed', {'date': '2026-11-29', 'time': '22:00', 'zone': 'Asia/Dubai'}))
        self.assertEqual(field['candidates_total'], 2)
        source = field['candidates'][0]['source']
        self.assertEqual((source['source_id'], source['location'], source['role']),
                         (tender.pk, 'Page 4', 'instructions'))
        chunk = Chunk.objects.get(pk=source['chunk_id'])
        self.assertEqual(chunk.text[source['start']:source['end']], '29.11.2026 at 10 PM GST')
        self.assertIn('deadline.submission', field['candidates'][0]['rule_ids'])

    def test_differing_deadlines_are_a_conflict_not_a_choice(self):
        self.source('ITB.pdf', [('Page 1', 'Offers are due on 29.11.2026.')], folder='tender')
        self.source('Addendum 1.pdf', [('Page 1', 'The closing date is extended; offers are due on 06.12.2026.')],
                    folder='tender')
        field = oa._compile(self.report)['engine']['fields']['submission_deadline']
        self.assertEqual((field['status'], field['selected']), ('conflict', None))
        self.assertEqual([value['date'] for value in field['values']], ['2026-11-29', '2026-12-06'])
        step = next(item for item in oa._compile(self.report)['engine']['next_steps']
                    if item['rule_id'] == 'next.field_values_differ')
        self.assertEqual((step['kind'], step['field'], step['sources_total']), ('clarification', 'submission_deadline', 2))

    def test_every_engine_citation_can_be_opened_from_the_report_view(self):
        due = 'Submission is due by 29.11.2026 at 10 PM GST.'
        terms = '7. Liquidated Damages\nDelay damages of 0.5% per week apply. The contractor shall provide piping design.'
        first = self.source('Instructions to Bidders.pdf', [('Page 4', due)], folder='tender')
        second = self.source('General Conditions.pdf', [('Page 3', terms)], folder='tender')
        engine = oa._compile(self.report)['engine']
        self.assertEqual(oa._engine_source_ids(engine), {str(first.pk), str(second.pk)})
        self.assertEqual(oa._engine_source_ids(None), set())

    def test_scorecard_and_clause_reviews_come_from_tender_documents_only(self):
        terms = '7. Liquidated Damages\nDelay damages of 0.5% per week apply. The contractor shall provide piping design.'
        tender = self.source('General Conditions.pdf', [('Page 3', terms)], folder='tender')
        self.source('Q-ENGINE-proposal.pdf', [('Page 1', 'Our ISO 9001 certificate is attached.')], folder='proposal')
        engine = oa._compile(self.report)['engine']
        capability = engine['scorecard']['dimensions'][0]
        self.assertEqual([row['requirement'] for row in capability['workings']], ['piping'])
        self.assertEqual(capability['workings'][0]['sources'][0]['source_id'], tender.pk)
        self.assertEqual(engine['scorecard']['dimensions'][1]['status'], 'no_requirements_found')  # own document
        clause = engine['clauses']['liquidated_damages']['sources'][0]
        self.assertEqual((clause['number'], clause['location']), ('7', 'Page 3'))
        kinds = {(item['kind'], item['rule_id']) for item in engine['next_steps']}
        self.assertIn(('review', 'next.review_clause_category'), kinds)
        self.assertIn(('clarification', 'next.field_not_found'), kinds)
        self.assertIn(('internal', 'next.confirm_internal_input'), kinds)
        self.assertTrue(all(item['sources'] or item['rule_id'] for item in engine['next_steps']))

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
        self.assertEqual([set(item) for item in stored], [{'id', 'chars'}] * 2)
        self.assertEqual(stored[0]['chars'], len(SCOPE))
        loaded = load_evidence_debug(compiled)
        self.assertEqual([(item['location'], item['text']) for item in loaded[0]['chunks']],
                         [('Page 1', SCOPE), ('Page 2', 'Second page')])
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
            self.assertFalse({'text', 'excerpt', 'name', 'source_name', 'source_id', 'file_id', 'reason', 'status'}
                             & set(claim))
            self.assertTrue(compiled['evidence_values']['text'][claim['text_ref']].strip())
        group = compiled['evidence_debug'][0]
        self.assertNotIn('document_discovered', group)  # defaults are not stored
        self.assertTrue(load_evidence_debug(compiled, chunk_text=False)[0]['document_discovered'])
        loaded = load_evidence_debug(compiled, chunk_text=False)[0]['extracted'][0]
        self.assertEqual(loaded['excerpt'], loaded['text'])
        self.assertEqual((loaded['name'], loaded['source_id'], loaded['file_id'], loaded['folder']),
                         ('scope.pdf', source.pk, 'f-1', 'tender'))
        self.assertEqual(loaded['source_location'], 'Page 1')
        self.assertTrue(loaded['reason'])
        self.assertEqual(loaded['status'], 'likely')

    def test_stored_form_restores_every_field(self):
        from apps.sales.evidence.stored_evidence import StoredForm

        group = {'source_id': 7, 'source_key': 'upload:7', 'source_name': 'scope.pdf', 'provider': 'radai',
                 'document_discovered': True, 'document_parsed': True, 'sections_identified': [],
                 'evidence_extracted': 2, 'evidence_rejected': 0, 'evidence_unresolved': 2, 'evidence_verified': 0,
                 'rejected': [], 'parse_status': 'ready', 'parse_reason': '', 'chunks': [{'id': 1, 'chars': 9}],
                 'file_id': 'f-7', 'folder': 'tender'}
        claims = [{'kind': 'deadline', 'text': 'Submit by 29/11/2026', 'excerpt': 'Submit by 29/11/2026',
                   'date': '2026-11-29', 'status': 'likely', 'confidence': 86.0, 'reason': 'Date rule',
                   'location': 'Page 1', 'source_location': 'Page 1', 'source_id': 7, 'name': 'scope.pdf',
                   'source_name': 'scope.pdf', 'file_id': 'f-7', 'folder': 'tender', 'evidence_type': 'deadline'},
                  {'kind': 'risk', 'text': 'Liquidated damages apply', 'excerpt': 'Clause 13: Liquidated damages apply',
                   'date': '', 'status': 'conflict', 'confidence': 70.0, 'reason': 'Date rule',
                   'location': 'Page 2', 'source_location': 'Annex', 'source_id': 7, 'name': 'scope.pdf',
                   'source_name': 'scope.pdf', 'file_id': 'f-7', 'folder': 'tender'}]
        form = StoredForm()
        stored = form.group({**group, 'extracted': [form.claim(claim, group) for claim in claims]})
        self.assertEqual(form.values['reason'], ['Date rule'])
        loaded = load_evidence_debug({'evidence_debug': [stored], 'evidence_values': form.values}, chunk_text=False)[0]
        self.assertEqual(loaded, {**group, 'extracted': claims})

    def test_rejected_candidates_are_capped_but_counted(self):
        source = self.source('scope.pdf', [('Page 1', SCOPE)])
        chunk = source.chunks.get()
        rejected = [{'text': f'candidate {index}'} for index in range(oa.REJECTED_KEPT * 3)]  # 150 found
        chunk.claims = {'v': oa.CHUNK_RULES, 'extracted': [], 'rejected': rejected[:oa.REJECTED_KEPT],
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
