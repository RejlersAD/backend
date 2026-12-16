"""Submission layout, approved reference text and the reference comparison (user, 15 Dec 2026).

Synthetic, client-neutral documents only: a reference in the submission layout (cover section,
covering letter, contents frame, a divider frame before every item) is split into per-section
approved text, written back through the rich-block writer, composed into the Rejlers submission
layout and compared with the reference. The comparison must report missing and extra text, table
cells, "Upload the ..." pages and "[Insert ...]" fields that differ.

Run: python -m unittest proposal_engine.tests.test_submission_reference   (from backend/)
"""
import copy
import hashlib
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

import pymupdf
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT

from proposal_engine.authored import TemplateChanged, load_authored_config
from proposal_engine.convert import Converter
from proposal_engine.reference_compare import check_page, compare_documents
from proposal_engine.reference_import import ReferenceImportError, split_reference
from proposal_engine.rich_blocks import (RichBlockError, block_elements, element_blocks, plain_to_rich,
                                         validate_block, w)
from proposal_engine.submission_document import (anchor_pages, compose, layout_path, tokens, upload_page,
                                                 verify_layout)

FACTS = {'quote_ref': 'Q-100001', 'tender_title': 'Provision of Design and Drafting Services',
         'client': 'Example Client', 'date': '15 December 2026', 'tender_reference': 'RFQ-0001'}
SECTIONS = [
    {'key': 'letter', 'kind': 'letter', 'number': '', 'title': 'Covering Letter'},
    {'key': 'f1', 'kind': 'evidence', 'number': '', 'title': 'Signed Front Form'},
    {'key': 's1', 'kind': 'authored', 'number': '1', 'title': 'Company Profile'},
    {'key': 's2', 'kind': 'authored', 'number': '2', 'title': 'Execution'},
    {'key': 's2a', 'kind': 'authored', 'number': '2.a', 'title': 'Master schedule', 'parent': 's2'},
    {'key': 's2b', 'kind': 'authored', 'number': '2.b', 'title': 'Assumptions', 'parent': 's2'},
    {'key': 's3', 'kind': 'hse', 'number': '3', 'title': 'HSE'},
    {'key': 's3f1', 'kind': 'hse', 'number': '3.f1', 'title': 'HSE Policy', 'parent': 's3', 'hse_folder': [1, 'Policy']},
]
ITEMS = [
    ('Signed Front Form', [('p', 'Upload the Signed Front Form')]),
    ('1 Company Profile', [('p', 'The company provides engineering services.'),
                           ('table', [['Year', 'Project'], ['2024', 'Plant A']]),
                           ('p', '[Insert CEO signature]')]),
    ('2 Execution', [('p', 'Execution introduction.'), ('h', 'Master schedule'), ('p', 'Schedule text.')]),
    ('3 HSE', [('p', 'HSE folder index.'), ('h', 'Folder 1: HSE Policy'), ('p', 'Upload the HSE Policy')]),
]


def _image(folder):
    path = Path(folder) / 'dot.png'
    if not path.exists():
        pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 4), False).save(str(path))
    return str(path)


def _frame(document, title, image):
    table = document.add_table(rows=2, cols=1)
    picture = table.cell(0, 0).paragraphs[0]
    picture.add_run().add_picture(image)
    picture.add_run().add_picture(image)
    table.cell(1, 0).paragraphs[0].text = title


def build_reference(path, items, folder):
    """A document in the submission layout: cover, letter, contents frame, divider + content per item."""
    image = _image(folder)
    document = Document()
    document.add_paragraph('Cover page')
    document.add_section()
    document.add_paragraph('Dear Sir,')
    document.add_paragraph('Yours faithfully')
    _frame(document, 'TABLE OF CONTENTS', image)
    for title, content in items:
        _frame(document, title, image)
        for kind, value in content:
            if kind == 'table':
                table = document.add_table(rows=len(value), cols=len(value[0]))
                for r, row in enumerate(value):
                    for c, text in enumerate(row):
                        table.cell(r, c).paragraphs[0].text = text
            else:
                document.add_paragraph(value, style='Heading 2' if kind == 'h' else None)
    document.save(path)
    return path


def _texts(blocks):
    return [b.get('text') for b in blocks if b['type'] != 'table']


class ReferenceImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.path = build_reference(Path(cls.folder.name) / 'reference.docx', ITEMS, cls.folder.name)
        cls.result, cls.report = split_reference(cls.path, SECTIONS)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_letter_is_the_text_between_the_cover_and_the_contents(self):
        self.assertEqual(_texts(self.result['letter']['blocks']), ['Dear Sir,', 'Yours faithfully'])
        self.assertIsNone(self.result['letter']['divider'])

    def test_dividers_match_by_number_or_title(self):
        how = {key: way for key, way, _ in self.report}
        self.assertEqual(how['f1'], 'title')
        self.assertEqual(how['s1'], 'number')
        self.assertEqual(self.result['s1']['divider'], '1 Company Profile')

    def test_upload_lines_become_upload_blocks(self):
        block = self.result['f1']['blocks'][0]
        self.assertEqual((block['type'], block['title']), ('upload', 'Signed Front Form'))

    def test_tables_keep_cells_and_projection(self):
        table = next(b for b in self.result['s1']['blocks'] if b['type'] == 'table')
        self.assertEqual(table['columns'], ['Year', 'Project'])
        self.assertEqual(table['rows'], [['2024', 'Plant A']])

    def test_sub_items_split_at_their_heading_and_folder(self):
        self.assertEqual(_texts(self.result['s2']['blocks']), ['Execution introduction.'])
        self.assertEqual(_texts(self.result['s2a']['blocks']), ['Master schedule', 'Schedule text.'])
        self.assertIsNone(self.result['s2a']['divider'])
        self.assertEqual(self.result['s2b'], {'blocks': [], 'divider': None})   # printed inside its parent
        self.assertEqual(self.result['s3f1']['blocks'][-1]['type'], 'upload')

    def test_unknown_divider_is_refused(self):
        path = build_reference(Path(self.folder.name) / 'unknown.docx', ITEMS + [('9 Unknown item', [])],
                               self.folder.name)
        with self.assertRaises(ReferenceImportError):
            split_reference(path, SECTIONS)


class RichBlockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        path = build_reference(Path(cls.folder.name) / 'reference.docx', ITEMS, cls.folder.name)
        cls.blocks = split_reference(path, SECTIONS)[0]['s1']['blocks']

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_write_and_read_back_is_lossless(self):
        self.assertEqual(element_blocks(block_elements(self.blocks)), self.blocks)

    def test_validation_keeps_stored_blocks_unchanged(self):
        self.assertEqual([validate_block(copy.deepcopy(b)) for b in self.blocks], self.blocks)

    def test_edited_paragraph_text_keeps_the_first_run_look(self):
        bold = '<w:rPr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:b/></w:rPr>'
        block = {'type': 'paragraph', 'text': 'Ab', 'rich': {'ppr': None, 'runs': [{'t': 'A', 'rpr': bold},
                                                                                   {'t': 'b', 'rpr': None}]}}
        checked = validate_block({**block, 'text': 'Edited'})
        self.assertEqual(checked['rich']['runs'], [{'t': 'Edited', 'rpr': bold}])

    def test_edited_table_cell_is_written(self):
        table = copy.deepcopy(next(b for b in self.blocks if b['type'] == 'table'))
        table['rows'] = [['2024', 'Plant B']]
        checked = validate_block(table)
        self.assertEqual(checked['rows'], [['2024', 'Plant B']])
        written = block_elements([checked])[0]
        self.assertIn('Plant B', ''.join(t.text or '' for t in written.iter(w('t'))))

    def test_foreign_or_malformed_formatting_is_refused(self):
        base = {'type': 'paragraph', 'text': 'x', 'rich': {'ppr': None, 'runs': [{'t': 'x', 'rpr': None}]}}
        bad = [
            {**base, 'rich': {**base['rich'], 'ppr': '<w:pPr xmlns:w="urn:other"/>'}},
            {**base, 'rich': {**base['rich'], 'ppr': '<w:pPr><x:y xmlns:x="urn:x"/></w:pPr>'}},
            {**base, 'rich': {**base['rich'], 'ppr': '<w:pPr'}},
            {**base, 'rich': {'ppr': None, 'runs': [{'t': 'x', 'rpr': None, 'script': 1}]}},
            {**base, 'rich': {**base['rich'], 'extra': 1}},
            {'type': 'image', 'rich': {}},
        ]
        for block in bad:
            with self.subTest(block=block), self.assertRaises(RichBlockError):
                validate_block(block)

    def test_plain_drafted_blocks_print_in_layout_styles(self):
        rich = plain_to_rich([{'type': 'heading', 'text': 'Scope', 'level': 2},
                              {'type': 'bullets', 'items': ['One']},
                              {'type': 'table', 'columns': ['A'], 'rows': [['1']]}])
        self.assertIn('Heading2', rich[0]['rich']['ppr'])
        self.assertIn('ListBullet', rich[1]['rich']['ppr'])
        self.assertEqual((rich[2]['columns'], rich[2]['rows']), (['A'], [['1']]))


class ReferenceCompareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        folder = Path(cls.folder.name)
        cls.reference = build_reference(folder / 'reference.docx', ITEMS, cls.folder.name)
        changed = copy.deepcopy(ITEMS)
        changed[1] = ('1 Company Profile', [('p', 'The company provides engineering services.'),
                                            ('table', [['Year', 'Project'], ['2024', 'Plant B']]),
                                            ('p', 'Extra sentence.')])
        changed[3] = ('3 HSE', [('p', 'HSE folder index.'), ('h', 'Folder 1: HSE Policy')])
        cls.generated = build_reference(folder / 'generated.docx', changed, cls.folder.name)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_identical_documents_match(self):
        report = compare_documents(self.reference, self.reference)
        self.assertTrue(all(item['status'] == 'match' for item in report['items']), report['items'])
        self.assertEqual(report['summary']['ceo_signatures'], report['summary']['reference_ceo_signatures'])

    def test_differences_are_reported_per_item(self):
        report = compare_documents(self.generated, self.reference)
        items = {item['title']: item for item in report['items']}
        self.assertEqual(items['Signed Front Form']['status'], 'match')
        profile = items['1 Company Profile']
        self.assertEqual(profile['status'], 'differs')
        self.assertIn('[Insert CEO signature]', profile['missing_text'])
        self.assertIn('Extra sentence.', profile['extra_text'])
        self.assertEqual(profile['inserts_missing'], ['[Insert CEO signature]'])
        self.assertEqual(profile['tables'], ['table 1 row 2: cell(s) [2] differ'])
        self.assertEqual(items['3 HSE']['uploads_missing'], ['HSE Policy'])
        summary = report['summary']
        self.assertEqual((summary['ceo_signatures'], summary['reference_ceo_signatures']), (0, 1))
        self.assertEqual((summary['distinct_uploads'], summary['reference_distinct_uploads']), (1, 2))
        self.assertTrue(summary['order_matches'])

    def test_missing_item_is_reported(self):
        folder = Path(self.folder.name)
        short = build_reference(folder / 'short.docx', ITEMS[:-1], self.folder.name)
        report = compare_documents(short, self.reference)
        self.assertIn({'title': '3 HSE', 'status': 'missing item'}, report['items'])


class SubmissionLayoutTests(unittest.TestCase):
    """The Rejlers submission layout template: approved digest, no tender data, header, footer,
    contents and dividers, composed from rich blocks."""

    @classmethod
    def setUpClass(cls):
        cls.config = load_authored_config()
        cls.layout = layout_path(cls.config)
        cls.folder = tempfile.TemporaryDirectory()
        cls.work = Path(cls.folder.name)
        heading_and_upload = upload_page(cls.layout, 'F1 Signed Front Form', 'Signed Front Form')
        cls.entries = [
            {'key': 'letter', 'kind': 'letter', 'divider': None,
             'blocks': plain_to_rich([{'type': 'paragraph', 'text': 'Dear Sir,'}])},
            {'key': 'contents', 'kind': 'contents',
             'rows': [('', 'Covering Letter', '2'), ('F1', 'Signed Front Form', '4'), ('1', 'Company Profile', '6')]},
            {'key': 'f1', 'kind': 'section', 'divider': 'F1 Signed Front Form', 'blocks': heading_and_upload},
            {'key': 's1', 'kind': 'section', 'divider': '1 Company Profile',
             'blocks': plain_to_rich([{'type': 'paragraph', 'text': 'Company profile text.'},
                                      {'type': 'table', 'columns': ['Year', 'Project'], 'rows': [['2024', 'Plant A']]}])},
        ]
        cls.values = tokens(cls.config, FACTS, 'Draft')

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_layout_digest_is_guarded(self):
        verify_layout(self.config)
        changed = {**self.config, 'templates': {**self.config['templates'], 'approved_sha256': {
            **self.config['templates']['approved_sha256'], 'submission_layout': '0' * 64}}}
        with self.assertRaises(TemplateChanged):
            verify_layout(changed)
        self.assertEqual(hashlib.sha256(self.layout.read_bytes()).hexdigest(),
                         self.config['templates']['approved_sha256']['submission_layout'])

    def test_layout_holds_tokens_not_tender_data(self):
        with zipfile.ZipFile(self.layout) as package:
            xml = ' '.join(package.read(name).decode('utf-8', 'ignore') for name in package.namelist()
                           if name.endswith('.xml'))
        text = ' '.join(re.findall(r'<w:t(?:\s[^>]*)?>([^<]*)</w:t>', xml))
        for token in ('{{quote_ref}}', '{{tender_title_upper}}', '{{prototype:contents}}', '{{prototype:divider}}',
                      '{{prototype:upload}}', '{{divider_title}}', '{{toc_title}}'):
            self.assertIn(token, xml)
        self.assertIsNone(re.search(r'\bQ-\d{6}\b', text), 'a quote number in the layout template')
        self.assertIsNone(re.search(r'\b[A-Z]\d{2}-\d{2}-\d{3}\b', text), 'a tender number in the layout template')

    def test_compose_fills_header_footer_contents_and_dividers(self):
        out = self.work / 'composed.docx'
        compose(self.layout, self.values, self.entries, out)
        document = Document(out)
        parts = [document.element] + [rel.target_part.element for rel in document.part.rels.values()
                                      if rel.reltype in (RT.HEADER, RT.FOOTER)]
        for part in parts:
            self.assertNotIn('{{', ''.join(t.text or '' for t in part.iter(w('t'))))
        headers = ' '.join(''.join(t.text or '' for t in rel.target_part.element.iter(w('t')))
                           for rel in document.part.rels.values() if rel.reltype == RT.HEADER)
        self.assertIn('Technical Proposal', headers)
        self.assertIn(FACTS['quote_ref'], headers)
        footers = [rel.target_part.element for rel in document.part.rels.values() if rel.reltype == RT.FOOTER]
        self.assertTrue(any('PAGE' in ''.join(i.text or '' for i in f.iter(w('instrText'))) or
                            any('PAGE' in (s.get(w('instr')) or '') for s in f.iter(w('fldSimple'))) for f in footers))
        body = document.element.body
        frames = [t for t in body.iter(w('tbl')) if len(list(t.iter(w('drawing')))) == 2]
        titles = [''.join(t.text or '' for t in frame.iter(w('t'))) for frame in frames]
        self.assertEqual(len(frames), 3, titles)   # contents + two dividers
        self.assertTrue(any('1 Company Profile' in title for title in titles))
        contents = ''.join(t.text or '' for t in frames[0].iter(w('t')))
        for _, title, _ in self.entries[1]['rows']:
            self.assertIn(title, contents)
        self.assertIn('Upload the Signed Front Form', ' '.join(p.text for p in document.paragraphs))
        self.assertEqual(document.core_properties.title, 'Q-100001 Technical Proposal')

    def test_upload_replaces_its_page_with_the_document(self):
        plain, uploaded = self.work / 'plain.docx', self.work / 'uploaded.docx'
        compose(self.layout, self.values, self.entries, plain)
        compose(self.layout, self.values, self.entries, uploaded, pictures={'signed front form': [_image(self.work)]})
        before, after = Document(plain), Document(uploaded)
        self.assertNotIn('Upload the Signed Front Form', ' '.join(p.text for p in after.paragraphs))
        self.assertEqual(len(list(after.element.body.iter(w('drawing')))),
                         len(list(before.element.body.iter(w('drawing')))) + 1)

    @unittest.skipUnless(Converter(tempfile.gettempdir()).available(), 'no Word/LibreOffice converter')
    def test_rendered_pages_carry_header_and_footer_and_anchors(self):
        out = self.work / 'anchored.docx'
        keys = compose(self.layout, self.values, self.entries, out, anchors=True)
        pdf = Converter(self.work / 'cache').to_pdf(out)
        pages, count = anchor_pages(pdf)
        self.assertEqual(sorted(pages), sorted(keys))
        by_key = {keys[index]: page for index, page in pages.items()}
        self.assertLess(by_key['contents'], by_key['f1'])   # the contents fits before the first divider
        self.assertEqual(by_key['f1'] - by_key['contents'], 1)
        with pymupdf.open(str(pdf)) as document:
            for number in range(2, count + 1):
                with self.subTest(page=number):
                    self.assertEqual(check_page(document[number - 1], number, quote_ref=FACTS['quote_ref']), [])


if __name__ == '__main__':
    unittest.main()
