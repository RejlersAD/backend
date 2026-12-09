"""In-place update of the Technical Proposal folder (DEC-TP-001, Thomas gap 2).

Run: python -m unittest proposal_engine.tests.test_inplace   (from backend/)
"""
import tempfile
import unittest
import zipfile
from pathlib import Path

from docx import Document
from docx.shared import Pt
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from proposal_engine.inplace import W, identification_rules, renamed, update_folder, update_package

OLD = {'quote_ref': 'Q-101505', 'rft_number': '6000116210', 'rft_title': 'THE STUDY & FEED FOR MISCELLANEOUS WORKS'}
NEW = {'quote_ref': 'Q-102999', 'rft_number': '6000222333', 'rft_title': 'Flare Metering Study'}


def letter(path):
    document = Document()
    paragraph = document.add_paragraph()
    # The reference split across runs with different formatting, as Word saves it.
    first = paragraph.add_run('Our Ref. No. Q-10')
    first.bold = True
    first.font.size = Pt(11)
    paragraph.add_run('1505 Rev. 0').italic = True
    document.add_paragraph('Subject: THE STUDY & FEED FOR MISCELLANEOUS WORKS')
    document.add_paragraph('Your Ref.: RFT Number: 6000116210 for the study.')
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = 'Proposal'
    table.cell(0, 1).text = 'Q-101505 Technical Proposal'
    document.sections[0].header.paragraphs[0].text = 'Q-101505 Rev. 0'
    document.add_paragraph('Company standard text that is not bid specific.')
    document.save(str(path))


def runs_of(path):
    with zipfile.ZipFile(path) as archive:
        root = etree.fromstring(archive.read('word/document.xml'))
    return root


class RulesTests(unittest.TestCase):
    def test_short_forms_of_the_quote_reference(self):
        rules = identification_rules(OLD, NEW)
        self.assertEqual(renamed('Letter T Q1505.docx', rules), 'Letter T Q2999.docx')
        self.assertEqual(renamed('1.QS (101505).docx', rules), '1.QS (102999).docx')
        self.assertEqual(renamed('Cov Page Q-101505.docx', rules), 'Cov Page Q-102999.docx')
        self.assertEqual(renamed('Subcon.docx', rules), 'Subcon.docx')

    def test_same_tender_keeps_the_title_and_unknown_values_are_not_replaced(self):
        rules = identification_rules(OLD, {'quote_ref': 'Q-102134', 'rft_number': '6000116210',
                                           'rft_title': 'C & F The Study & Feed For Miscellaneous Works'})
        self.assertEqual({rule.field for rule in rules}, {'quote_ref'})
        self.assertEqual(identification_rules(OLD, {}), [])

    def test_shorter_or_prefixed_forms_of_the_same_name_are_not_replaced(self):
        # Found in the Q-102135 run: 'ADNOC ONSHORE' must not become 'ADNOC', and a title that
        # gains a prefix must not be rewritten into 'C & F C & F ...'.
        rules = identification_rules({**OLD, 'client': 'ADNOC ONSHORE'},
                                     {'quote_ref': 'Q-102135', 'rft_number': '6000999999', 'client': 'ADNOC',
                                      'rft_title': 'C & F The Study & Feed For Miscellaneous Works'})
        self.assertEqual({rule.field for rule in rules}, {'quote_ref', 'rft_number'})


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_text_is_replaced_and_formatting_kept(self):
        source, target = self.dir / 'Letter.docx', self.dir / 'out' / 'Letter.docx'
        letter(source)
        changes, remaining = update_package(source, target, identification_rules(OLD, NEW),
                                            [('quote_ref', __import__('re').compile(r'101505'))])
        document = Document(str(target))
        texts = [p.text for p in document.paragraphs]
        self.assertEqual(texts[0], 'Our Ref. No. Q-102999 Rev. 0')
        self.assertEqual(texts[1], 'Subject: FLARE METERING STUDY')     # case of the template kept
        self.assertEqual(texts[2], 'Your Ref.: RFT Number: 6000222333 for the study.')
        self.assertEqual(texts[3], 'Company standard text that is not bid specific.')
        self.assertEqual(document.tables[0].cell(0, 1).text, 'Q-102999 Technical Proposal')
        self.assertEqual(document.sections[0].header.paragraphs[0].text, 'Q-102999 Rev. 0')
        # The new reference takes the formatting of the run where the old one began.
        runs = document.paragraphs[0].runs
        self.assertEqual(runs[0].text, 'Our Ref. No. Q-102999')
        self.assertTrue(runs[0].bold)
        self.assertEqual(runs[0].font.size, Pt(11))
        self.assertEqual(runs[1].text, ' Rev. 0')
        self.assertTrue(runs[1].italic)
        self.assertEqual(remaining, [])
        self.assertEqual({c['field'] for c in changes}, {'quote_ref', 'rft_title', 'rft_number'})

    def test_only_text_nodes_change(self):
        source, target = self.dir / 'Letter.docx', self.dir / 'out' / 'Letter.docx'
        letter(source)
        update_package(source, target, identification_rules(OLD, NEW))
        with zipfile.ZipFile(source) as a, zipfile.ZipFile(target) as b:
            self.assertEqual(a.namelist(), b.namelist())
            for name in a.namelist():
                if name not in ('word/document.xml', 'word/header1.xml'):
                    self.assertEqual(a.read(name), b.read(name), name)
            for name in ('word/document.xml', 'word/header1.xml'):
                trees = [etree.fromstring(z.read(name)) for z in (a, b)]
                for tree in trees:
                    for node in tree.iter(f'{{{W}}}t'):
                        node.text = ''
                        node.attrib.pop('{http://www.w3.org/XML/1998/namespace}space', None)
                self.assertEqual(*[etree.tostring(t, method='c14n') for t in trees])

    def test_text_box_paragraphs(self):
        source, target = self.dir / 'Cover.docx', self.dir / 'out' / 'Cover.docx'
        letter(source)
        with zipfile.ZipFile(source) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        xml = parts['word/document.xml'].decode()
        box = (f'<w:p xmlns:w="{W}"><w:r><w:pict><w:txbxContent><w:p><w:r><w:t>COVER Q-101505</w:t></w:r></w:p>'
               f'</w:txbxContent></w:pict></w:r></w:p>')
        xml = xml.replace('<w:sectPr', box.replace(f' xmlns:w="{W}"', '') + '<w:sectPr', 1)
        parts['word/document.xml'] = xml.encode()
        with zipfile.ZipFile(source, 'w') as archive:
            for name, data in parts.items():
                archive.writestr(name, data)
        changes, _ = update_package(source, target, identification_rules(OLD, NEW))
        self.assertIn('COVER Q-102999', [node.text for node in runs_of(target).iter(f'{{{W}}}t')])
        # Body (split runs), table, text box and header: each replaced once, none twice.
        self.assertEqual(sum(1 for c in changes if c['field'] == 'quote_ref'), 4)

    def test_spreadsheet_shared_strings_keep_styles(self):
        source, target = self.dir / 'Schedule.xlsx', self.dir / 'out' / 'Schedule.xlsx'
        book = Workbook()
        sheet = book.active
        sheet['A1'] = 'Q-101505 Unpriced Schedule of Fees'
        sheet['A1'].font = Font(bold=True)
        sheet['B2'] = '=1+1'
        book.save(str(source))
        update_package(source, target, identification_rules(OLD, NEW))
        result = load_workbook(str(target)).active
        self.assertEqual(result['A1'].value, 'Q-102999 Unpriced Schedule of Fees')
        self.assertTrue(result['A1'].font.bold)
        self.assertEqual(result['B2'].value, '=1+1')


class FolderTests(unittest.TestCase):
    def test_statuses_and_the_source_folder_is_untouched(self):
        root = Path(tempfile.mkdtemp()) / '2. Technical Proposal'
        (root / '0_Cover').mkdir(parents=True)
        (root / '3_BV').mkdir()
        letter(root / '0_Cover' / 'Letter T Q1505.docx')
        (root / '0_Cover' / 'Letter T Q1505.pdf').write_bytes(b'%PDF-1.4')
        Document().save(str(root / '0_Cover' / 'TOC_Rejlers.docx'))
        (root / '3_BV' / 'BV.docx').write_bytes((root / '0_Cover' / 'TOC_Rejlers.docx').read_bytes())
        (root / 'Q-101505 Technical Proposal Rev 0.pdf').write_bytes(b'%PDF-1.4')
        before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
        out = root.parent / 'out'
        results = {r.path: r for r in update_folder(root, out, OLD, NEW, not_applicable=[r'^3_BV/'],
                                                     excluded=[r'Technical Proposal Rev \d+\.pdf$'])}
        self.assertEqual(results['0_Cover/Letter T Q1505.docx'].status, 'updated')
        self.assertEqual(results['0_Cover/Letter T Q1505.docx'].output, '0_Cover/Letter T Q2999.docx')
        self.assertEqual(results['0_Cover/Letter T Q1505.pdf'].status, 'stale_twin')
        self.assertEqual(results['0_Cover/TOC_Rejlers.docx'].status, 'retained')
        self.assertEqual(results['3_BV/BV.docx'].status, 'not_applicable')
        self.assertEqual(results['Q-101505 Technical Proposal Rev 0.pdf'].status, 'excluded')
        self.assertTrue((out / '0_Cover' / 'Letter T Q2999.docx').exists())
        self.assertEqual(before, {p: p.read_bytes() for p in root.rglob('*') if p.is_file()})
        with self.assertRaises(ValueError):
            update_folder(root, root / 'out', OLD, NEW)


if __name__ == '__main__':
    unittest.main()
