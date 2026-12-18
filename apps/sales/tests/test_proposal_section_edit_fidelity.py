"""Saving a section from the canvas editor keeps the stored text and layout (15 December 2026)."""
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.sales.technical_proposal_authoring import validate_section_blocks

CITE = [{'file': 'RFT.pdf', 'page': 3}]


class SectionEditFidelityTests(SimpleTestCase):
    def test_required_upload_cannot_be_deleted_by_editing_text(self):
        from rest_framework.exceptions import ValidationError

        original = [{'type': 'paragraph', 'text': 'Upload the current insurance certificate', 'source': 'generated'}]
        with self.assertRaises(ValidationError):
            validate_section_blocks(original, [{'type': 'paragraph', 'ref': 0, 'text': 'Already attached.'}])

    def test_spacing_and_the_indent_after_a_line_break_are_kept(self):
        original = [{'type': 'paragraph', 'text': 'Reports.  He will attend.\n    Weekly.', 'citations': CITE}]
        edited = [{'type': 'paragraph', 'ref': 0, 'text': 'Reports.  He will attend.   \n    Weekly.'}]
        saved = validate_section_blocks(original, edited)
        self.assertEqual(saved[0]['text'], 'Reports.  He will attend.\n    Weekly.')
        self.assertEqual(saved[0]['citations'], CITE)

    def test_a_table_without_a_header_row_keeps_its_column_names(self):
        original = [{'type': 'table', 'text': '', 'header': False, 'columns': ['Term', 'Separator', 'Definition'],
                     'table_layout': 'definitions', 'rows': [['COMPANY', ':', 'ADNOC']], 'citations': []}]
        edited = [{'type': 'table', 'ref': 0, 'text': '', 'header': False, 'columns': ['', '', ''],
                   'rows': [['COMPANY', ':', 'ADNOC Onshore']]}]
        saved = validate_section_blocks(original, edited)
        self.assertEqual(saved[0]['columns'], ['Term', 'Separator', 'Definition'])
        self.assertEqual(saved[0]['table_layout'], 'definitions')
        self.assertEqual(saved[0]['rows'], [['COMPANY', ':', 'ADNOC Onshore']])
        # A new header-less table has no stored names to keep.
        new = validate_section_blocks(original, [dict(edited[0], ref=None)])
        self.assertEqual(new[0]['columns'], ['', '', ''])

    def test_a_client_form_keeps_its_layout_through_an_edit(self):
        from apps.sales.technical_proposal_authoring import client_form_section, editable_section

        original = [
            {'type': 'heading', 'level': 3, 'text': 'FORM OF RECEIPT', 'keep_case': True, 'align': 'center',
             'underline': True},
            {'type': 'paragraph', 'text': '2.1\tKeep it safe;', 'indent': {'left': 43, 'first': -43},
             'source': 'client_form', 'citations': []},
            {'type': 'table', 'columns': [], 'rows': [['Term', 'means a thing;']], 'column_shares': [25, 75],
             'keep_rows': True, 'source': 'client_form', 'citations': []},
            {'type': 'table', 'columns': ['', ''], 'header': False, 'label_value': True, 'keep_rows': True,
             'rows': [['TO', 'Northwind']], 'source': 'client_form', 'citations': []}]
        edited = [
            {'type': 'heading', 'ref': 0, 'level': 3, 'text': 'FORM OF RECEIPT', 'align': 'center'},
            {'type': 'paragraph', 'ref': 1, 'text': '2.1\tKeep it safe and secret;', 'indent': {'left': 43, 'first': -43}},
            {'type': 'table', 'ref': 2, 'header': False, 'columns': ['', ''], 'rows': [['Term', 'means one thing;']],
             'cell_runs': {'0:0': [{'text': 'Term', 'bold': True}]}},
            {'type': 'table', 'ref': 3, 'header': False, 'columns': ['', ''], 'rows': [['TO', 'Northwind Ltd']]}]
        heading, clause, terms, labels = validate_section_blocks(original, edited)
        self.assertEqual((heading['underline'], heading['keep_case'], heading['align']), (True, True, 'center'))
        self.assertEqual((clause['text'], clause['indent'], clause['source']),
                         ('2.1\tKeep it safe and secret;', {'left': 43.0, 'first': -43.0}, 'client_form'))
        self.assertEqual((terms['columns'], 'header' in terms, terms['column_shares'], terms['keep_rows']),
                         ([], False, [25, 75], True))
        self.assertEqual(terms['cell_runs'], {'0:0': [{'text': 'Term', 'bold': True}]})
        self.assertEqual((labels['header'], labels['label_value'], labels['keep_rows']), (False, True, True))
        form = {'kind': 'evidence', 'blocks': original}
        self.assertTrue(client_form_section(form) and editable_section(form))
        self.assertFalse(editable_section({'kind': 'evidence', 'blocks': [{'type': 'paragraph', 'text': 'Upload the CV'}]}))
        self.assertFalse(editable_section(dict(form, attachments=[{'id': 'x'}])))   # an enclosed document
        self.assertFalse(editable_section({'kind': 'divider', 'blocks': []}))

    def test_a_generated_paragraph_longer_than_the_limit_can_keep_its_length(self):
        long = ' '.join(['word'] * 1100)   # 5,499 characters
        original = [{'type': 'paragraph', 'text': long, 'citations': CITE}, {'type': 'paragraph', 'text': 'Short.'}]
        saved = validate_section_blocks(original, [{'type': 'paragraph', 'ref': 0, 'text': long},
                                                   {'type': 'paragraph', 'ref': 1, 'text': 'Short, edited.'}])
        self.assertEqual(saved[0]['text'], long)
        for edited in ([{'type': 'paragraph', 'text': long}], [{'type': 'paragraph', 'ref': 0, 'text': long + ' more'}]):
            with self.assertRaises(ValidationError):
                validate_section_blocks(original, edited)
