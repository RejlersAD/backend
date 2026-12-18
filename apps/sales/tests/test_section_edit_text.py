"""Reviewer text in the canvas editor: line breaks (Shift+Enter), blank lines and paragraph spacing."""
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.sales.technical_proposal_authoring import validate_section_blocks

ORIGINAL = [{'type': 'paragraph', 'text': 'Rejlers will deliver the FEED.', 'citations': [{'file': 'ITT.pdf', 'page': 3}]}]


class SectionEditTextTests(SimpleTestCase):
    def test_line_breaks_trim_trailing_spaces_but_preserve_reviewer_indent(self):
        blocks = validate_section_blocks(ORIGINAL, [
            {'type': 'paragraph', 'ref': 0, 'text': 'Rejlers will deliver \r\n the FEED.'},
            {'type': 'paragraph', 'text': '', 'runs': [{'text': 'Mr. Ahmed Ali\n', 'bold': True}, {'text': 'Contracts Manager'}]},
            {'type': 'table', 'header': False, 'columns': ['', ''], 'rows': [['To:', 'ADNOC Onshore\nAbu Dhabi']]},
        ])
        self.assertEqual(blocks[0]['text'], 'Rejlers will deliver\n the FEED.')
        self.assertEqual(blocks[0]['citations'], ORIGINAL[0]['citations'])   # reworded sourced text keeps its citations
        self.assertEqual(blocks[1]['text'], 'Mr. Ahmed Ali\nContracts Manager')
        self.assertEqual(blocks[1]['runs'][0], {'text': 'Mr. Ahmed Ali\n', 'bold': True})
        self.assertEqual(blocks[2]['rows'], [['To:', 'ADNOC Onshore\nAbu Dhabi']])

    def test_blank_lines_between_blocks_are_kept_but_not_at_the_ends(self):
        blocks = validate_section_blocks(ORIGINAL, [
            {'type': 'paragraph', 'text': ''},
            {'type': 'paragraph', 'ref': 0, 'text': 'Rejlers will deliver the FEED.'},
            {'type': 'paragraph', 'ref': 0, 'text': '  '},
            {'type': 'paragraph', 'text': 'Closing remark.'},
            {'type': 'paragraph', 'text': ''},
        ])
        self.assertEqual([block['text'] for block in blocks], ['Rejlers will deliver the FEED.', '', 'Closing remark.'])
        self.assertEqual((blocks[1]['citations'], blocks[1]['source']), ([], 'reviewer'))   # a blank line cites nothing

    def test_only_blank_lines_are_refused(self):
        with self.assertRaises(ValidationError):
            validate_section_blocks(ORIGINAL, [{'type': 'paragraph', 'text': ''}, {'type': 'paragraph', 'text': ' '}])

    def test_paragraph_spacing_and_line_spacing(self):
        blocks = validate_section_blocks(ORIGINAL, [
            {'type': 'paragraph', 'ref': 0, 'text': 'Rejlers will deliver the FEED.', 'space_before': 12, 'space_after': 0,
             'line_spacing': 1.15},
            {'type': 'heading', 'text': 'Scope', 'level': 2, 'line_spacing': 2},
        ])
        self.assertEqual((blocks[0]['space_before'], blocks[0]['space_after'], blocks[0]['line_spacing']), (12.0, 0.0, 1.15))
        self.assertEqual(blocks[1]['line_spacing'], 2.0)
        for bad in ({'line_spacing': 5}, {'line_spacing': '1.5'}, {'space_before': -1}, {'space_after': 200}):
            with self.assertRaises(ValidationError):
                validate_section_blocks(ORIGINAL, [{'type': 'paragraph', 'text': 'Text', **bad}])
