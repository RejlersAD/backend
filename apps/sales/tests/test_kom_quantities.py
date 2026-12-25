"""Package quantity sheets for the kick-off meeting (kom_quantities). Invented tables only."""
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales import kom_quantities as kq

HEAD = ['INVENTED UTILITY Package 4B - Typical Pipeline Tie-ins', '', '', '', '']
DESIGN_SHEET = [
    HEAD,
    ['DESCRIPTION', 'PACKAGE 4B', '', '', ''],
    ['', 'Removal scope', '', 'New installation scope', ''],
    ['', 'Plant A', 'Plant B', 'Plant A', 'Plant B'],
    ['Typical gas well tie-in, 900#', '2', '', '2', '1'],
    ['Typical water well tie-in', '', '1', '', '1'],
    ['', '', '', '', ''],
    ['', '2', '1', '2', '2'],
    ['TOTAL TYPICAL PACKAGE', '3', '', '4', ''],
]
NOTES = ['Note:', '3) Average line length shall be considered as 2km.',
         '1) Final well number will be provided post award. / 2) Total number wells - 25 nos. & '
         'Total number of Flowlines - 12 nos.']
INFRA_SHEET = [
    ['INVENTED Package 9 - New infrastructure', '', '', '', ''],
    ['DESCRIPTION', 'PACKAGE 9', '', '', ''],
    ['', 'Demolition scope', 'Construction scope', '', ''],
    ['', 'Pad', 'Pad', 'Cluster', 'Total'],
    ['Installation of chemical skid', '', '1', '2', '3'],
    ['Well Head Control Panel', '', '2', '', '2'],
    ['Extension of cluster plot', '', '', '1', '1'],
    ['Cluster - North', '', '', '1', '1'],
    ['', '0', '3', '4', ''],
    ['TOTAL', '0', '6', '', ''],
]


class SheetTests(SimpleTestCase):
    def test_scopes_kinds_notes_and_sources_are_kept_apart(self):
        sheet = kq.read_sheet(DESIGN_SHEET, NOTES, 'Invented List.pdf', 'p. 4')
        self.assertEqual((sheet['package'], sheet['source_file'], sheet['source_page']), ('4B', 'Invented List.pdf', 'p. 4'))
        removal, new = sheet['groups']
        self.assertEqual((removal['kind'], removal['calculated'], removal['summary']), ('demolition', 3, '3 typical designs'))
        self.assertEqual((new['kind'], new['calculated'], new['summary']), ('construction', 4, '4 typical designs'))
        self.assertEqual(new['items'][0]['locations'], {'Plant A': 2, 'Plant B': 1})   # original columns kept
        self.assertEqual(sheet['issues'], [])
        # Notes in the tender's numbering whatever order the blocks were read in; quantities from them.
        self.assertEqual([note['number'] for note in sheet['notes']], ['1', '2', '3'])
        self.assertEqual([(row['kind'], row['quantity'], row['basis']) for row in sheet['note_quantities']],
                         [('wells', 25, 'stated'), ('flowlines', 12, 'stated')])
        package, scopes, stated = kq.sheet_line(sheet)
        self.assertEqual(package, '4B: Typical Pipeline Tie-ins')
        self.assertEqual(scopes, 'Removal scope: 3 typical designs; New installation scope: 4 typical designs')
        self.assertEqual(stated, 'Wells: 25 (note 2); Flowlines: 12 (note 2)')

    def test_a_total_that_disagrees_becomes_one_question_and_is_not_corrected(self):
        sheet = kq.read_sheet(INFRA_SHEET, [], 'Invented.pdf', 'p. 9')
        construction = sheet['groups'][1]
        self.assertEqual((construction['calculated'], construction['stated']), (7, 6))   # kept as stated
        # Equipment named after a well head is no well; a cluster row is a cluster: never added together.
        self.assertEqual([item['kind'] for item in construction['items']],
                         ['infrastructure', 'infrastructure', 'infrastructure', 'cluster'])
        self.assertEqual(construction['summary'], '1 cluster, 6 infrastructure items')
        self.assertEqual(sheet['issues'],
                         ['Construction scope: the listed rows add to 7 but the sheet states 6 ("TOTAL")'])
        question, = kq.questions({'sheets': [sheet]})
        self.assertEqual((question['source_file'], question['source_page']), ('Invented.pdf', 'p. 9'))
        self.assertTrue(question['question'].startswith('Package 9 quantities: Construction scope'))
        self.assertTrue(question['question'].endswith('Which quantity governs?'))

    def test_column_totals_that_disagree_name_the_column(self):
        rows = [list(row) for row in INFRA_SHEET]
        rows[-2] = ['', '0', '2', '4', '']
        rows[-1] = ['TOTAL', '0', '7', '', '']
        sheet = kq.read_sheet(rows)
        self.assertEqual(sheet['issues'], ['Construction scope: the listed rows add to 7 but its column totals add '
                                           'to 6 (Pad: rows 3, column total 2)'])

    def test_a_row_total_that_disagrees_is_reported(self):
        rows = [list(row) for row in INFRA_SHEET]
        rows[4] = ['Installation of chemical skid', '', '1', '2', '4']
        self.assertIn('"Installation of chemical skid" (Construction scope): the row total is 4 but its location '
                      'columns add to 3', kq.read_sheet(rows)['issues'])

    def test_a_sheet_that_cannot_be_mapped_is_rejected_not_guessed(self):
        text_in_cell = [list(row) for row in DESIGN_SHEET]
        text_in_cell[4][3] = 'two'
        no_package = [['Invented list', '', '', '', '']] + [list(row) for row in DESIGN_SHEET[2:]]
        outside = [list(row) for row in DESIGN_SHEET]
        outside[2] = ['', '', 'Removal scope', 'New installation scope', '']
        for rows, reason in ((text_in_cell, 'text "two"'), (no_package, 'no package identifier'),
                             (outside, 'outside the scope columns')):
            with self.subTest(reason=reason), self.assertRaisesRegex(kq.Unsupported, reason):
                kq.read_sheet(rows)
        # A table that is no quantity sheet is simply not one.
        self.assertIsNone(kq.read_sheet([['Item', 'Description'], ['1', 'Pipe rack']]))

    def test_a_design_basis_in_the_notes_is_not_an_actual_count(self):
        notes = kq.parse_notes(['2) Typical package shall be prepared for two wells (Total - 2 numbers) however total '
                                'number 60 wells shall be considered for hydraulic and material selection.'])
        self.assertEqual(kq.note_quantities(notes), [{'kind': 'wells', 'quantity': 60, 'basis': 'design basis',
                                                      'note': '2'}])
        # "total number of wells/flowlines shall be considered" states no number: nothing is read.
        self.assertEqual(kq.note_quantities(kq.parse_notes(['1) The total number of wells/flowlines shall be '
                                                            'considered for procurement.'])), [])


class PageTests(SimpleTestCase):
    def test_candidate_pages_come_from_the_stored_text(self):
        source = {'chunks': [
            {'location': 'Page 3', 'text': 'PACKAGE 4B\nRemoval scope\nNew installation scope\nPlant A\nTOTAL TYPICAL'},
            {'location': 'Page 4', 'text': 'The scope of work covers the packages listed below. The total scope is large.'},
            {'location': 'Page 5', 'text': 'Demolition scope\nConstruction scope\n1\n2'},   # no total
        ]}
        self.assertEqual(kq.candidate_pages(source), [3])

    def test_a_ruled_pdf_table_is_read_with_its_notes(self):
        import pymupdf

        document = pymupdf.open()
        page = document.new_page(width=842, height=595)
        widths, height, left, top = [260, 90, 90, 90, 90], 22, 40, 60
        for row_index, row in enumerate(DESIGN_SHEET):
            x = left
            for col_index, text in enumerate(row):
                rect = pymupdf.Rect(x, top + row_index * height, x + widths[col_index], top + (row_index + 1) * height)
                page.draw_rect(rect, color=(0, 0, 0), width=0.6)
                if text:
                    page.insert_textbox(rect + (3, 4, -3, 0), text, fontsize=8)
                x += widths[col_index]
        page.insert_text((40, 300), '1) Final well number will be provided post award.', fontsize=9)
        page.insert_text((40, 315), '2) Total number of Flowlines - 12 nos.', fontsize=9)
        data = document.tobytes()
        sheets, unsupported = kq.read_pdf_sheets(data, [1], 'Invented List.pdf')
        self.assertEqual(unsupported, [])
        sheet, = sheets
        self.assertEqual((sheet['package'], [group['calculated'] for group in sheet['groups']]), ('4B', [3, 4]))
        self.assertEqual(sheet['note_quantities'], [{'kind': 'flowlines', 'quantity': 12, 'basis': 'stated',
                                                     'note': '2'}])

    def test_unreadable_pages_and_files_are_reported(self):
        facts = kq.scope_facts({'sheets': [], 'unsupported': [{'source_file': 'A.pdf', 'source_page': 'p. 2',
                                                               'reason': 'two unlabelled total rows'}],
                                'unavailable': [{'source_file': 'B.pdf', 'reason': 'the stored tender PDF was not found'}]})
        text, = [line[0] for line in facts]
        self.assertIn('A.pdf p. 2 (two unlabelled total rows)', text)
        self.assertIn('B.pdf (the stored tender PDF was not found)', text)
        self.assertTrue(text.endswith('Confirm them in the meeting.'))
        self.assertEqual(kq.scope_facts({}), [])

    def test_the_scope_fact_counts_the_sheets_and_the_totals_to_clarify(self):
        sheets = [kq.read_sheet(DESIGN_SHEET, [], 'List.pdf', 'p. 2'), kq.read_sheet(INFRA_SHEET, [], 'List.pdf', 'p. 3')]
        (text, source_file, source_page), = kq.scope_facts({'sheets': sheets})
        self.assertEqual(text, 'Package quantities: 2 package sheets read, by scope and location (demolition and '
                               'construction kept separate); 1 total to clarify')
        self.assertEqual((source_file, source_page), ('List.pdf', 'pp. 2–3'))


class PresentationTextTests(SimpleTestCase):
    def test_the_document_name_under_a_sheet_title_is_left_out(self):
        rows = [list(row) for row in DESIGN_SHEET]
        rows[0][0] = 'INVENTED UTILITY Package 4B - Typical Pipeline Tie-ins. INVENTED LIST'
        self.assertEqual(kq.sheet_line(kq.read_sheet(rows, [], 'Attachment-9 Invented List.pdf'))[0],
                         '4B: Typical Pipeline Tie-ins.')
        # Capitals that are not the document's name are part of the title.
        rows[0][0] = 'INVENTED Package 4B - Tie-ins at NORTH PAD'
        self.assertEqual(kq.sheet_line(kq.read_sheet(rows, [], 'Invented List.pdf'))[0], '4B: Tie-ins at NORTH PAD')

    def test_a_shortened_text_ends_at_its_last_full_sentence(self):
        from apps.sales.kom_pptx import _whole

        self.assertEqual(_whole('The pumps are new. The skid shall be reused at the north requ…'),
                         'The pumps are new.')
        self.assertEqual(_whole('A short complete line.'), 'A short complete line.')
        long_text = 'Install the skid. ' + 'x' * 400
        self.assertEqual(_whole(long_text, 100), long_text)            # no sentence end inside: kept whole
        self.assertEqual(_whole('Indemnify the invented company for any loss (statutory, con…'),
                         'Indemnify the invented company for any loss (statutory, con…')   # the cut stays marked


class BulletPagesTests(SimpleTestCase):
    def test_a_prompt_that_spills_joins_the_last_slide_and_no_slide_repeats(self):
        import io

        from pptx import Presentation

        from apps.sales.kom_pptx import Deck

        deck = Deck()
        entries = [(f'Invented line {index:02d} ' + 'x' * 80, 0, '') for index in range(30)]
        deck.bullets('Invented section', entries + [('Agree the invented points.', 0, 'italic')])
        slides = list(Presentation(io.BytesIO(deck.save())).slides)
        bodies = [[p.text for shape in slide.shapes if shape.has_text_frame for p in shape.text_frame.paragraphs]
                  for slide in slides]
        self.assertEqual(len(slides), 2)                                  # no slide with only the prompt
        lines = [text for body in bodies for text in body if text.startswith('Invented line')]
        self.assertEqual((len(lines), len(set(lines))), (30, 30))          # every line once, none repeated
        self.assertIn('Agree the invented points.', bodies[1])


class WiringTests(SimpleTestCase):
    def test_registers_and_questions_carry_the_quantities(self):
        from apps.sales.kom_registers import build_registers, tender_questions

        quantities = {'job_id': 'j1', 'status': 'read', 'sheets': [kq.read_sheet(INFRA_SHEET, [], 'List.pdf', 'p. 3')],
                      'unsupported': [], 'unavailable': []}
        tender = {'analysis': {}, 'outline': [], 'package_quantities': quantities}
        self.assertEqual(build_registers(tender, None)['package_quantities'], quantities)
        first = tender_questions(tender, {})[0]
        self.assertTrue(first['question'].startswith('Package 9 quantities'))
        self.assertEqual((first['source_file'], first['source_page']), ('List.pdf', 'p. 3'))
        self.assertEqual(build_registers({'analysis': {}, 'outline': []}, None)['package_quantities'], {})

    def test_the_sheets_are_reused_while_the_tender_analysis_is_unchanged(self):
        from apps.sales import kom

        earlier = {'package_quantities': {'job_id': 'j1', 'status': 'read', 'sheets': []}}
        with patch('apps.sales.kom_quantities.package_quantities', return_value={'job_id': 'j2'}) as read:
            self.assertEqual(kom._quantities(None, None, {'job_id': 'j1'}, earlier), earlier['package_quantities'])
            read.assert_not_called()
            self.assertEqual(kom._quantities(None, None, {'job_id': 'j2'}, earlier), {'job_id': 'j2'})
            self.assertEqual(kom._quantities(None, None, None, earlier), {})


class ClarificationMergeTests(SimpleTestCase):
    """A refresh replaces tender questions that the current rules no longer raise, unless the team touched them."""

    def test_untouched_stale_tender_questions_are_replaced_and_team_choices_kept(self):
        from apps.sales.kom_registers import merge_clarifications, stable_id

        def tender(text, **extra):
            body = text.split(': ', 1)[1] if text.startswith('Please confirm: ') else text
            return {'id': stable_id('Q', body), 'question': text, 'origin': 'tender', 'include': True, **extra}

        stale = tender('Please confirm: Pump rates to be agreed with COMPANY ▪ The study shall cover:')
        edited = {**tender('Please confirm: Valve list to be issued by COMPANY'),
                  'question': 'Please confirm the valve list issue date.'}
        excluded = tender('Please confirm: Cable sizes to be agreed with COMPANY', include=False)
        team = {'id': 'T-1', 'question': 'Who attends the site visit?', 'origin': 'team', 'include': True}
        kept = tender('Please confirm: Survey data to be provided by COMPANY')
        current = [{'id': kept['id'], 'question': kept['question']},
                   {'id': stable_id('Q', 'Pump rates to be agreed with COMPANY'),
                    'question': 'Please confirm: Pump rates to be agreed with COMPANY'}]

        rows = merge_clarifications([stale, edited, excluded, team, kept], current)

        questions = [row['question'] for row in rows]
        self.assertNotIn(stale['question'], questions)
        self.assertEqual(questions, ['Please confirm the valve list issue date.', excluded['question'],
                                     team['question'], kept['question'],
                                     'Please confirm: Pump rates to be agreed with COMPANY'])
        self.assertEqual(len({row['id'] for row in rows}), len(rows))
