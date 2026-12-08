"""Client-facing Compliance Matrix: a per-document summary and a short list to confirm with COMPANY."""
from django.test import SimpleTestCase

from proposal_engine import authored
from proposal_engine.authored import compliance_content


def requirement(index, text, source='TB-02/P14460B-30-99-93-0601-STUDY-SOW-Updated.pdf', authority='Tender Bulletin 2'):
    return {'id': f'R{index}', 'requirement_text': text, 'source_file': source, 'page': index,
            'authority': authority}


class ComplianceMatrixTests(SimpleTestCase):
    def setUp(self):
        self.requirements = [
            requirement(1, 'The CONSULTANT shall submit the HAZOP report within 2 weeks of the workshop.'),
            requirement(2, 'The CONSULTANT shall carry out site visits to meet with ADNOC ONSHORE staff for'),
            requirement(3, 'Lead HVAC Engineer shall have a minimum of 12 years of experience.', 'TOR CORE LAB-1.pdf',
                        'Tender Bulletin 1'),
            requirement(4, 'Lead HVAC Engineer shall have a minimum of 12 years of experience in labs.',
                        'TOR CORE LAB-1.pdf', 'Tender Bulletin 1'),
            requirement(5, 'The CONSULTANT shall prepare the FEED deliverables listed in Appendix II.'),
        ]
        self.trace = {'R5': {'execution'}}
        self.labels = {'execution': '2.3 METHOD STATEMENT / EXECUTION'}

    def tables(self):
        blocks = compliance_content(self.requirements, self.trace, self.labels)['blocks']
        return [block for block in blocks if block['type'] == 'table'], blocks

    def test_one_summary_row_per_tender_document(self):
        (summary, _), _ = self.tables()
        self.assertEqual(summary['rows'], [
            ['1', 'Project No.: P14460B', 'Tender Bulletin 2', '3', 'Section 2.3', 'Complied; 2 to be confirmed'],
            ['2', 'TOR CORE LAB-1', 'Tender Bulletin 1', '2', '-', 'To be confirmed'],
        ])

    def test_confirmation_list_prefers_complete_specific_items_once_each(self):
        (_, confirm), _ = self.tables()
        texts = [row[2] for row in confirm['rows']]
        self.assertEqual(texts[0], 'The CONSULTANT shall submit the HAZOP report within 2 weeks of the workshop.')
        self.assertEqual(sum(text.startswith('Lead HVAC Engineer') for text in texts), 1)   # restatement listed once
        self.assertTrue(all(row[3] == 'To be confirmed with COMPANY' for row in confirm['rows']))
        self.assertNotIn('The CONSULTANT shall prepare the FEED deliverables listed in Appendix II.', texts)  # addressed

    def test_list_is_capped_to_keep_the_section_short(self):
        self.requirements = [requirement(i, f'The CONSULTANT shall submit deliverable number {i} for review.')
                             for i in range(1, 200)]
        (summary, confirm), _ = self.tables()
        self.assertEqual(len(confirm['rows']), authored.MAX_CONFIRM_ROWS)
        self.assertLessEqual(len(summary['rows']), authored.MAX_SUMMARY_ROWS)
