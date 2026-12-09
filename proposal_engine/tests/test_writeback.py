"""Drafted sections written back into the Technical Proposal documents (DEC-TP-001).

Run: python -m unittest proposal_engine.tests.test_writeback   (from backend/)
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION
from docx.oxml.ns import qn

from proposal_engine.inplace import FileResult
from proposal_engine.writeback import part_blocks, write_back

TARGETS = [
    {'target': 'QA/QC', 'part': 'QUALITY MANAGEMENT PLAN', 'anchor': '^QUALITY MANAGEMENT PLAN$',
     'file': '(?:QA ?/?QC|Execution Plan)[^/]*\\.docx$'},
    {'target': 'Methodology', 'part': 'ENGINEERING EXECUTION', 'anchor': '^DESIGN GUIDELINES', 'until': '^PROJECT CONTROL$',
     'replace_anchor': True, 'file': 'Execution Plan[^/]*\\.docx$'},
    {'target': 'HSE', 'part': 'HEALTH, SAFETY AND ENVIRONMENT (HSE) PLAN', 'anchor': '^HEALTH, SAFETY',
     'file': 'Execution Plan[^/]*\\.docx$'},
]
SECTIONS = [{'key': 'execution', 'blocks': [
    {'type': 'part', 'text': 'QUALITY MANAGEMENT PLAN'},
    {'type': 'paragraph', 'text': 'Drafted quality plan for this tender.'},
    {'type': 'bullets', 'text': '', 'items': ['ISO 9001 audits', 'Discipline checks']},
    {'type': 'part', 'text': 'ENGINEERING EXECUTION'},
    {'type': 'heading', 'level': 2, 'text': 'Site visits'},
    {'type': 'paragraph', 'text': 'Drafted site visit methodology.'},
    {'type': 'table', 'columns': ['Activity', 'Output'], 'rows': [['Survey', 'Report']]},
    {'type': 'part', 'text': 'HEALTH, SAFETY AND ENVIRONMENT (HSE) PLAN'},
    {'type': 'paragraph', 'text': 'Drafted HSE plan.'},
]}]


def plan(path):
    document = Document()
    document.add_heading('EXECUTION OVERVIEW', 1)
    document.add_paragraph('Previous bid overview text.', style='Normal')
    document.add_heading('DESIGN GUIDELINES', 2)
    document.add_paragraph('Previous bid design guidelines.')
    document.add_heading('SOFTWARE', 2)
    document.add_paragraph('Previous bid software list.')
    document.add_section(WD_SECTION.NEW_PAGE)
    document.add_heading('PROJECT CONTROL', 2)
    document.add_paragraph('Project control text that stays.')
    document.add_heading('QUALITY MANAGEMENT PLAN', 1)
    document.add_paragraph('Previous bid quality text.', style='List Bullet')
    document.add_paragraph('More previous bid quality text.')
    document.add_heading('DOCUMENT AND DATA MANAGEMENT PLAN', 1)
    document.add_paragraph('Document control text that stays.')
    document.save(str(path))


class WriteBackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        plan(self.root / 'Execution Plan (Q-1).docx')
        shutil.copy(self.root / 'Execution Plan (Q-1).docx', self.root / 'Execution Plan (Q-1) red .docx')
        self.results = [FileResult('Execution Plan (Q-1).docx', 'retained', 'Execution Plan (Q-1).docx'),
                        FileResult('Execution Plan (Q-1) red .docx', 'retained', 'Execution Plan (Q-1) red .docx')]

    def texts(self, name='Execution Plan (Q-1).docx'):
        document = Document(str(self.root / name))
        return [(p.style.name, p.text) for p in document.paragraphs if p.text], document

    def test_chapters_are_replaced_in_the_template_styles(self):
        findings = write_back(self.results, self.root, SECTIONS, TARGETS, [r'\bred\b'])
        codes = [code for _, code, _ in findings]
        self.assertEqual(codes.count('SECTION_WRITTEN_BACK'), 2)
        texts, document = self.texts()
        flat = [text for _, text in texts]
        self.assertNotIn('Previous bid quality text.', flat)
        self.assertNotIn('Previous bid design guidelines.', flat)
        self.assertNotIn('Previous bid software list.', flat)
        self.assertIn(('Heading 1', 'QUALITY MANAGEMENT PLAN'), texts)
        self.assertIn('Drafted quality plan for this tender.', flat)
        # Bullets take the template's own list paragraph style; the replaced sub-chapter keeps a heading.
        self.assertIn(('List Bullet', 'ISO 9001 audits'), texts)
        self.assertIn(('Heading 2', 'ENGINEERING EXECUTION'), texts)
        self.assertIn(('Heading 3', 'Site visits'), texts)
        self.assertIn(('Normal', 'Drafted quality plan for this tender.'), texts)
        self.assertEqual(document.tables[-1].rows[1].cells[0].text, 'Survey')
        # Chapters outside the anchors and the section break stay.
        self.assertIn('Project control text that stays.', flat)
        self.assertIn('Document control text that stays.', flat)
        self.assertEqual(len(document.sections), 2)
        order = [text for _, text in texts]
        self.assertLess(order.index('Site visits'), order.index('PROJECT CONTROL'))
        self.assertIsNotNone(document.settings.element.find(qn('w:updateFields')))
        self.assertEqual(self.results[0].status, 'updated')

    def test_writing_back_again_replaces_the_previous_write_back(self):
        # Found in the Q-102135 runs: the second update must find the chapters the first one wrote.
        write_back(self.results, self.root, SECTIONS, TARGETS, [r'\bred\b'])
        second = [dict(section, blocks=[dict(b, text=b['text'].replace('Drafted', 'Redrafted')) if b.get('text') else b
                                        for b in section['blocks']]) for section in SECTIONS]
        findings = write_back(self.results, self.root, second, TARGETS, [r'\bred\b'])
        self.assertEqual([c for _, c, _ in findings].count('SECTION_WRITTEN_BACK'), 2)
        texts, _ = self.texts()
        flat = [text for _, text in texts]
        self.assertIn('Redrafted site visit methodology.', flat)
        self.assertNotIn('Drafted site visit methodology.', flat)
        self.assertEqual(flat.count('ENGINEERING EXECUTION'), 1)
        self.assertIn('Project control text that stays.', flat)

    def test_missing_anchor_and_missing_draft_are_reported_and_nothing_is_written_elsewhere(self):
        findings = write_back(self.results, self.root, SECTIONS, TARGETS, [r'\bred\b'])
        anchor = next(m for s, c, m in findings if c == 'TEMPLATE_ANCHOR_MISSING')
        self.assertIn('HSE', anchor)
        self.assertEqual(next(s for s, c, m in findings if c == 'TEMPLATE_ANCHOR_MISSING'), 'ERROR')
        texts, _ = self.texts()
        self.assertFalse(any('HEALTH' in text for _, text in texts))
        no_draft = write_back(self.results, self.root, [], TARGETS[:1])
        self.assertEqual([c for _, c, _ in no_draft], ['SOURCE_CONTENT_MISSING'])

    def test_variant_copies_are_not_updated_but_reported(self):
        findings = write_back(self.results, self.root, SECTIONS, TARGETS, [r'\bred\b'])
        self.assertEqual([m for _, c, m in findings if c == 'TEMPLATE_VARIANT_STALE'][0].split(':')[0],
                         'Execution Plan (Q-1) red .docx')
        texts, _ = self.texts('Execution Plan (Q-1) red .docx')
        self.assertIn('Previous bid quality text.', [text for _, text in texts])

    def test_part_blocks_and_sub_headings(self):
        self.assertEqual(len(part_blocks(SECTIONS, 'QUALITY MANAGEMENT PLAN')), 2)
        self.assertEqual([b['text'] for b in part_blocks(SECTIONS, 'ENGINEERING EXECUTION', 'site visits')
                          if b.get('text')], ['Drafted site visit methodology.'])
        self.assertIsNone(part_blocks(SECTIONS, 'NOT DRAFTED'))


if __name__ == '__main__':
    unittest.main()
