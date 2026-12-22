"""Work breakdown by stage and reviewer edits of a client's merged table (synthetic wording, no database).

Run: python manage.py test apps.sales.tests.test_tailored_formatting
"""
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.sales.tailored_authoring import activities_once, tender_method_rows, work_breakdown_blocks
from apps.sales.technical_proposal_authoring import _edited_layout


def package(number, *texts):
    return {'number': number, 'title': f'Package {number}', 'scope': {'work': [
        {'text': text, 'answers': [f'R{number}-{i}']} for i, text in enumerate(texts)]}}


VALUES = {'client': 'Client Company', 'packages': [
    package(1, 'Survey the existing cable routes on site.', 'Prepare the updated drawings for each area.',
            'Check the drawings against the site findings.', 'Submit the final drawings to the document centre.'),
    package(2, 'Prepare the updated drawings for each area.', 'Attend the weekly progress meetings.')]}


class WorkBreakdownTests(SimpleTestCase):
    def test_every_activity_is_kept_once_under_a_heading(self):
        blocks = work_breakdown_blocks(VALUES)
        items = [item for block in blocks for item in block.get('items') or []]
        text = ' '.join(items).casefold()
        for words in ('cable routes', 'updated drawings', 'site findings', 'document centre', 'progress meetings'):
            self.assertEqual(text.count(words), 1, words)
        rows, answers = tender_method_rows(VALUES)
        self.assertEqual(sorted(answers), ['R1-0', 'R1-1', 'R1-2', 'R1-3', 'R2-0', 'R2-1'])   # each stays traceable
        self.assertEqual(sum(len(row[1]) for row in rows), 5)

    def test_table_cells_stay_short(self):
        for block in work_breakdown_blocks(VALUES):
            for row in block.get('rows') or []:
                self.assertLess(max(len(str(cell)) for cell in row), 400)

    def test_the_activity_list_is_not_printed_twice(self):
        execution = work_breakdown_blocks(VALUES)
        listed = [item for block in execution for item in block.get('items') or []]
        understanding = [{'type': 'heading', 'level': 2, 'text': 'Scope 1: Drawings'},
                         {'type': 'bullets', 'text': 'Rejlers will:', 'items': listed}]
        out = activities_once(understanding, execution)
        self.assertFalse(any(item in listed for block in out for item in block.get('items') or []))
        other = [{'type': 'bullets', 'text': 'Rejlers will:', 'items': ['Something the execution part does not list']}]
        self.assertEqual(activities_once(other, execution), other)


class EditedFormTests(SimpleTestCase):
    source = {'rows': [['Section', ''], ['Name', ''], ['Date', '']],
              'cell_layout': [[{'span': 2}, None], [{}, {'open': True}], [{}, {'open': True}]]}

    def test_answers_keep_the_merged_cells(self):
        rows = [['Section', ''], ['Name', 'A. Person'], ['Date', '1 May']]
        self.assertEqual(_edited_layout(self.source, rows, 'Block 1'), self.source['cell_layout'])

    def test_added_and_removed_rows(self):
        rows = [['Section', ''], ['Name', ''], ['Role', 'Lead'], ['Date', '']]
        layout = _edited_layout(self.source, rows, 'Block 1')
        self.assertEqual((len(layout), layout[0], layout[2]), (4, [{'span': 2}, None], [{}, {}]))
        self.assertEqual(_edited_layout(self.source, [['Section', ''], ['Date', '']], 'Block 1'),
                         [self.source['cell_layout'][0], self.source['cell_layout'][2]])

    def test_text_typed_in_a_covered_cell_is_refused_not_lost(self):
        with self.assertRaises(ValidationError):
            _edited_layout(self.source, [['Section', 'lost'], ['Name', ''], ['Date', '']], 'Block 1')
