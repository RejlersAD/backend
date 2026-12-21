"""DEC-TP-004 local table reader. Invented tables only (no tender documents or values)."""
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from proposal_engine.table_reader import available, number, quantity_table, read_quantities

HEADER = [['No', 'Type', 'Est. QTY', 'Native', 'Image', 'New'], ['', '', '', 'Available', 'Available', 'Model']]
ROWS = [['1', 'Plans', '40', '20', '15', '5'], ['2', 'Sections', '25', '10', 'N/A', '15'], ['3', 'Details', '12', '7', '5', 'N/A']]


class QuantityTableTests(unittest.TestCase):
    def test_columns_are_totalled_and_n_a_counts_as_zero(self):
        result = quantity_table(HEADER + ROWS)
        self.assertEqual(result['total'], 77)
        self.assertEqual(result['columns'], {'Native Available': 37, 'Image Available': 20, 'New Model': 20})
        self.assertTrue(result['checked_by_row_total'])

    def test_one_misread_digit_is_corrected_from_the_row_total(self):
        rows = [list(row) for row in ROWS]
        rows[0][4] = '75'   # OCR read 15 as 75 (1/7): the row no longer adds up to 40
        result = quantity_table(HEADER + rows)
        self.assertEqual(result['columns']['Image Available'], 20)
        self.assertEqual(result['corrected'], [{'row': 1, 'column': 'Image Available', 'read': 75, 'used': 15}])

    def test_a_row_that_cannot_be_explained_is_unverified(self):
        rows = [list(row) for row in ROWS]
        rows[1][3] = '44'
        result = quantity_table(HEADER + rows)
        self.assertEqual(len(result['unverified']), 1)

    def test_a_table_without_a_quantity_column_is_not_a_quantity_table(self):
        self.assertIsNone(quantity_table([['No', 'Size', 'Colour'], ['1', 'A1', 'BW'], ['2', 'A3', 'BW']]))

    def test_number(self):
        self.assertEqual([number(v) for v in ('1,415', 'N/A', 'NA', '250]', 'A1')], [1415, 0, 0, 250, None])


def _table_pdf(path, scanned):
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((60, 80), 'Estimated quantity breakdown', fontsize=12)
    widths, top, height = [40, 120, 70, 80, 80, 80], 120, 26
    rows = HEADER[:1] + ROWS
    x = 60
    edges = [x]
    for width in widths:
        x += width
        edges.append(x)
    for index, row in enumerate(rows):
        y = top + index * height
        for col, text in enumerate(row):
            page.insert_text((edges[col] + 4, y + 17), text, fontsize=10)
    for index in range(len(rows) + 1):
        page.draw_line((edges[0], top + index * height), (edges[-1], top + index * height), width=1)
    for edge in edges:
        page.draw_line((edge, top), (edge, top + len(rows) * height), width=1)
    for extra in range(40):   # a drawing-like page: many vector paths
        page.draw_line((60 + extra, 700), (61 + extra, 701), width=0.2)
    if scanned:
        image = page.get_pixmap(dpi=200)
        scan = fitz.open()
        scan.new_page(width=595, height=842).insert_image(fitz.Rect(0, 0, 595, 842), pixmap=image)
        scan.save(path)
    else:
        doc.save(path)


class ReadQuantitiesTests(unittest.TestCase):
    def test_valid_native_quantity_table_does_not_trigger_cell_ocr(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'table.pdf'
            _table_pdf(path, scanned=False)
            with mock.patch('proposal_engine.table_reader._ocr_cell',
                            side_effect=AssertionError('OCR not expected')):
                tables = read_quantities(path, 'table.pdf')
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]['total'], 77)
        self.assertFalse(tables[0]['ocr'])

    def test_table_with_a_text_layer(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'table.pdf'
            _table_pdf(path, scanned=False)
            tables = read_quantities(path, 'table.pdf')
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]['total'], 77)
        self.assertEqual(sorted(tables[0]['columns'].values()), [20, 20, 37])

    @unittest.skipUnless(available(), 'Tesseract is not installed')
    def test_scanned_table_is_read_with_ocr(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'scan.pdf'
            _table_pdf(path, scanned=True)
            tables = read_quantities(path, 'scan.pdf')
        self.assertEqual(len(tables), 1)
        self.assertTrue(tables[0]['ocr'])
        self.assertEqual(tables[0]['total'], 77)
        self.assertEqual(sorted(tables[0]['columns'].values()), [20, 20, 37])
