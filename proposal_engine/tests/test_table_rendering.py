"""Table widths, merged cells, tables over several pages, landscape pages and the check of the printed file.
Synthetic, client-neutral wording.

Run: python -m unittest proposal_engine.tests.test_table_rendering   (from backend/)
"""
import tempfile
import unittest
from pathlib import Path

import pymupdf
from docx import Document
from docx.oxml.ns import qn as w_

from proposal_engine import form_tables, render_check, submission_document as sd
from proposal_engine.convert import Converter
from proposal_engine.form_builder import _form_blocks, fidelity, printed_area
from proposal_engine.rich_blocks import plain_to_rich
from proposal_engine.table_layout import (TEXT_WIDTH, content_widths, minimum_width, share_widths, too_wide, valid_layout)

LONG = 'The contractor records every change on the drawings, checks it on site and returns the updated set. ' * 4


def grid_page(pdf, rows, widths, *, top=60, height=34, header=0):
    """A page with a ruled table; `rows` are texts per cell (None: merged with the cell to its left)."""
    page = pdf.new_page()
    for r, row in enumerate(rows):
        y, x = top + r * height, 50
        for c, text in enumerate(row):
            wide = widths[c]
            if text is None:
                x += wide
                continue
            span = c + 1
            while span < len(row) and row[span] is None:
                wide += widths[span]
                span += 1
            page.draw_rect(pymupdf.Rect(x, y, x + wide, y + height), color=(0, 0, 0), width=0.7,
                           fill=(0.75, 0.75, 0.75) if r < header else None)
            if text:
                page.insert_textbox(pymupdf.Rect(x + 3, y + 3, x + wide - 3, y + height), text, fontsize=9)
            x += widths[c]
    return page


class WidthTests(unittest.TestCase):
    def test_words_stay_whole_and_the_long_column_gets_the_room(self):
        columns, rows = ['No.', 'Responsibility', 'Description'], [['1', 'Coordinator', LONG], ['2', 'Reviewer', LONG]]
        widths = content_widths(columns, rows)
        self.assertEqual(sum(widths), TEXT_WIDTH)
        for i, width in enumerate(widths):
            self.assertGreaterEqual(width, minimum_width([columns[i], *(row[i] for row in rows)]))
        self.assertGreater(widths[2], TEXT_WIDTH * 0.6)

    def test_client_proportions_are_kept_unless_a_word_would_break(self):
        layout = [[{}, {}], [{}, {'open': True}]]
        self.assertEqual(share_widths([30, 70], [['Item', 'Answer'], ['Name', '']], layout=layout),
                         [round(TEXT_WIDTH * 0.3), TEXT_WIDTH - round(TEXT_WIDTH * 0.3)])
        rows = [['Instrumentation', 'Answer'], ['Name', '']]
        widths = share_widths([5, 95], rows, layout=layout)
        self.assertGreaterEqual(widths[0], minimum_width(['Instrumentation'], 60))
        self.assertEqual(sum(widths), TEXT_WIDTH)

    def test_landscape_gives_the_room_to_the_text_and_keeps_the_answer_column(self):
        names = ['Reference', 'Classification', 'Description', 'Observations', 'Status']
        rows = [names] + [[str(i), 'General', LONG, LONG * 3, ''] for i in range(4)]
        layout = [[{} for _ in names]] + [[{}, {}, {}, {}, {'open': True}] for _ in range(4)]
        widths = share_widths([30, 20, 20, 15, 15], rows, 14570, layout)
        self.assertEqual(sum(widths), 14570)
        self.assertGreater(widths[3], widths[2])
        self.assertGreater(widths[2], widths[0])
        self.assertGreaterEqual(widths[4], 1700)

    def test_only_a_table_whose_words_do_not_fit_is_too_wide(self):
        self.assertFalse(too_wide(['A', 'B', 'C', 'D', 'E', 'F'], [['1', '2', '3', '4', '5', '6']]))
        names = ['Classification', 'Instrumentation', 'Telecommunication', 'Responsibility', 'Documentation',
                 'Subcontractor', 'Representative']
        self.assertTrue(too_wide(names, [['x'] * 7]))

    def test_layout_must_match_its_rows(self):
        self.assertTrue(valid_layout([[{'span': 2}, None], [{}, {}]], [['Title', ''], ['a', 'b']]))
        self.assertFalse(valid_layout([[{'span': 2}, None], [{}, {}]], [['Title', 'hidden'], ['a', 'b']]))
        self.assertFalse(valid_layout([[{'span': 3}, None], [{}, {}]], [['Title', ''], ['a', 'b']]))


class MergedTableTests(unittest.TestCase):
    def rich(self, **extra):
        return plain_to_rich([{'type': 'table', 'columns': [], 'column_shares': [20, 50, 30],
                               'rows': [['No', 'Question', 'Answer'], ['1', 'Access control', ''], ['1.1', 'Doors locked?', '']],
                               'cell_layout': [[{'fill': 'BFBFBF'}] * 3, [{}, {'span': 2}, None], [{}, {}, {'open': True}]],
                               'repeat_rows': 1, **extra}])[0]['rich']

    def test_merged_cells_header_and_section_titles(self):
        rows = self.rich()['rows']
        self.assertIn('tblHeader', rows[0]['trpr'])
        self.assertIn('gridSpan w:val="2"', rows[1]['cells'][1]['tcpr'])
        self.assertEqual(len(rows[1]['cells']), 2)
        self.assertIn('keepNext', rows[1]['cells'][1]['blocks'][0]['rich']['ppr'])      # a title keeps its first row
        self.assertNotIn('keepNext', rows[2]['cells'][1]['blocks'][0]['rich']['ppr'])
        self.assertTrue(all('cantSplit' in row['trpr'] for row in rows))

    def test_a_very_tall_row_may_continue_on_the_next_page(self):
        rich = plain_to_rich([{'type': 'table', 'columns': ['Stage', 'Work'], 'rows': [['A', LONG * 12], ['B', 'Short']]}])[0]['rich']
        self.assertNotIn('cantSplit', rich['rows'][1]['trpr'] or '')
        self.assertIn('cantSplit', rich['rows'][2]['trpr'])


class ClientTableTests(unittest.TestCase):
    def read(self, build):
        with pymupdf.open() as pdf:
            build(pdf)
            blocks = _form_blocks(pdf, 1, len(pdf))
            return [b for b in blocks if b['type'] == 'table'], fidelity(pdf, 1, len(pdf), blocks)

    def test_a_table_over_two_pages_is_one_table_with_its_header_once(self):
        head = [['Bidder response', None, None], ['No', 'Requirement', 'Answer']]
        def build(pdf):
            grid_page(pdf, head + [[str(i), f'Requirement alpha {i}', ''] for i in range(1, 15)], [60, 300, 130], header=2)
            grid_page(pdf, head + [[str(i), f'Requirement beta {i}', ''] for i in range(15, 20)], [60, 300, 130], header=2)
        tables, checked = self.read(build)
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0]['rows']), 2 + 19)
        self.assertEqual(tables[0]['repeat_rows'], 2)
        self.assertEqual(tables[0]['cell_layout'][0][0]['span'], 3)
        self.assertEqual(tables[0]['open_cells'], 19)
        self.assertTrue(checked['ok'], checked)
        self.assertEqual(checked['share'], 1.0)

    def test_a_shaded_header_with_merged_cells_repeats(self):
        tables, _ = self.read(lambda pdf: grid_page(
            pdf, [['No', 'Description', None, 'Result'], ['1', 'Doors', 'Locked', ''], ['2', 'Gates', 'Closed', '']],
            [50, 160, 160, 110], header=1))
        self.assertEqual(tables[0]['repeat_rows'], 1)

    def test_lost_text_or_boxes_outside_a_table_print_the_original_pages(self):
        with pymupdf.open() as pdf:
            grid_page(pdf, [['No', 'Requirement'], ['1', 'Emergency response procedure']], [60, 300])
            blocks = _form_blocks(pdf, 1, 1)
            for block in blocks:
                if block['type'] == 'table':
                    block['rows'][1][1] = 'Emergency'
            checked = fidelity(pdf, 1, 1, blocks)
            self.assertFalse(checked['ok'])
            self.assertIn('procedure', checked['missing'])

    def test_a_row_number_spread_over_its_cell_is_one_number(self):
        lines = [form_tables.Line('1', (52, 10, 57, 20), False), form_tables.Line('0', (70, 10, 75, 20), False)]
        self.assertEqual(form_tables.cell_text({'x0': 50, 'x1': 90, 'lines': lines})[0], '10')

    def test_original_pages_leave_out_only_the_white_margins(self):
        with pymupdf.open() as pdf:
            grid_page(pdf, [['No', 'Requirement']] * 12, [60, 300], top=120)
            area = printed_area(pdf, 1, 1)
            self.assertLess(area.x0, 50)
            self.assertGreater(area.x1, 410)
            self.assertLess(area.width, pdf[0].rect.width - 60)


@unittest.skipUnless(Converter(tempfile.gettempdir()).available(), 'no Word/LibreOffice converter')
class PrintedTests(unittest.TestCase):
    """The Word file and the PDF made from it, with the approved layout."""

    @classmethod
    def setUpClass(cls):
        from proposal_engine.authored import load_authored_config

        cls.folder = tempfile.TemporaryDirectory()
        cls.work = Path(cls.folder.name)
        cls.layout = sd.layout_path(load_authored_config())
        cls.converter = Converter(cls.work / 'cache')
        cls.converter.allow_open_font_fallbacks = True

    @classmethod
    def tearDownClass(cls):
        cls.converter.close()
        cls.folder.cleanup()

    def build(self, name, entries, **options):
        out = self.work / f'{name}.docx'
        sd.compose(self.layout, {'quote_ref': 'Q-100001', 'document_title': 'T'}, entries, out, **options)
        return out, Path(self.converter.to_pdf(out))

    def entry(self, key, blocks):
        return {'key': key, 'kind': 'section', 'divider': f'{key} Section', 'blocks': plain_to_rich(blocks)}

    def test_a_wide_table_turns_its_own_pages_only(self):
        names = ['Classification', 'Instrumentation', 'Telecommunication', 'Responsibility', 'Documentation',
                 'Subcontractor', 'Representative']
        wide = {'type': 'table', 'columns': names, 'rows': [[f'cell {r} {c}' for c in range(7)] for r in range(60)]}
        text = {'type': 'paragraph', 'text': 'Ordinary text of the proposal.'}
        docx, pdf = self.build('wide', [self.entry('1', [text] * 12 + [{'type': 'heading', 'level': 2, 'text': 'Matrix'}, wide, text]),
                                        self.entry('2', [text, wide])])
        with pymupdf.open(str(pdf)) as pages:
            turned = [page.rect.width > page.rect.height for page in pages]
            texts = [page.get_text() for page in pages]
            blank = [i for i, page in enumerate(pages) if not [b for b in page.get_text('blocks')
                                                              if page.rect.height * .1 < b[1] < page.rect.height * .88]]
        self.assertEqual(blank, [])
        for i, body in enumerate(texts):
            if 'cell ' in body:
                self.assertTrue(turned[i], i)
                self.assertIn('Telecommunication', body)          # the header row is on every page of the table
                self.assertIn('Q-100001', body)                   # with the company header
            elif 'Ordinary text' in body and 'Matrix' not in body:
                self.assertFalse(turned[i], i)
        self.assertTrue(turned[-1])                               # no empty portrait page after the last table
        self.assertEqual(sum(text.count('cell ') for text in texts), 2 * 60 * 7)
        section = {'key': '1', 'title': 'One', 'kind': 'authored', 'pages': [1, len(texts)], 'blocks': [text, wide]}
        self.assertEqual([x for x in render_check.check(pdf, docx, [section]) if 'half of the page' not in x], [])

    def test_a_client_page_picture_fills_a_landscape_page(self):
        with pymupdf.open() as source:
            source.new_page(width=842, height=595).insert_text((60, 80), 'FORM')
            picture = self.work / 'form.png'
            source[0].get_pixmap(dpi=100).save(str(picture))
        entry = self.entry('1', [{'type': 'figure', 'figure_id': 'form-1', 'form_page': True, 'text': 'x'}])
        docx, pdf = self.build('picture', [entry], pictures={sd._norm(f'{sd.FIGURE}form-1'): [picture]})
        with pymupdf.open(str(pdf)) as pages:
            shown = [(page.rect, info['bbox']) for page in pages for info in page.get_image_info() if page.rect.width > page.rect.height
                     and info['bbox'][3] - info['bbox'][1] > 200]
        self.assertEqual(len(shown), 1)
        self.assertGreater(shown[0][1][3] - shown[0][1][1], 340)
        self.assertLessEqual(shown[0][1][3], shown[0][0].height * 0.92)   # above the footer

    def test_the_check_reports_lost_text_and_columns_too_narrow(self):
        table = {'type': 'table', 'columns': ['Item', 'Work'], 'rows': [['1', 'Verification of drawings']]}
        docx, pdf = self.build('check', [self.entry('1', [table])])
        section = {'key': '1', 'title': 'Works', 'kind': 'authored', 'pages': [1, 9], 'blocks': [table]}
        self.assertEqual(render_check.missing_text(pdf, [section]), [])
        lost = {'type': 'paragraph', 'text': 'Commissioning laboratory pipeline electrical mechanical civil structural'}
        found = render_check.missing_text(pdf, [{**section, 'blocks': [table, lost]}])
        self.assertIn('commissioning', found[0][1])
        document = Document(str(docx))
        body_table = [t for t in document.element.body.iter(w_('w:tbl')) if 'Verification' in ''.join(x.text or '' for x in t.iter(w_('w:t')))][-1]
        columns = list(body_table.iter(w_('w:gridCol')))
        for node in (columns[1], *[c.find(f"{w_('w:tcPr')}/{w_('w:tcW')}") for row in body_table.iter(w_('w:tr'))
                                   for c in list(row.iter(w_('w:tc')))[1:2]]):
            if node is not None:
                node.set(w_('w:w'), '500')
        self.assertTrue(render_check.table_problems(document))


if __name__ == '__main__':
    unittest.main()
