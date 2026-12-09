"""Technical proposal drafting without AI (DEC-TP-001, author mode "deterministic")."""
from unittest import skip
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales.deterministic_authoring import deliverable_rows, draft_part_deterministic, find_clause
from apps.sales.technical_proposal_authoring import excerpt_pool
from proposal_engine.authored import load_authored_config

TOR = ('1.0 INTRODUCTION\nThe Company operates the Asab field firewater network.\n'
       '2.0 OBJECTIVES\nThe objective is to replace the corroded firewater lines.\n'
       '3.0 SCOPE OF WORK\nThe Consultant shall perform the FEED for the new network.\n'
       '• Site survey of the existing lines\n• Hydraulic analysis\n'
       '4.0 DELIVERABLES\n'
       '1. Process Design Basis\n2. Hydraulic study report\n3. HAZOP report\n4. Piping plot plan\n'
       '5. Cost estimate (+/-15%)\n'
       '5.0 SCHEDULE\nThe services shall be completed within 26 weeks.\n')


def tender_source(pk, path, text):
    return {'source_id': pk, 'source_identity': f'id-{pk}', 'source_name': path.rsplit('/', 1)[-1], 'source_path': path,
            'folder': 'tender', 'parse_status': 'ready', 'chunks': [{'location': 'page 1', 'text': text}]}


def pool():
    from apps.sales.tender_requirements import extract_tender_requirements
    from proposal_engine.precedence import apply_precedence

    sources = [tender_source(1, '02_RFT/Doc/8. SOW - P14462/P14462-14-99-93-0601-1 TOR.pdf', TOR),
               tender_source(2, '02_RFT/Request for Tender.pdf',
                             '1. DEFINITIONS\nCOMPANY means ADNOC Onshore.\n2. GENERAL\nThe bid shall be valid for 120 days.\n')]
    requirements, amendments, _ = extract_tender_requirements(sources)
    active = apply_precedence(requirements, amendments, sources)['active']
    return excerpt_pool(active, sources, 1400)


def part(key):
    config = load_authored_config()
    return config, next(p for section in config['sections'] for p in section.get('parts') or [] if p['key'] == key)


def no_ai(*args, **kwargs):
    raise AssertionError('the deterministic author must not call the AI provider')


@patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=no_ai)
class DeterministicAuthoringTests(SimpleTestCase):
    def draft(self, key):
        config, configured = part(key)
        config['author']['mode'] = 'deterministic'
        from apps.sales.technical_proposal_authoring import draft_part, standard_pool
        return draft_part(configured, pool(), standard_pool(config['templates']['standard_content']), {}, config)

    def test_clause_is_found_by_heading_and_cited(self, _):
        items = [item for item in pool() if not item['requirement'] and 'TOR' in item['source']]
        title, body, citations = find_clause(items, 'OBJECTIVES?')
        self.assertEqual(title, '2.0 OBJECTIVES')
        self.assertEqual(body, 'The objective is to replace the corroded firewater lines.')
        self.assertEqual(citations, [items[0]['id']])
        self.assertIsNone(find_clause(items, 'WARRANTY'))

    def test_a_clause_keeps_its_sub_clauses_and_ends_at_the_next_sibling(self, _):
        items = [{'id': 'T1', 'text': '3.0 SCOPE OF WORK\nGeneral scope text.\n3.1 Process\nProcess scope.\n'
                                     '3.2 Piping\nPiping scope.\n4.0 DELIVERABLES\nReports.'}]
        title, body, _ = find_clause(items, 'SCOPE OF WORK')
        self.assertEqual(title, '3.0 SCOPE OF WORK')
        self.assertIn('3.2 Piping', body)
        self.assertNotIn('DELIVERABLES', body)

    def test_scope_packages_quote_each_package_tor(self, _):
        outcome = self.draft('scope')
        texts = [block.get('text') for block in outcome['blocks']]
        self.assertIn('SCOPE 1: P14462 – P14462-14-99-93-0601-1 TOR', texts)
        self.assertIn('The Company operates the Asab field firewater network.', texts)
        bullets = next(block for block in outcome['blocks'] if block['type'] == 'bullets')
        self.assertEqual(bullets['items'], ['Site survey of the existing lines', 'Hydraulic analysis'])
        self.assertTrue(all(block.get('citations') for block in outcome['blocks'] if block['type'] != 'heading'))
        codes = [f['code'] for f in outcome['findings']]
        self.assertIn('DRAFTED_WITHOUT_AI', codes)
        self.assertIn('EDITORIAL_REVIEW_REQUIRED', codes)

    def test_deliverables_are_grouped_by_discipline_in_register_format(self, _):
        outcome = self.draft('deliverables')
        table = next(block for block in outcome['blocks'] if block['type'] == 'table')
        self.assertEqual(table['columns'], ['Sr. No', 'Deliverable Title', 'Remarks'])
        self.assertEqual(table['rows'][:3], [['A.', 'Process', ''], ['1', 'Process Design Basis', ''],
                                             ['2', 'Hydraulic study report', '']])
        self.assertIn(['B.', 'HSE', ''], table['rows'])
        self.assertIn(['1', 'Cost estimate (+/-15%)', ''], table['rows'])

    def test_standard_text_is_used_verbatim_with_the_tender_requirements_quoted(self, _):
        outcome = self.draft('quality')
        self.assertTrue(any(block['type'] == 'paragraph' and block['citations'][0].startswith('STD-')
                            for block in outcome['blocks']))
        engineering = self.draft('engineering_execution')
        headings = [block['text'] for block in engineering['blocks'] if block['type'] == 'heading']
        self.assertIn('DESIGN GUIDELINES', headings)
        self.assertNotIn('MOBILIZATION', headings)          # belongs to the execution overview part

    def test_missing_clause_gives_a_placeholder_and_never_invented_text(self, _):
        from apps.sales.technical_proposal_authoring import standard_pool
        config, configured = part('statement')     # no tender clause answers a qualification statement
        configured = {key: value for key, value in configured.items() if key != 'mode'}
        outcome = draft_part_deterministic(configured, pool(), standard_pool(config['templates']['standard_content']),
                                           {}, config)
        self.assertEqual(outcome['blocks'][0]['citations'], [])
        self.assertTrue(outcome['blocks'][0]['text'].startswith('[To be written by the proposal engineer'))
        self.assertIn('TENDER_CLAUSE_NOT_FOUND', [f['code'] for f in outcome['findings']])

    @skip('Integration merge kept the sales qualification_statement layout (rule-based rows without AI); '
          'covered by test_qualification_statement.')
    def test_qualification_statement_without_ai_keeps_the_baseline_layout(self, _):
        outcome = self.draft('statement')
        tables = [block for block in outcome['blocks'] if block['type'] == 'table']
        self.assertEqual([table['rows'] for table in tables], [[['-', '-', 'None', '-']]] * 2)
        self.assertEqual([f['code'] for f in outcome['findings']], ['OPEN_POINT'])

    def test_definitions_come_from_the_rft(self, _):
        outcome = self.draft('definitions')
        self.assertIn('COMPANY means ADNOC Onshore.', [block.get('text') for block in outcome['blocks']])


class RealTenderLayoutTests(SimpleTestCase):
    def test_split_headings_contents_entries_page_furniture_and_sentences(self):
        # Layouts found in the Q-102135 ADNOC TORs.
        text = ('5.5 FEED DELIVERABLES ....................... 15\n5.6 FEED SCOPE OF WORK ........ 15\n'
                'The project deliverables as required by COMPANY.\nSecurity Code : 1 - Public\n'
                '5.5\nFEED DELIVERABLES\na)\nHSE Plan\nb)\nPiping plot plan\nPage: 14 of 37\nSecurity Code : 1 - Public\n'
                '5.6\nFEED SCOPE OF WORK\nSecurity Code : 1 - Public\nScope text.\n')
        title, body, _ = find_clause([{'id': 'T1', 'text': text}], '(?:LIST OF )?DELIVERABLES')
        self.assertEqual(title, '5.5 FEED DELIVERABLES')
        self.assertEqual(body, 'a) HSE Plan\nb) Piping plot plan')
        self.assertEqual(deliverable_rows(body, {'HSE': 'HSE', 'Piping': 'piping'}),
                         [['A.', 'HSE', ''], ['1', 'HSE Plan', ''], ['B.', 'Piping', ''], ['1', 'Piping plot plan', '']])


class NumberedClauseFirstTests(SimpleTestCase):
    def test_a_cover_page_title_does_not_hide_the_numbered_clause(self):
        text = ('SCOPE OF WORK\nREV. DATE ORIGINATOR REVIEWED\n1.0 INTRODUCTION\nIntro.\n'
                '3.0 SCOPE OF WORK\nThe Consultant shall perform the FEED.\n4.0 DELIVERABLES\nReports.\n')
        title, body, _ = find_clause([{'id': 'T1', 'text': text}], 'SCOPE OF (?:WORK|SERVICES)')
        self.assertEqual((title, body), ('3.0 SCOPE OF WORK', 'The Consultant shall perform the FEED.'))


class DeliverableRowsTests(SimpleTestCase):
    def test_wrapped_items_are_joined_and_unknown_disciplines_are_general(self):
        rows = deliverable_rows('1. Electrical load list\n2. Final report for the\nengineering study\n3. Kick-off minutes\n',
                                {'Electrical': 'electrical', 'Cost estimate and others': 'report'})
        self.assertEqual(rows, [['A.', 'Electrical', ''], ['1', 'Electrical load list', ''],
                                ['B.', 'Cost estimate and others', ''], ['1', 'Final report for the engineering study', ''],
                                ['C.', 'General', ''], ['1', 'Kick-off minutes', '']])
