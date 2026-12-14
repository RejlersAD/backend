"""Tender Bulletin precedence (DEC-TP-001, Thomas specification gap 1)."""
from django.test import SimpleTestCase

from apps.sales.technical_proposal_authoring import excerpt_pool, is_primary_requirement
from proposal_engine.precedence import apply_precedence, fact_order, sort_key, source_rank
from apps.sales.tender_requirements import extract_tender_requirements
from unittest.mock import patch

# The covering-letter recipient (opportunity contact) is not under test in the fact rules.
LETTERHEAD = {'recipient_name': '', 'recipient_title': '', 'recipient_company': '', 'recipient_address': '',
              'recipient_email': '', 'adnoc_unified_code': ''}


def source(pk, path, text):
    return {'source_id': pk, 'source_identity': f'identity-{pk}', 'source_name': path.rsplit('/', 1)[-1],
            'source_path': path, 'folder': 'tender', 'parse_status': 'ready', 'chunks': [{'location': 'page 1', 'text': text}]}


RFT = source(1, '02_RFT/Request for Tender.pdf',
             '4.2 The Contractor shall submit the FEED report within 8 weeks of award.\n'
             '4.3 The Contractor shall provide a monthly progress report to the Company.\n')
TB2 = source(2, '03_TBs/TB-02/Tender Bulletin Form-Final.docx',
             'Tender Bulletin No. 2\n1. Clause 4.2 is replaced as follows: The Contractor shall submit the '
             'FEED report within 12 weeks of award.\n')


def run(*sources):
    requirements, amendments, _ = extract_tender_requirements(list(sources))
    return apply_precedence(requirements, amendments, list(sources))


class SourceRankTests(SimpleTestCase):
    def test_bulletins_outrank_clarifications_scope_and_rft(self):
        paths = ['02_RFT/Request for Tender.pdf', '02_RFT/1. SOW - P11732/TOR CI package.pdf',
                 '04_TCs/TQ-01 Response.xlsx', '03_TBs/TB-01/BOQ.xlsx', '03_TBs/TB4/Attachment-1.docx',
                 '02_RFT/Attachment/Site Location.pdf']
        ordered = sorted(paths, key=lambda path: sort_key(source_rank(path)))
        self.assertEqual(ordered, ['03_TBs/TB4/Attachment-1.docx', '03_TBs/TB-01/BOQ.xlsx',
                                   '04_TCs/TQ-01 Response.xlsx', '02_RFT/1. SOW - P11732/TOR CI package.pdf',
                                   '02_RFT/Attachment/Site Location.pdf', '02_RFT/Request for Tender.pdf'])

    def test_bulletin_number_from_folder_name_or_text(self):
        self.assertEqual(source_rank('03_TBs/TB-03/Tender Bulletin Form 3.docx')['number'], 3)
        self.assertEqual(source_rank('03_TBs/Tender Bulletin Form-Final.docx', 'TENDER BULLETIN NO. 5')['number'], 5)
        self.assertEqual(source_rank('03_TBs/TB-02/x.pdf')['label'], 'Tender Bulletin 2')

    def test_bulletin_file_in_numbered_folder_is_a_primary_tender_document(self):
        self.assertTrue(is_primary_requirement({'source_file': 'Attachment-1.docx',
                                                'source_path': '03_TBs/TB4/Attachment-1.docx'}))


class ApplyPrecedenceTests(SimpleTestCase):
    def test_bulletin_replacement_removes_the_rft_requirement(self):
        result = run(RFT, TB2)
        active = [item['requirement_text'] for item in result['active']]
        superseded = [item['requirement_text'] for item in result['superseded']]
        self.assertTrue(any('8 weeks' in text for text in superseded), superseded)
        self.assertFalse(any('8 weeks' in text for text in active), active)
        self.assertTrue(any('12 weeks' in text for text in active), active)
        self.assertTrue(any('monthly progress report' in text for text in active))
        self.assertEqual(result['active'][0]['authority'], 'Tender Bulletin 2')   # latest bulletin first
        self.assertTrue(result['amendments'][0]['applied'])
        self.assertIn('TB_REQUIREMENTS_SUPERSEDED', [item['code'] for item in result['findings']])
        self.assertEqual(result['bulletins'], [{'authority': 'Tender Bulletin 2',
                                                'path': '03_TBs/TB-02/Tender Bulletin Form-Final.docx'}])

    def test_bulletin_detected_by_folder_even_without_bulletin_in_file_name(self):
        tb = dict(TB2, source_path='03_TBs/TB4/Attachment-1.docx', source_name='Attachment-1.docx',
                  chunks=[{'location': 'page 1', 'text': 'Clause 4.2 is replaced: The Contractor shall submit '
                                                          'the FEED report within 10 weeks of award.\n'}])
        result = run(RFT, tb)
        self.assertEqual(len(result['superseded']), 1)

    def test_ambiguous_clause_is_flagged_not_applied(self):
        sow = source(3, '02_RFT/1. SOW - P11732/TOR CI package.pdf',
                     '4.2 The Contractor shall perform a site survey of the existing pipe rack.\n')
        result = run(RFT, sow, TB2)
        self.assertEqual(result['superseded'], [])
        codes = [item['code'] for item in result['findings']]
        self.assertIn('TB_AMENDMENT_UNRESOLVED', codes)
        self.assertFalse(result['amendments'][0]['applied'])

    def test_unmatched_clause_is_flagged(self):
        tb = dict(TB2, chunks=[{'location': 'page 1', 'text': 'Clause 9.9 is replaced: The Contractor shall '
                                                              'attend a kick-off meeting.\n'}])
        result = run(RFT, tb)
        self.assertEqual(result['superseded'], [])
        message = next(item['message'] for item in result['findings'] if item['code'] == 'TB_AMENDMENT_UNRESOLVED')
        self.assertIn('9.9', message)

    def test_amended_clause_stays_active_and_names_the_bulletin(self):
        tb = dict(TB2, chunks=[{'location': 'page 1', 'text': 'Clause 4.3 is amended to add: The Contractor shall '
                                                              'include an S-curve in each report.\n'}])
        result = run(RFT, tb)
        amended = next(item for item in result['active'] if 'monthly progress' in item['requirement_text'])
        self.assertEqual(amended['amended_by_authority'], ['Tender Bulletin 2'])
        self.assertEqual(result['superseded'], [])

    def test_earlier_bulletin_cannot_override_a_later_one(self):
        tb1 = source(5, '03_TBs/TB-01/Tender Bulletin Form.docx',
                     'Clause 7.1 is replaced: The Contractor shall use the old template.\n')
        tb2 = dict(TB2, chunks=[{'location': 'page 1',
                                 'text': '7.1 The Contractor shall submit the deliverables in native format.\n'}])
        result = run(tb1, tb2)
        self.assertEqual(result['superseded'], [])
        self.assertIn('equal or higher authority',
                      next(item['message'] for item in result['findings'] if item['code'] == 'TB_AMENDMENT_UNRESOLVED'))


class ProposalFactsTests(SimpleTestCase):
    @patch('apps.sales.letter_context.build_letterhead', return_value=LETTERHEAD)
    def test_bulletins_change_validity_but_not_the_tender_reference(self, _):
        # Found in the Q-102135 run: TB-02's form quotes another number; the RFT reference stays.
        from types import SimpleNamespace

        from apps.sales.technical_proposal_authoring import proposal_facts

        rft = source(1, '02_RFT/Request for Tender.pdf',
                     'RFT Number: 6000116210. The bid shall remain valid for 90 days.\n')
        tb = source(2, '03_TBs/TB-02/Tender Bulletin Form-Final.docx',
                    'Tender No. 3000081712. The bid shall remain valid for 120 days.\n')
        pool = excerpt_pool([], [rft, tb], 1400)
        config = {'company': {'name': 'Rejlers'}, 'facts': {
            'rft_number': {'pattern': r'(?:RFT|Tender)\s*(?:No\.?|Number)\s*[:.#]?\s*(\d{8,12})'},
            'validity_days': {'pattern': r'valid for (\d{2,3}) days', 'bulletin_overrides': True}}}
        quote = SimpleNamespace(deal=SimpleNamespace(deal_code='Q-1', deal_name='Study', project_duration_months=None),
                                client=SimpleNamespace(company_name='Client'))
        facts, provenance = proposal_facts(quote, pool, config, 1)
        self.assertEqual(facts['rft_number'], '6000116210')
        self.assertEqual(facts['validity_days'], '120')
        self.assertEqual(provenance['validity_days']['supersedes'], '90')

    @patch('apps.sales.letter_context.build_letterhead', return_value=LETTERHEAD)
    def test_bulletin_overall_projects_duration_overrides_a_package_duration(self, _):
        # Q-102142 V23 printed "4 months" from a scope document; TB-02 of RFT 6000116210 sets
        # "Overall projects duration for all the11 Projects will be 9 months".
        from pathlib import Path
        from types import SimpleNamespace

        import yaml
        from django.conf import settings

        from apps.sales.technical_proposal_authoring import proposal_facts

        path = Path(settings.BASE_DIR) / 'proposal_engine' / 'config' / 'rejlers_technical_proposal.yaml'
        rule = yaml.safe_load(path.read_text(encoding='utf-8'))['facts']['completion_period']
        sow = source(1, '02_RFT/Doc/1. SOW - P11732/TOR CI package.pdf',
                     'The project completion period shall be 4 months from the kick-off meeting.\n')
        tb = source(2, '03_TBs/TB-02/Tender Bulletin Form-Final.docx',
                    'Overall projects duration for all the11 Projects will be 9 months.\n')
        quote = SimpleNamespace(deal=SimpleNamespace(deal_code='Q-1', deal_name='Study', project_duration_months=None),
                                client=SimpleNamespace(company_name='Client'))
        facts, provenance = proposal_facts(quote, excerpt_pool([], [sow, tb], 1400),
                                           {'company': {'name': 'Rejlers'}, 'facts': {'completion_period': rule}}, 1)
        self.assertEqual(facts['completion_period'], '9 months')
        self.assertEqual(provenance['completion_period'].get('authority'), 'Tender Bulletin 2')
        # A package's own SOW states that package's duration only, never the overall duration.
        facts, provenance = proposal_facts(quote, excerpt_pool([], [sow], 1400),
                                           {'company': {'name': 'Rejlers'}, 'facts': {'completion_period': rule}}, 1)
        self.assertNotIn('completion_period', facts)
        self.assertEqual(provenance['completion_period']['package_values'][0]['value'], '4 months')

    @patch('apps.sales.letter_context.build_letterhead', return_value=LETTERHEAD)
    def test_tb01_package_duration_never_becomes_the_overall_duration_set_by_tb02(self, _):
        # Q-102142 Rev 26: TB-01 issued the Core Lab TOR (clause 8.1: 4 months for that package);
        # TB-02 sets the overall duration of all 11 projects at 9 months.
        from pathlib import Path
        from types import SimpleNamespace

        import yaml
        from django.conf import settings

        from apps.sales.technical_proposal_authoring import proposal_facts

        path = Path(settings.BASE_DIR) / 'proposal_engine' / 'config' / 'rejlers_technical_proposal.yaml'
        rule = yaml.safe_load(path.read_text(encoding='utf-8'))['facts']['completion_period']
        core_lab = source(1, '02_Tender/03_TBs/TB-01/TOR FOR MODIFICATION WORKS AT ADNOC CORE LAB-1.pdf',
                          '8.1 The total project duration shall be 4 months from the date of award.\n')
        tb02 = source(2, '02_Tender/03_TBs/TB-02/Tender Bulletin Form-Final.docx',
                      'TB-02 Overall projects duration for all the11 Projects will be 9 months.\n')
        quote = SimpleNamespace(deal=SimpleNamespace(deal_code='Q-1', deal_name='Study', project_duration_months=None),
                                client=SimpleNamespace(company_name='Client'))
        config = {'company': {'name': 'Rejlers'}, 'facts': {'completion_period': rule}}
        facts, provenance = proposal_facts(quote, excerpt_pool([], [core_lab, tb02], 1400), config, 1)
        self.assertEqual(facts['completion_period'], '9 months')
        self.assertEqual(provenance['completion_period']['authority'], 'Tender Bulletin 2')
        self.assertNotIn('supersedes', provenance['completion_period'])   # 4 months was never the overall value
        self.assertEqual([v['value'] for v in provenance['completion_period']['package_values']], ['4 months'])
        # Without TB-02 there is no overall duration: TB-01's package duration does not stand in for it.
        facts, _ = proposal_facts(quote, excerpt_pool([], [core_lab], 1400), config, 1)
        self.assertNotIn('completion_period', facts)


class FactOrderTests(SimpleTestCase):
    def test_latest_bulletin_then_rft_then_other_documents(self):
        result = run(RFT, TB2)
        pool = excerpt_pool(result['active'], [RFT, TB2, source(4, '02_RFT/1. SOW - P1/TOR.pdf', 'x' * 60)], 1400)
        first = fact_order(pool)[0]
        self.assertEqual(first['rank']['tier'], 4)
        tiers = [item['rank']['tier'] for item in fact_order(pool)]
        self.assertLess(tiers.index(0), tiers.index(2))   # RFT before SOW for facts
