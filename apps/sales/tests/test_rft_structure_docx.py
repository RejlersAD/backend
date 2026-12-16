"""Technical Bid Structure read from a Word RFT (ADNOC Appendix 4 table layout).

Synthetic DOCX files built in memory; no database or storage.
"""
import io

from django.test import SimpleTestCase
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from apps.sales.rft_structure import RFTStructureError, extract_structure

NAME = 'RFT 3000/R1.102 - Request for Tender for Contracts (One Stage Bidding).DOCX'


def numbered(cell, text):
    """A paragraph numbered by Word itself: the number is in the list definition, not the text
    (direct numPr, as in the ADNOC RFT)."""
    paragraph = cell.add_paragraph(text)
    style_numpr = cell.part.document.styles['List Number'].element.pPr.numPr
    numpr = OxmlElement('w:numPr')
    for tag, value in (('w:ilvl', '0'), ('w:numId', str(style_numpr.numId.val))):
        child = OxmlElement(tag)
        child.set(qn('w:val'), value)
        numpr.append(child)
    paragraph._p.get_or_add_pPr().append(numpr)
    return paragraph


def word_rft(sub_items, *, bullets=False, typed=False, commercial=True):
    document = Document()
    toc = document.add_table(rows=1, cols=2)   # a table before the heading is not the structure
    toc.rows[0].cells[0].text, toc.rows[0].cells[1].text = 'Section 9', 'Table of contents entry'
    document.add_paragraph('APPENDIX 4 ')
    document.add_paragraph('TECHNICAL BID STRUCTURE')
    table = document.add_table(rows=4 + len(sub_items), cols=3)
    header = table.rows[0].cells[0].merge(table.rows[0].cells[2])
    header.text = 'The Bidder shall submit the Technical Bid in the following format:'
    for cells, values in ((table.rows[1].cells, ('Section 1', 'Qualification Statement',
                                                  'Appendix 2 to be completed and submitted by Bidder if applicable')),
                          (table.rows[2].cells, ('Section 2', 'Technical Bid', 'To include the following:'))):
        for cell, value in zip(cells, values):
            cell.text = value
    for index, (title, notes) in enumerate(sub_items, 3):
        cell = table.rows[index].cells[2]
        cell.paragraphs[0]._p.getparent().remove(cell.paragraphs[0]._p)
        if typed:
            cell.add_paragraph(f'{index - 2}. {title}')
        elif bullets:
            cell.add_paragraph(title, style='List Bullet')
        else:
            numbered(cell, title)
        for note in notes:
            cell.add_paragraph(note)
    last = table.rows[3 + len(sub_items)].cells
    last[0].text, last[1].text, last[2].text = 'Section 3', 'Business Venture (If applicable)', 'Describe ventures.'
    if commercial:
        document.add_paragraph('APPENDIX 5 COMMERCIAL BID STRUCTURE')
        other = document.add_table(rows=1, cols=3)
        other.rows[0].cells[0].text, other.rows[0].cells[1].text = 'Section 1', 'Commercial Bid Submission Form'
    data = io.BytesIO()
    document.save(data)
    return data.getvalue()


ITEMS = [('Previous Experience', []),
         ('Resources (Equipment, Key Personnel, Office Facilities etc.)',
          ['-Mobilization of resources on emergency basis (within 24 hrs)', '-Suitability of Sub-Contractors']),
         ('Specific HSE requirements', ['-HSE Procedure'])]
# What the document text reader sees: one cell per line and no list numbers.
FLAT = ('APPENDIX 4\nTECHNICAL BID STRUCTURE\nThe Bidder shall submit the Technical Bid in the following format:\n'
        'Section 1\nQualification Statement\nSection 2\nTechnical Bid\nPrevious Experience\nSection 3\nBusiness Venture')


def rft_source():
    return {'source_key': 'upload:rft', 'source_path': NAME, 'chunks': [{'text': FLAT, 'location': 'document, part 2'}]}


class WordRftStructureTests(SimpleTestCase):
    def extract(self, data):
        return extract_structure([rft_source()], lambda _: None, read_docx=lambda _: data)

    def test_section_rows_and_word_list_numbers_become_the_outline(self):
        structure = self.extract(word_rft(ITEMS))
        rows = structure['sections']
        self.assertEqual([(row['number'], row['title']) for row in rows], [
            ('1', 'Qualification Statement'), ('2', 'Technical Bid'), ('2.1', 'Previous Experience'),
            ('2.2', 'Resources (Equipment, Key Personnel, Office Facilities etc.)'),
            ('2.3', 'Specific HSE requirements'), ('3', 'Business Venture')])
        by_number = {row['number']: row for row in rows}
        self.assertEqual(by_number['2']['instructions'], 'To include the following:')
        self.assertEqual(by_number['2.2']['instructions'],
                         '-Mobilization of resources on emergency basis (within 24 hrs) -Suitability of Sub-Contractors')
        self.assertEqual(by_number['2.3']['instructions'], '-HSE Procedure')
        self.assertEqual(by_number['2.1']['parent'], '2')
        self.assertIn('if applicable', by_number['1']['applicability'])
        self.assertEqual(by_number['3']['applicability'], 'If applicable')
        self.assertEqual({row['location'] for row in rows}, {'document, part 2'})
        self.assertEqual(structure['appendix'], '4')

    def test_without_the_word_reader_the_flattened_text_has_no_outline(self):
        with self.assertRaisesMessage(RFTStructureError, 'could not be extracted'):
            extract_structure([rft_source()], lambda _: None)

    def test_numbers_typed_in_the_cell_are_used_as_written(self):
        rows = self.extract(word_rft(ITEMS, typed=True))['sections']
        self.assertEqual([row['number'] for row in rows], ['1', '2', '2.1', '2.2', '2.3', '3'])

    def test_bulleted_items_are_instructions_not_sections(self):
        rows = self.extract(word_rft(ITEMS, bullets=True))['sections']
        self.assertEqual([row['number'] for row in rows], ['1', '2', '3'])
        self.assertIn('Previous Experience', rows[1]['instructions'])

    def test_style_numbered_paragraphs_count_as_numbered(self):
        document = Document(io.BytesIO(word_rft([])))
        table = document.tables[1]
        cell = table.add_row().cells[2]
        cell.paragraphs[0]._p.getparent().remove(cell.paragraphs[0]._p)
        cell.add_paragraph('Work Schedule', style='List Number')
        data = io.BytesIO()
        document.save(data)
        rows = self.extract(data.getvalue())['sections']
        self.assertIn(('3.1', 'Work Schedule'), [(row['number'], row['title']) for row in rows])

    def test_the_commercial_structure_and_earlier_tables_are_not_read(self):
        rows = self.extract(word_rft(ITEMS))['sections']
        self.assertNotIn('Commercial Bid Submission Form', [row['title'] for row in rows])
        self.assertNotIn('Table of contents entry', [row['title'] for row in rows])

    def test_a_damaged_word_file_is_reported(self):
        with self.assertRaisesMessage(RFTStructureError, 'Could not read the governing structure'):
            self.extract(b'not a word document')

    def test_the_text_outline_is_used_when_no_word_file_is_available(self):
        calls = []
        source = rft_source()
        source['chunks'][0]['text'] = 'TECHNICAL BID STRUCTURE\n1. Quality assurance'
        rows = extract_structure([source], lambda _: None,
                                 read_docx=lambda item: calls.append(item) or None)['sections']
        self.assertEqual([row['title'] for row in rows], ['Quality assurance'])   # text fallback unchanged
        self.assertEqual(len(calls), 1)
