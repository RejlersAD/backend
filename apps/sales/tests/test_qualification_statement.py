"""The drafted Qualification Statement follows the Q-101505 Rev 0 layout."""
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales import technical_proposal_authoring as authoring
from proposal_engine.authored import load_authored_config

FACTS = {'rft_number': '6000116210', 'tender_title': 'Study & FEED', 'quote_ref': 'Q-1', 'client': 'ADNOC',
         'company': 'Rejlers'}
EXCERPTS = [{'id': 'TR-1', 'kind': 'tender', 'source': 'RFT.pdf', 'location': 'p1', 'text': 'Number of wells TBC'}]
ANSWER = {'status': 'completed', 'proposal': {
    'technical': [{'reference': 'Project No.: P14460B', 'citations': ['TR-1'], 'justification': 'As the number of '
                   'wells are unknown.', 'qualification': 'The Bidder will prepare typical drawings. [TR-1]'},
                  {'reference': 'Overall Project Schedule', 'qualification': 'The Bidder proposes 12 months.',
                   'justification': 'Realistic timeline', 'citations': []}],
    'commercial': [], 'open_points': []}}


class QualificationStatementDraftTests(SimpleTestCase):
    def setUp(self):
        self.config = load_authored_config()
        self.section = next(item for item in self.config['sections'] if item['key'] == 'qs')
        self.part = self.section['parts'][0]

    @patch.object(authoring, 'select_excerpts', return_value=EXCERPTS)
    @patch.object(authoring, '_call', return_value=ANSWER)
    def test_writer_items_become_template_tables(self, call, _):
        outcome = authoring.draft_section(self.section, [], [], FACTS, self.config)
        self.assertEqual(call.call_args.args[1], authoring.QUALIFICATION_SCHEMA)
        blocks = outcome['blocks']
        self.assertEqual(blocks[0], {'type': 'part', 'text': 'QUALIFICATION STATEMENT', 'hidden': True})
        self.assertEqual(blocks[1]['text'], 'RFT Title: STUDY & FEED')
        technical, commercial = [block for block in blocks if block['type'] == 'table']
        self.assertEqual(technical['rows'], [['1.', 'Project No.: P14460B', 'The Bidder will prepare typical drawings.',
                                              'As the number of wells are unknown.']])
        self.assertEqual(commercial['rows'], [['-', '-', 'None', '-']])
        self.assertEqual(outcome['cited'], {'TR-1'})
        self.assertIn('UNSUPPORTED_STATEMENT_REMOVED', {item['code'] for item in outcome['findings']})

    @patch.object(authoring, 'select_excerpts', return_value=EXCERPTS)
    @patch.object(authoring, '_call', return_value=ANSWER)
    def test_reviewer_edit_keeps_template_layout(self, *_):
        original = authoring.draft_section(self.section, [], [], FACTS, self.config)['blocks']
        index = next(i for i, block in enumerate(original) if block['type'] == 'table')
        edited = [dict(block, ref=i) for i, block in enumerate(original)]
        edited[index] = {'type': 'table', 'ref': index, 'columns': original[index]['columns'],
                         'rows': [['1.', 'Project No.: P14460B', 'Reworded by the reviewer.', 'Unknown wells.']]}
        kept = authoring.validate_section_blocks(original, edited)
        self.assertTrue(kept[0]['hidden'])
        self.assertEqual(kept[index]['banner'], original[index]['banner'])
        self.assertEqual((kept[index]['widths'], kept[index]['header_shade']), ([8, 24, 44, 24], False))
        self.assertEqual(kept[index]['rows'][0][2], 'Reworded by the reviewer.')

    def test_deterministic_mode_leaves_empty_tables_and_an_open_point(self):
        config = dict(self.config, author=dict(self.config['author'], mode='deterministic'))
        outcome = authoring.draft_part(self.part, [], [], FACTS, config)
        tables = [block for block in outcome['blocks'] if block['type'] == 'table']
        self.assertEqual(len(tables), 2)
        self.assertEqual([item['code'] for item in outcome['findings']], ['OPEN_POINT'])
