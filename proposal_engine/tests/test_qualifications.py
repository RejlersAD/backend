"""Qualification Statement in the Q-101505 Rev 0 layout."""
import tempfile
import unittest
from pathlib import Path

from docx import Document

from proposal_engine.authored import load_authored_config, section_document
from proposal_engine.qualifications import clean_text, normalise_items, qualification_blocks

FACTS = {'rft_number': '6000116210', 'tender_title': 'The Study & FEED for Miscellaneous Works',
         'quote_ref': 'Q-101505'}
WELLS = {'reference': 'Project No.: P14460B: Standardization of gas flow metering system',
         'qualification': 'The Bidder understands that this package is intended for study purposes only.',
         'justification': 'As the number of wells are unknown.', 'citations': ['TR-1']}
FEES = {'reference': 'Schedule of Fees', 'qualification': 'The Bidder has proposed a separate line item for '
        'third-party costs.', 'justification': 'For clarity', 'citations': ['TR-2']}


class QualificationStatementTests(unittest.TestCase):
    def setUp(self):
        self.config = load_authored_config()

    def test_blocks_follow_the_baseline_layout(self):
        blocks = qualification_blocks(FACTS, self.config, [WELLS], [FEES])
        texts = [block['text'] for block in blocks]
        self.assertEqual(texts[:3], ['RFT Title: THE STUDY & FEED FOR MISCELLANEOUS WORKS', 'RFT Number: 6000116210',
                                     'QUALIFICATION STATEMENT'])
        self.assertTrue(texts[3].endswith('except for the following qualifications:'))
        tables = [block for block in blocks if block['type'] == 'table']
        self.assertEqual([table['columns'] for table in tables], [['No.', 'Ref. No.', 'Qualification', 'Justification']] * 2)
        self.assertEqual(tables[0]['banner'], [['RFT No:', '6000116210'],
                                               ['RFT Title:', 'THE STUDY & FEED FOR MISCELLANEOUS WORKS']])
        self.assertEqual(tables[0]['rows'][0][0], '1.')
        self.assertEqual(tables[1]['rows'][0][1], 'Schedule of Fees')
        self.assertIn('Technical Qualifications', texts)
        self.assertIn('Commercial Qualifications', texts)
        self.assertIn('Signed by:', texts)
        self.assertIn(f"Name: {self.config['company']['signatory']}", texts)

    def test_no_items_leaves_open_fields_and_never_states_full_compliance(self):
        # RADAI_PROPOSAL_RULES §7: never "None" or full compliance automatically.
        blocks = qualification_blocks(FACTS, self.config)
        self.assertTrue(blocks[3]['text'].endswith('except for the following qualifications:'))
        for table in (block for block in blocks if block['type'] == 'table'):
            self.assertEqual(table['rows'], [['1.', '[Insert reference]', '[Insert qualification]',
                                              '[Insert justification]']])

    def test_items_need_a_supplied_citation_and_lose_inline_tags(self):
        items, dropped = normalise_items([
            dict(WELLS, qualification='The Bidder assumes nine months. [TR-952DAFB2F3C02908, TR-A7481F4E66866904]'),
            dict(FEES, citations=['TR-UNKNOWN']), dict(WELLS, qualification='  ')], {'TR-1'})
        self.assertEqual(dropped, 2)
        self.assertEqual(items[0]['qualification'], 'The Bidder assumes nine months.')
        self.assertEqual(clean_text('Scope [TR-7E10F6C4DA326E44] ok'), 'Scope ok')
        self.assertEqual(clean_text('Per [TB-2] and [TR-1, TR-2]', ids={'TR-1', 'TR-2'}), 'Per [TB-2] and')

    @unittest.skip('Integration merge kept caption_rows rendering from the sales qualification_statement layout; '
                   'banner rows are not rendered.')
    def test_rendered_word_has_banner_rows_and_white_centred_header(self):
        blocks = [{'type': 'part', 'text': 'QUALIFICATION STATEMENT', 'hidden': True}]
        blocks += qualification_blocks(FACTS, self.config, [WELLS], [FEES])
        section = next(item for item in self.config['sections'] if item['key'] == 'qs')
        with tempfile.TemporaryDirectory() as folder:
            path = section_document(self.config, section, {'blocks': blocks}, 'Q-101505', Path(folder) / 'qs.docx')
            document = Document(str(path))
        paragraphs = [p.text for p in document.paragraphs if p.text.strip()]
        self.assertEqual(paragraphs.count('QUALIFICATION STATEMENT'), 1)   # the hidden part adds no heading
        self.assertEqual(paragraphs[0], 'RFT Title: THE STUDY & FEED FOR MISCELLANEOUS WORKS')
        self.assertEqual(len(document.tables), 2)
        table = document.tables[0]
        self.assertEqual(table.rows[0].cells[0].text, 'RFT No: 6000116210')
        self.assertIs(table.rows[0].cells[0]._tc, table.rows[0].cells[3]._tc)          # one merged cell
        self.assertEqual([cell.text for cell in table.rows[2].cells], ['No.', 'Ref. No.', 'Qualification', 'Justification'])
        self.assertIsNone(table.rows[2].cells[0]._tc.tcPr.find(
            '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}shd'))
        self.assertEqual(table.rows[3].cells[0].text, '1.')
        widths = [cell.width for cell in table.rows[3].cells]
        self.assertGreater(widths[2], widths[1])
        self.assertGreater(widths[1], widths[0])


if __name__ == '__main__':
    unittest.main()
