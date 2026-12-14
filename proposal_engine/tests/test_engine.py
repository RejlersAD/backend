"""Engine tests on synthetic bid folders (no Office/LibreOffice required).

Run: python -m unittest proposal_engine.tests.test_engine   (from backend/)
"""
import shutil
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

import yaml
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from proposal_engine.config import load_config
from proposal_engine.docxkit import DocxMerger, build_frontmatter, replace_text
from proposal_engine.extract import extract_facts
from proposal_engine.plan import build_plan
from proposal_engine.readers import docx_body_blocks
from proposal_engine.reference import apply_reference
from proposal_engine.scan import scan
from proposal_engine.validate import validate

ROOT = Path(__file__).resolve().parents[1]


def docx(path, paragraphs=(), table=None, hidden=None, styles=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    for index, text in enumerate(paragraphs):
        style = (styles or {}).get(index)
        document.add_paragraph(text, style=style) if style else document.add_paragraph(text)
    if table:
        grid = document.add_table(rows=len(table), cols=len(table[0]))
        for row, values in zip(grid.rows, table):
            for cell, value in zip(row.cells, values):
                cell.text = value
    if hidden:
        run = document.add_paragraph().add_run(hidden)
        run._r.get_or_add_rPr().append(OxmlElement('w:vanish'))
    document.save(str(path))
    return path


class CurrentBidMasterTests(unittest.TestCase):
    def test_experience_dedup_preserves_changed_project_records(self):
        from proposal_engine.client_content import _same_experience_content

        text = ' '.join(f'Project {number} contains an engineering report for the control system.' for number in range(40))
        self.assertTrue(_same_experience_content(text, text.replace('engineering report', 'engineering\nreport')))
        self.assertTrue(_same_experience_content(text + '\nPage 25 of 25', text + '\nPage 24 of 24'))
        self.assertTrue(_same_experience_content(text + '\n1 (25)', text + '\n1 (24)'))
        self.assertFalse(_same_experience_content(text, text.replace('Project 39', 'Project 600')))

    def test_supporting_template_binds_identity_without_modifying_original(self):
        from proposal_engine.client_content import filter_evidence

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = docx(root / 'company-form.docx', ('{{proposal_number}}', 'Project Name: {{project_name}}',
                                                     'RFT Number: {{rft_number}}', 'Issue: {{issue_date}}'))
            original = path.read_bytes()
            findings = []
            accepted, _, excluded = filter_evidence({'sections': [{'key': 'scope'}]},
                {'quote_ref': 'Q-100001', 'tender_title': 'Pump Replacement', 'rft_number': 'RFT2001',
                 'revision': 18, 'date': '10 December 2026'}, {'scope': [path]},
                {'scope': [{'id': 'form', 'name': path.name}]}, root, findings)
            self.assertFalse(findings or excluded)
            bound = Document(accepted['scope'][0])
            self.assertEqual([p.text for p in bound.paragraphs], ['Q-100001', 'Project Name: Pump Replacement',
                                                                   'RFT Number: RFT2001', 'Issue: 10 December 2026'])
            self.assertEqual(path.read_bytes(), original)

    def test_native_master_controls_client_pdf_and_annex_pagination(self):
        import pymupdf

        from proposal_engine.authored import load_authored_config, render
        from proposal_engine.convert import Converter

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            converter = Converter(root / 'cache', 'libreoffice')
            if not converter.available():
                self.skipTest('LibreOffice required for a real Word-to-PDF render')
            cfg = load_authored_config()
            cfg['rft_driven'] = True
            cfg['sections'] = [*cfg['sections'][:3],
                               {'key': 'scope', 'kind': 'authored', 'number': '1', 'rft': {'source': 'RFT'},
                                'title': 'Project scope'},
                               {'key': 'control', 'kind': 'evidence', 'number': '2', 'rft': {'source': 'RFT'},
                                'title': 'Project controls'}]
            facts = {'quote_ref': 'Q-100001', 'tender_title': 'Pump Replacement', 'rft_number': 'RFT1234',
                     'client': 'Current Client', 'date': '10 December 2026', 'revision': 18,
                     'revision_line': 'REV 18, 10th DECEMBER 2026', 'validity_days': '120'}
            archive = root / 'historical letter.pdf'
            experience = root / 'experience.pdf'
            editable_experience = docx(root / 'Editable experience.docx', ('Native experience record for Q-100003',))
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((72, 72), 'Old submission letter for Q-100002')
                pdf.save(archive)
            with pymupdf.open() as pdf:
                for number in range(2):
                    pdf.new_page().insert_text((72, 72), f'Experience record {number + 1} for Q-100002')
                pdf.save(experience)
            outcome = render(cfg, facts, {'scope': {'blocks': [{'type': 'paragraph', 'text': 'Native methodology.'},
                             {'type': 'table', 'columns': ['Deliverable'], 'rows': [['Current deliverable']]}]}},
                             [], {}, converter, root,
                             attachments={'letter': [archive], 'scope': [experience, editable_experience]},
                             evidence_manifest={'letter': [{'id': 'old-letter', 'name': archive.name,
                                                           'reuse_status': 'pending_approval'}],
                                                'scope': [{'id': 'experience', 'name': experience.name},
                                                          {'id': 'editable-experience', 'name': editable_experience.name}]})
            self.assertEqual(outcome['findings'], [])
            self.assertEqual(outcome['excluded_evidence'], {'old-letter': 'covering_letter_reference'})
            start, end = outcome['evidence_pages']['experience']
            self.assertEqual(end - start, 1)
            with pymupdf.open(outcome['pdf']) as pdf:
                text = '\n'.join(page.get_text() for page in pdf)
                self.assertNotIn('Old submission letter', text)
                self.assertIn('Experience record 2 for Q-100002', pdf[end - 1].get_text())
                self.assertIn('Native methodology.', text)
                self.assertIn('Native experience record for Q-100003', text)
                self.assertNotIn('RADAISEG', text)
                target = next(item[2] for item in pdf.get_toc() if item[1] == '2 Project controls')
                self.assertEqual(target, outcome['evidence_pages']['editable-experience'][1] + 1)
            master = Document(outcome['docx'])
            paragraph = next(p for p in master.paragraphs if p.text == 'Native methodology.')
            paragraph.runs[0].text = 'Edited methodology.'
            table = next(t for t in master.tables if t.cell(0, 0).text == 'Deliverable')
            table.cell(1, 0).text = 'Edited deliverable'
            edited = root / 'edit-check.docx'
            master.save(edited)
            with pymupdf.open(str(converter.to_pdf(edited))) as pdf:
                text = '\n'.join(page.get_text() for page in pdf)
                self.assertIn('Edited methodology.', text)
                self.assertIn('Edited deliverable', text)


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        bid = cls.tmp / '03_Proposal' / '2. Technical Proposal'
        docx(bid / '0_Cover' / 'Cov Page Q-101505.docx',
             ['PROPOSAL', 'Q-101505', 'SUBMITTED TO ADNOC ONSHORE', 'TECHNICAL PROPOSAL REV 0, 08th SEPTEMBER 2025',
              'REFERENCE NUMBER 6000116210'], hidden='Q-100214 GES')
        (bid / '0_Cover' / 'Cov Page Q-101505.pdf').write_bytes(b'%PDF-1.4 stub')
        docx(bid / '0_Cover' / 'Letter T Q1505.docx',
             ['Our ref: Q-101505', 'Our offer is valid for One Hundred and Eighty (180) days from submission.',
              'Yours sincerely,', 'Mr. A Signatory'])
        docx(bid / '1_ QS' / '1.QS (101505).docx', ['RFT Title: THE STUDY & FEED', 'RFT Number: 6000116210'],
             table=[['No.', 'Ref. No.', 'Qualification', 'Justification'], ['1', 'Schedule', 'Separate line item', 'Clarity']])
        res = bid / '2_ Technical bid' / '2.2 Organization and Resources'
        docx(res / "CV's" / '1 Jane Doe.docx', ['CV Jane'])
        docx(res / "CV's" / 'Jane Doe.docx', ['CV Jane'])
        docx(res / "CV's" / '2 John Roe.docx', ['CV John'])
        docx(bid / '2_ Technical bid' / "2.3 Key personnel's" / '4. CVs' / 'Org. Chart Q-101420' / '1 Old.docx', ['old'])
        exe = bid / '2_ Technical bid' / '2.1 Project Execution Strategy'
        exe.mkdir(parents=True)
        (exe / 'Execution Work Flow-Appendix-1.vsd').write_bytes(b'vsd')
        (cls.tmp / '04_Internal' / '4. Costing Sheet').mkdir(parents=True)
        cls.config = load_config()
        cls.inventory = scan([cls.tmp / '03_Proposal', cls.tmp / '04_Internal'], cls.config, 'Q-101505')
        cls.plan, cls.selections = build_plan(cls.config, cls.inventory)
        cls.facts = extract_facts(cls.config, cls.selections, cls.inventory['files'])
        cls.findings = validate(cls.config, cls.inventory, cls.plan, cls.selections, cls.facts, 'Q-101505')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def codes(self, severity=None):
        return {code for level, code, _ in self.findings if severity in (None, level)}

    def test_section_numbering_comes_from_config_not_folders(self):
        labels = [entry['label'] for entry in self.plan]
        self.assertIn('2.3 METHOD STATEMENT / EXECUTION', labels)  # folder is numbered 2.1
        self.assertLess(labels.index('1. QUALIFICATION STATEMENT'), labels.index('2.1 PREVIOUS EXPERIENCE'))

    def test_submitted_documents_prefer_pdf_but_facts_come_from_editable_twin(self):
        cover = next(e for e in self.plan if e['key'] == 'cover')['components'][0]['files'][0]
        self.assertEqual(cover['ext'], 'pdf')
        facts = self.facts['facts']
        self.assertEqual(facts['quote_ref']['value'], 'Q-101505')
        self.assertEqual(facts['rft_number']['value'], '6000116210')
        self.assertEqual(facts['validity_days']['value'], '180')
        self.assertTrue(facts['client']['source'].endswith('Cov Page Q-101505.docx'))

    def test_hidden_legacy_reference_is_an_error(self):
        messages = [m for level, code, m in self.findings if code == 'LEGACY_REFERENCE' and level == 'ERROR']
        self.assertTrue(any('Q-100214' in m and 'Hidden' in m for m in messages), messages)

    def test_foreign_unsupported_duplicate_and_empty_inputs_reported(self):
        self.assertIn('FOREIGN_BID_ARTIFACT', self.codes('WARN'))
        self.assertIn('UNSUPPORTED_FORMAT', self.codes('WARN'))
        self.assertIn('DUPLICATE_FILE', self.codes('WARN'))
        self.assertIn('EXPECTED_INPUT_EMPTY', self.codes('WARN'))

    def test_duplicate_cv_excluded_and_cvs_ordered_by_number(self):
        cvs = next(e for e in self.plan if e['key'] == 'cvs')['components'][0]['files']
        self.assertEqual([row['name'] for row in cvs], ['1 Jane Doe.docx', '2 John Roe.docx'])

    def test_required_section_without_source_is_error(self):
        self.assertIn('SECTION_NO_SOURCE', self.codes('ERROR'))

    def test_qualification_table_has_row_provenance(self):
        rows = self.facts['tables']['qualifications']
        self.assertEqual(rows[0]['value']['Qualification'], 'Separate line item')
        self.assertIn('row 2', rows[0]['location'])


class ReferenceAssemblyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.plan = [{'key': 'toc', 'label': 'TABLE OF CONTENTS', 'title': 'Table of Contents',
                      'toc': False, 'generated': 'toc', 'depth': 1, 'parent': None, 'number': None,
                      'divider': False, 'subdivider': False}]
        self.profile = {
            'sections': [['toc', None, None, 'Table of Contents']],
            'assets': {'toc': ['0_Cover/toc.pdf', sha256(b'component').hexdigest()]},
            'reference_sha256': sha256(b'complete reference').hexdigest(),
            'reference_pages': 1,
            'sequence': [{'section': 'toc', 'component': 'toc', 'asset': 'toc', 'source': [2, 2],
                          'pages': [1, 1], 'frontmatter': True}],
        }
        self.row = {'rel': 'Bid archive/03_Proposal/0_Cover/toc.pdf',
                    'sha256': self.profile['assets']['toc'][1], 'ext': 'pdf'}

    def test_bundled_reference_matches_standard_section_tree_and_page_sequence(self):
        config = load_config()
        manifest = Path(config['_path']).with_name(config['standard']['reference_manifest'])
        profile = yaml.safe_load(manifest.read_text(encoding='utf-8'))
        plan, selections = build_plan(config, {'files': []})
        inventory = {'files': [{'rel': path, 'sha256': digest} for path, digest in profile['assets'].values()]}

        apply_reference(profile, plan, inventory, selections)

        pages = [page for section in plan for component in section['components']
                 for page in range(component['reference_pages'][0], component['reference_pages'][1] + 1)]
        self.assertEqual(pages, list(range(1, profile['reference_pages'] + 1)))

    def test_reference_uses_pinned_page_slice_and_existing_binder(self):
        import pymupdf
        from proposal_engine.binder import build_binder
        from proposal_engine.convert import Converter

        path = self.root / 'toc.pdf'
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((50, 50), 'EXCLUDED')
            pdf.new_page().insert_text((50, 50), 'ARCHIVED TOC')
            pdf.save(path)
        self.row.update(path=path, sha256=sha256(path.read_bytes()).hexdigest())
        self.profile['assets']['toc'][1] = self.row['sha256']
        apply_reference(self.profile, self.plan, {'files': [self.row]}, {})
        output = self.root / 'binder.pdf'
        findings = []
        page_map = build_binder(self.plan, {}, Converter(self.root / 'cache'), self.root, output, findings,
                                archived_frontmatter=True)
        self.assertEqual(findings, [])
        self.assertEqual(page_map[0]['source_page'], 2)
        with pymupdf.open(output) as pdf:
            self.assertEqual(len(pdf), 1)
            self.assertEqual(pdf[0].get_text().strip(), 'ARCHIVED TOC')

    def test_reference_refuses_missing_changed_and_complete_reference_assets(self):
        with self.assertRaisesRegex(ValueError, 'missing, ambiguous or changed'):
            apply_reference(self.profile, self.plan, {'files': []}, {})
        changed = {**self.row, 'sha256': 'changed'}
        with self.assertRaisesRegex(ValueError, 'missing, ambiguous or changed'):
            apply_reference(self.profile, self.plan, {'files': [changed]}, {})
        self.profile['reference_sha256'] = self.row['sha256']
        with self.assertRaisesRegex(ValueError, 'missing, ambiguous or changed'):
            apply_reference(self.profile, self.plan, {'files': [self.row]}, {})

    def test_reference_refuses_numbering_drift(self):
        self.plan[0]['number'] = '1.'
        with self.assertRaisesRegex(ValueError, 'hierarchy or numbering'):
            apply_reference(self.profile, self.plan, {'files': [self.row]}, {})


class DocxKitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_replace_text_across_runs(self):
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run('Proposal Q-10')
        paragraph.add_run('1505 Rev 0')
        self.assertEqual(replace_text(document, 'Q-101505', '{{quote_ref}}'), 1)
        self.assertEqual(paragraph.text, 'Proposal {{quote_ref}} Rev 0')

    def test_frontmatter_has_toc_and_one_block_per_divider(self):
        template = Document()
        template.add_paragraph('TABLE OF CONTENTS')
        template.add_paragraph('1.\tOLD', style='Normal').style = template.styles.add_style('toc 1', 1)
        breaker = template.add_paragraph()
        br = OxmlElement('w:br')
        br.set(qn('w:type'), 'page')
        breaker.add_run()._r.append(br)
        template.add_paragraph('')
        template.add_paragraph('old divider')
        template.save(str(self.tmp / 't.docx'))
        out = build_frontmatter(self.tmp / 't.docx', [('1.', 'QS'), ('2.', 'BID')], ['1. QS', '2. BID'], self.tmp / 'f.docx')
        texts = [p.text for p in Document(str(out)).paragraphs]
        self.assertEqual([t for t in texts if t.startswith(('1.', '2.'))], ['1.\tQS', '2.\tBID', '1. QS', '2. BID'])
        self.assertNotIn('old divider', texts)

    def test_merge_drops_component_toc(self):
        source = docx(self.tmp / 's.docx', ['TABLE OF CONTENTS', '1 DEFINITIONS\t3', 'Body text'])
        document = Document(str(source))
        document.paragraphs[1].style = document.styles.add_style('toc 1', 1)
        document.save(str(source))
        master = Document()
        DocxMerger(master).append(source)
        self.assertEqual([p.text for p in master.paragraphs if p.text], ['Body text'])
        self.assertEqual(docx_body_blocks(source)[-1]['text'], 'Body text')


if __name__ == '__main__':
    unittest.main()
