"""Work breakdown by stage and reviewer edits of a client's merged table (synthetic wording, no database).

Run: python manage.py test apps.sales.tests.test_tailored_formatting
"""
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.sales.tailored_authoring import (
    activities_once, communication_blocks, tender_method_rows, work_breakdown_blocks)
from apps.sales.technical_proposal_authoring import _edited_layout


def package(number, *texts):
    return {'number': number, 'title': f'Package {number}', 'scope': {'work': [
        {'text': text, 'answers': [f'R{number}-{i}']} for i, text in enumerate(texts)]}}


# An invented method: two work steps among other elements, and one meeting.
METHOD = {
    'steps': [['Site survey', 'Walk the cable routes on site and record every difference from the drawings.',
               'Survey records'],
              ['Drafting', 'Update the drawings for each area from the survey records.', 'Updated drawings'],
              ['Final issue', 'Issue the drawing set with a transmittal.', 'Transmittal']],
    'checks': ['Each drawing checked against the survey records before issue'],
    'communication': [['Progress meeting', 'Weekly', 'Progress, look-ahead and open actions']],
}


def values():
    """Fresh tender values for each test (the writers cache derived data on them)."""
    return {'client': 'Client Company', 'packages': [
        package(1, 'Survey the existing cable routes on site.', 'Prepare the updated drawings for each area.',
                'Check the drawings against the site findings.', 'Submit the final drawings to the document centre.'),
        package(2, 'Prepare the updated drawings for each area.', 'Attend the weekly progress meetings.')]}


def activities(blocks):
    return [text for block in blocks for text in block.get('activities') or []]


def texts_of(blocks):
    return ' '.join([*(str(block.get('text') or '') for block in blocks),
                     *(str(item) for block in blocks for item in block.get('items') or []),
                     *(str(cell) for block in blocks for row in block.get('rows') or [] for cell in row)])


class WorkBreakdownTests(SimpleTestCase):
    def test_every_activity_is_kept_once_under_a_heading(self):
        v = values()
        blocks, used = work_breakdown_blocks(METHOD, v)
        text = ' '.join(activities(blocks)).casefold()
        for words in ('cable routes', 'updated drawings', 'site findings', 'document centre'):
            self.assertEqual(text.count(words), 1, words)
        # A meeting is answered once, in the communication section, not in the work breakdown.
        self.assertNotIn('progress meetings', text)
        meetings = communication_blocks(METHOD, v)
        # ... in the row of the meeting it belongs to, with that meeting's purpose.
        row = next(row for block in meetings for row in block.get('rows') or [] if row[0] == 'Progress meeting')
        self.assertIn('Rejlers will also: Attend the weekly progress meetings', row[2])
        self.assertEqual(texts_of(meetings).count('progress meetings'), 1)
        answers = [ref for block in [*blocks, *meetings] for ref in block.get('answers') or []]
        self.assertEqual(sorted(answers), ['R1-0', 'R1-1', 'R1-2', 'R1-3', 'R2-0', 'R2-1'])   # each stays traceable
        rows, _ = tender_method_rows(METHOD, values())
        listed = [text for _, groups, alone in rows for entry in [*[a for g in groups for a in g[2]], *alone]
                  for text in [entry[0]]]
        self.assertEqual(len(listed), 4)   # the four work activities, the shared one once
        self.assertIn('step:0', used)

    def test_each_work_step_is_written_once_with_its_how_and_output(self):
        blocks, _ = work_breakdown_blocks(METHOD, values())
        cells = [row[1] for block in blocks for row in block.get('rows') or []]
        self.assertEqual(len(cells), len(set(cells)))
        self.assertTrue(any('Output: Survey records.' in cell for cell in cells))
        # Checks are written in the quality section, not beside each activity.
        self.assertFalse(any('checked against the survey records' in cell for cell in cells))

    def test_table_cells_stay_short(self):
        for block in work_breakdown_blocks(METHOD, values())[0]:
            for row in block.get('rows') or []:
                self.assertLess(max(len(str(cell)) for cell in row), 400)

    def test_the_activity_list_is_not_printed_twice(self):
        execution, _ = work_breakdown_blocks(METHOD, values())
        listed = activities(execution)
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
