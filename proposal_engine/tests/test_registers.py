"""Deliverables Register and unpriced Schedule of Fees (DEC-TP-001, Thomas gap 3).

Run: python -m unittest proposal_engine.tests.test_registers   (from backend/)
"""
import tempfile
import unittest
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from openpyxl import Workbook

from proposal_engine.registers import (deliverable_packages, validate_unpriced, write_deliverables_register,
                                       write_fee_schedule)

BLOCKS = [
    {'type': 'part', 'text': 'SCOPE OF SERVICES'},
    {'type': 'heading', 'level': 2, 'text': 'SCOPE 1: NOT A DELIVERABLE TABLE'},
    {'type': 'part', 'text': 'APPENDIX II – LIST OF DELIVERABLES'},
    {'type': 'heading', 'level': 2, 'text': 'SCOPE 1: FEED FOR FLARE METERING'},
    {'type': 'paragraph', 'text': 'The deliverables are listed below.'},
    {'type': 'table', 'columns': ['Sr. No', 'Deliverable Title', 'Remarks'], 'citations': ['TR-1'],
     'rows': [['A.', 'Process', ''], ['1', 'Process Design Basis', 'IFA'], ['2', 'PFDs', ''],
              ['B.', 'HSE', ''], ['1', 'HAZOP Report', 'Workshop']]},
    {'type': 'heading', 'level': 2, 'text': 'SCOPE 2: PIPE RACK VIBRATION STUDY'},
    {'type': 'table', 'columns': ['Sr. No', 'Deliverable Title', 'Remarks'], 'citations': ['TR-2'],
     'rows': [['A.', 'Piping', ''], ['1', 'Stress Report', '']]},
    {'type': 'part', 'text': 'WORK SCHEDULE'},
]


def shade(cell, fill):
    properties = cell._tc.get_or_add_tcPr()
    shading = OxmlElement('w:shd')
    shading.set(qn('w:fill'), fill)
    properties.append(shading)


def register(path):
    document = Document()
    document.add_paragraph('DELIVERABLES LIST')
    for number, title in ((1, 'OLD PACKAGE ONE'), (2, 'OLD PACKAGE TWO')):
        document.add_paragraph(f'SOW {number}: -P1111{number}- {title}')
        table = document.add_table(rows=3, cols=3)
        for cell, text in zip(table.rows[0].cells, ('Sr. No', 'Deliverable Title', 'Remarks')):
            cell.text = text
            shade(cell, 'FFC000')
        table.rows[1].cells[1].text = 'Old discipline'
        for cell in table.rows[1].cells:
            shade(cell, 'FFC000')
        table.rows[1].cells[1].paragraphs[0].runs[0].bold = True
        table.rows[2].cells[1].text = 'Old deliverable from the previous bid'
    document.save(str(path))


def schedule(path, price='Quoted'):
    document = Document()
    document.add_paragraph('SCHEDULE-2 LUMP SUM COST')
    document.add_paragraph('PACKAGE-1 (OLD FACILITIES)')
    table = document.add_table(rows=4, cols=6)
    for cell, text in zip(table.rows[0].cells, ('ITEM', 'DESCRIPTION', 'QTY', 'UNIT', 'RATE', 'TOTAL / (USD)')):
        cell.text = text
    phase = table.rows[1].cells[0].merge(table.rows[1].cells[5])
    phase.text = 'DEFINE'
    for cell, text in zip(table.rows[2].cells, ('1', 'Old design development', 'Quoted', 'Quoted', price, 'Quoted')):
        cell.text = text
    total = table.rows[3].cells[0].merge(table.rows[3].cells[3])
    total.text = 'TOTAL LUMP SUM PRICE'
    table.rows[3].cells[4].text = 'USD'
    table.rows[3].cells[5].text = 'Quoted'
    document.add_paragraph('Note: the CAP amount is 75,000 USD.')
    document.save(str(path))


class PackagesTests(unittest.TestCase):
    def test_only_appendix_ii_tables_with_groups(self):
        packages = deliverable_packages(BLOCKS)
        self.assertEqual([p['title'] for p in packages],
                         ['SCOPE 1: FEED FOR FLARE METERING', 'SCOPE 2: PIPE RACK VIBRATION STUDY'])
        self.assertEqual([(r['kind'], r['title']) for r in packages[0]['rows']][:2],
                         [('group', 'Process'), ('item', 'Process Design Basis')])
        self.assertEqual(packages[0]['rows'][1]['remarks'], 'IFA')


class RegisterTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_register_uses_the_template_rows_and_drops_previous_bid_content(self):
        source, target = self.dir / 'List of Deliverables.docx', self.dir / 'out.docx'
        register(source)
        findings = write_deliverables_register(source, target, deliverable_packages(BLOCKS))
        self.assertEqual(findings[0][1], 'REGISTER_UPDATED')
        document = Document(str(target))
        headings = [p.text for p in document.paragraphs if p.text.startswith('SOW')]
        self.assertEqual(headings, ['SOW 1: FEED FOR FLARE METERING', 'SOW 2: PIPE RACK VIBRATION STUDY'])
        first = document.tables[0]
        self.assertEqual([row.cells[1].text for row in first.rows],
                         ['Deliverable Title', 'Process', 'Process Design Basis', 'PFDs', 'HSE', 'HAZOP Report'])
        self.assertEqual(first.rows[2].cells[2].text, 'IFA')
        # Group rows keep the template's shading and bold; item rows stay plain.
        group_fill = first.rows[1].cells[0]._tc.tcPr.find(qn('w:shd')).get(qn('w:fill'))
        self.assertEqual(group_fill, 'FFC000')
        self.assertTrue(first.rows[1].cells[1].paragraphs[0].runs[0].bold)
        self.assertIsNone(first.rows[2].cells[0]._tc.tcPr.find(qn('w:shd')) if first.rows[2].cells[0]._tc.tcPr
                          is not None else None)
        text = '\n'.join(cell.text for table in document.tables for row in table.rows for cell in row.cells)
        self.assertNotIn('previous bid', text)
        self.assertNotIn('OLD PACKAGE', '\n'.join(p.text for p in document.paragraphs))

    def test_no_table_is_reported(self):
        source = self.dir / 'Other.docx'
        Document().save(str(source))
        self.assertEqual(write_deliverables_register(source, self.dir / 'out.docx', [])[0][1], 'REGISTER_FORMAT_UNKNOWN')


class FeeScheduleTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_package_tables_follow_the_deliverable_groups_and_stay_unpriced(self):
        source, target = self.dir / 'Pricing Schedule.docx', self.dir / 'out.docx'
        schedule(source)
        findings = write_fee_schedule(source, target, deliverable_packages(BLOCKS))
        self.assertIn('SOF_UPDATED', [code for _, code, _ in findings])
        document = Document(str(target))
        self.assertEqual([p.text for p in document.paragraphs if p.text.startswith('PACKAGE')],
                         ['PACKAGE-1 (FEED FOR FLARE METERING)', 'PACKAGE-2 (PIPE RACK VIBRATION STUDY)'])
        rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
        self.assertEqual(rows[2], ['1', 'Process', 'Quoted', 'Quoted', 'Quoted', 'Quoted'])
        self.assertEqual(rows[3][1], 'HSE')
        self.assertEqual(rows[-1][-1], 'Quoted')
        self.assertNotIn('Old design development', str(rows))
        self.assertEqual([code for severity, code, _ in validate_unpriced(target) if severity == 'ERROR'], [])

    def test_a_price_is_an_error_and_a_tender_amount_in_text_is_a_warning(self):
        priced = self.dir / 'Priced.docx'
        schedule(priced, price='12,500.00')
        findings = validate_unpriced(priced)
        self.assertIn(('ERROR', 'SOF_CONTAINS_PRICING'), [(s, c) for s, c, _ in findings])
        self.assertIn('12,500.00', next(m for s, c, m in findings if c == 'SOF_CONTAINS_PRICING'))
        self.assertIn('SOF_AMOUNT_IN_TEXT', [c for _, c, _ in findings])
        clean = self.dir / 'Clean.docx'
        schedule(clean)
        self.assertNotIn('SOF_CONTAINS_PRICING', [c for _, c, _ in validate_unpriced(clean)])

    def test_spreadsheet_prices_and_formulas(self):
        path = self.dir / 'Schedule.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.append(['Item', 'Description', 'Rate (USD)', 'Total (USD)'])
        sheet.append([1, 'Process', 'Quoted', 'Quoted'])
        sheet.append([2, 'HSE', 250, '=C3*2'])
        book.save(str(path))
        errors = [m for s, c, m in validate_unpriced(path) if c == 'SOF_CONTAINS_PRICING']
        self.assertEqual(len(errors), 2)
        self.assertTrue(any('C3' in m for m in errors) and any('D3' in m for m in errors))


if __name__ == '__main__':
    unittest.main()
