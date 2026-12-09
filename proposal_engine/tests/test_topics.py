"""Thomas's Technical Proposal folder layout built from a past bid's folder (DEC-TP-001).

Run: python -m unittest proposal_engine.tests.test_topics   (from backend/)
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from docx import Document

from proposal_engine.config import load_config
from proposal_engine.topics import restructure


def execution_plan(path):
    document = Document()
    document.add_paragraph('TABLE OF CONTENTS')
    for heading, text in (('INTRODUCTION', 'Old introduction.'), ('OBJECTIVE', 'Old objective.'),
                          ('SCOPE OF SERVICES', 'Old scope.'), ('PROJECT SUCCESS FACTORS', 'Old factors.')):
        document.add_heading(heading, 1)
        document.add_paragraph(text)
    document.add_heading('EXECUTION OVERVIEW', 1)
    document.add_paragraph('Old overview.')
    document.add_heading('DESIGN GUIDELINES', 2)
    document.add_paragraph('Old guidelines.')
    document.add_heading('PROJECT CONTROL', 2)
    document.add_paragraph('Old control.')
    for heading in ('COMMUNICATION & MANAGEMENT PLAN', 'QUALITY MANAGEMENT PLAN',
                    'HEALTH, SAFETY AND ENVIRONMENT (HSE) PLAN', 'DOCUMENT AND DATA MANAGEMENT PLAN'):
        document.add_heading(heading, 1)
        document.add_paragraph(f'Old {heading.lower()} text.')
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))


class RestructureTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        source = self.dir / 'source'
        execution_plan(source / '2_ Technical bid/2.1 Project Execution Strategy/Execution Plan (Q-101505).docx')
        shutil.copy(source / '2_ Technical bid/2.1 Project Execution Strategy/Execution Plan (Q-101505).docx',
                    source / '2_ Technical bid/2.1 Project Execution Strategy/Execution Plan (Q-101505) red .docx')
        (source / '2_ Technical bid/2.1 Project Execution Strategy/EXECUT~1.DOC.pdf').write_bytes(b'%PDF')
        for name in ('2_ Technical bid/2.2 Organization and Resources/Org. Chart Q-101505.docx',
                     '2_ Technical bid/2.1 Project Execution Strategy/List of Deliverables.docx',
                     '0_Cover/Letter T Q1505.docx', '1_QS/CV J Smith.docx', 'Misc/Notes.docx'):
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            Document().save(str(source / name))
        config = load_config()
        self.layout = config['thomas_layout']
        self.created, self.findings = restructure(
            source, self.dir / 'out', self.layout,
            excluded=[item['match'] for item in config['reference_only']] + self.layout['drop'],
            variant_markers=config['variant_markers'])
        self.out = self.dir / 'out'

    def headings(self, name):
        return [p.text for p in Document(str(self.out / name)).paragraphs if p.style.name.startswith('Heading')]

    def test_one_document_per_topic_with_only_its_chapters(self):
        names = {item['name'] for item in self.created}
        self.assertEqual(names, {
            'Cover Letter/Cover Letter.docx', 'Understanding of Scope/Understanding of Scope.docx',
            'Methodology & Approach/Methodology & Approach.docx', 'Project Execution Plan/Project Execution Plan.docx',
            'Deliverables/Deliverables.docx'})
        self.assertEqual(self.headings('Understanding of Scope/Understanding of Scope.docx'),
                         ['INTRODUCTION', 'OBJECTIVE', 'SCOPE OF SERVICES'])
        self.assertEqual(self.headings('Methodology & Approach/Methodology & Approach.docx'), ['DESIGN GUIDELINES'])
        self.assertEqual(self.headings('Project Execution Plan/Project Execution Plan.docx'),
                         ['PROJECT SUCCESS FACTORS', 'EXECUTION OVERVIEW', 'PROJECT CONTROL', 'COMMUNICATION & MANAGEMENT PLAN',
                          'QUALITY MANAGEMENT PLAN', 'HEALTH, SAFETY AND ENVIRONMENT (HSE) PLAN',
                          'DOCUMENT AND DATA MANAGEMENT PLAN'])
        texts = [p.text for p in Document(str(self.out / 'Project Execution Plan/Project Execution Plan.docx')).paragraphs]
        self.assertNotIn('TABLE OF CONTENTS', texts)
        self.assertNotIn('Old guidelines.', texts)
        self.assertIn('Old health, safety and environment (hse) plan text.', texts)

    def test_other_files_are_filed_by_topic_and_sources_variants_and_old_pdfs_are_not(self):
        files = sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob('*') if p.is_file())
        self.assertIn('Key Personnel & CVs/1_QS/CV J Smith.docx', files)
        self.assertIn('Appendices/Misc/Notes.docx', files)
        # The past bid's org chart is kept for reference in its folder; no document is generated there.
        self.assertIn('Project Organization Chart/2_ Technical bid/2.2 Organization and Resources/Org. Chart Q-101505.docx',
                      files)
        self.assertFalse(any('Execution Plan (' in f or 'EXECUT~1' in f or 'Letter T' in f
                             or 'List of Deliverables' in f for f in files), files)
        # Topics the past bid has no document for are warnings (the service builds them from the template).
        self.assertTrue(self.findings)
        self.assertEqual({severity for severity, _, _ in self.findings}, {'WARN'})

    def test_missing_topics_are_built_by_the_fallback(self):
        built = []

        def fallback(name, target):
            built.append(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            Document().save(str(target))
            return True

        out = self.dir / 'out2'
        created, findings = restructure(self.dir / 'source', out, self.layout, fallback=fallback)
        self.assertIn('Appendices/SoF.docx', built)
        self.assertTrue((out / 'Appendices/SoF.docx').exists())
        self.assertIn('TOPIC_FROM_TEMPLATE', {code for _, code, _ in findings})


class TemplateFolderTests(unittest.TestCase):
    def test_the_rejlers_template_folder_follows_the_department_structure(self):
        from proposal_engine.authored import load_authored_config
        from proposal_engine.topics import default_folder

        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        names = default_folder(root, load_authored_config(None), 'Q-102137', {'tender_title': 'Study'})
        # Only the topics the proposal drafts get a generated document.
        self.assertEqual(names, [
            'Cover Letter/Cover Letter.docx', 'Understanding of Scope/Understanding of Scope.docx',
            'Methodology & Approach/Methodology & Approach.docx', 'Project Execution Plan/Project Execution Plan.docx',
            'Deliverables/Deliverables.docx', 'Project Schedule/Project Schedule.docx', 'Appendices/Appendices.docx',
            'Appendices/SoF.docx'])
        letter = [p.text for p in Document(str(root / 'Cover Letter/Cover Letter.docx')).paragraphs]
        self.assertTrue(any('Study' in line for line in letter), letter)


if __name__ == '__main__':
    unittest.main()
