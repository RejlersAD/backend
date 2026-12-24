"""Proposal quality checks from submitted-bid defects (DEC-TP-002).

Run: python -m unittest proposal_engine.tests.test_quality   (from backend/)
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from docx import Document

from proposal_engine.quality import (blank_numbered_rows, docx_blank_numbered_rows, duration_conflict, duration_days,
                                     folder_blank_row_findings, stated_durations)


class DurationTests(unittest.TestCase):
    def test_durations_are_read_in_days(self):
        self.assertEqual(duration_days('12 months'), 365)
        self.assertEqual(duration_days('193 (one hundred ninety-three) calendar days'), 193)
        self.assertEqual(duration_days('26 weeks'), 182)
        self.assertIsNone(duration_days('as soon as possible'))

    def test_contract_years_are_read(self):
        from decimal import Decimal

        from proposal_engine.quality import duration_months

        # A contract stated in years is twelve contractual months a year, not a converted day count.
        self.assertEqual(duration_months('3 years'), Decimal('36'))
        self.assertEqual(duration_months('2 (two) years'), Decimal('24'))
        self.assertEqual(duration_months('1.5 years'), Decimal('18.0'))
        self.assertEqual(duration_days('2 years'), 730)
        self.assertEqual([days for days, _ in stated_durations(
            [{'type': 'paragraph', 'text': 'The contract duration is 3 years from the award.'}])], [1096])
        self.assertFalse(duration_conflict([(duration_days('3 years'), 'tender'), (1095, 'Planning: 36 months')]))

    def test_only_overall_durations_are_taken_from_drafted_text(self):
        blocks = [
            {'type': 'paragraph', 'text': 'The overall project duration is 12 months from kick-off.'},
            {'type': 'paragraph', 'text': 'The HAZOP workshop takes 5 days.'},   # an activity, not the project
            {'type': 'table', 'columns': ['Activity / milestone', 'Duration or date'],
             'rows': [['Overall completion', '193 days'], ['Phase 1 review', '14 days']]},
        ]
        self.assertEqual([days for days, _ in stated_durations(blocks)], [365, 193])

    def test_the_q101505_mismatch_is_a_conflict_and_rounding_is_not(self):
        self.assertTrue(duration_conflict([(365, 'qualification'), (193, 'method statement')]))
        self.assertFalse(duration_conflict([(183, 'tender: 6 months'), (180, 'Planning: 180 days')]))
        self.assertFalse(duration_conflict([(365, 'only one source')]))


class BlankRowTests(unittest.TestCase):
    def test_a_numbered_row_with_nothing_else_is_blank(self):
        rows = [['Sr. No', 'Qualification'], ['1.', ''], ['2', 'Site access by COMPANY'], ['A.', ''], ['', '']]
        self.assertEqual(blank_numbered_rows(rows), ['1.'])   # "A." is a group letter, not a number

    def test_word_tables_and_only_qualification_documents_of_the_folder(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            document = Document()
            table = document.add_table(rows=2, cols=2)
            table.rows[0].cells[0].text, table.rows[0].cells[1].text = '1.', ''
            table.rows[1].cells[0].text, table.rows[1].cells[1].text = '2.', 'Data by COMPANY'
            (root / 'Assumptions & Exclusions').mkdir()
            document.save(root / 'Assumptions & Exclusions' / 'Qualifications.docx')
            document.save(root / 'Schedule.docx')
            self.assertEqual(docx_blank_numbered_rows(root / 'Schedule.docx'), ['1.'])
            results = [SimpleNamespace(status='updated', path=path, output=path)
                       for path in ('Assumptions & Exclusions/Qualifications.docx', 'Schedule.docx')]
            found = folder_blank_row_findings(results, root)
        self.assertEqual([(severity, code) for severity, code, _ in found], [('ERROR', 'QUALIFICATION_BLANK_ROW')])
        self.assertIn('Qualifications.docx', found[0][2])


if __name__ == '__main__':
    unittest.main()
