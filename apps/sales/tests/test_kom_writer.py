"""KOM AI writer (kom_writer) and its slides (kom_slides): checks, reuse, no-AI fallback. Invented data only."""
import io
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales import kom_writer as kw

AGENDA = [
    {'key': 'basic_info', 'title': 'Basic information', 'included': True,
     'facts': [{'text': 'Client: Example Energy', 'source_file': 'Opportunity record', 'source_page': ''}]},
    {'key': 'introduction', 'title': 'Project introduction', 'included': True,
     'facts': [{'text': 'The client intends to award an engineering contract for the North and South fields.',
                'source_file': 'abcdef123456_SOW-Example.pdf', 'source_page': 'p. 3'}]},
    {'key': 'background', 'title': 'Project background', 'included': True, 'facts': []},
    {'key': 'objectives', 'title': 'Project objectives', 'included': True, 'facts': []},
    {'key': 'scope', 'title': 'Scope of work', 'included': True,
     'facts': [{'text': 'Package 1: new wells in the North field.', 'source_file': 'SOW-Example.pdf',
                'source_page': 'p. 9'}]},
    {'key': 'approach', 'title': 'Technical approach', 'included': True, 'facts': []},
    {'key': 'facilities', 'title': 'Facilities', 'included': True, 'facts': []},
    {'key': 'disciplines', 'title': 'Discipline activities', 'included': True, 'facts': []},
    {'key': 'requirements', 'title': 'Critical technical requirements', 'included': True, 'facts': []},
    {'key': 'deliverables', 'title': 'Engineering deliverables', 'included': True, 'facts': []},
    {'key': 'inputs', 'title': 'Inputs required', 'included': True, 'facts': []},
    {'key': 'schedule', 'title': 'Bid schedule and milestones', 'included': True,
     'facts': [{'text': 'Bid submission due: 10 Mar 2027', 'source_file': 'Opportunity record', 'source_page': ''}]},
]
SECTION = {'number': '1', 'title': 'INTRODUCTION', 'depth': 1, 'path': ['INTRODUCTION'], 'topics': ['introduction'],
           'parent_topics': [], 'source_file': 'abcdef123456_SOW-Example.pdf', 'page': 3, 'end_page': 4,
           'units': [{'text': 'The design life is 25 years. The work covers the North and South fields.', 'page': 3,
                      'kind': 'sentence'}]}
TENDER = {'job_id': 'job-1', 'outline': [SECTION]}


def _sheet(code, area_word, wells):
    return {'package': code, 'title': f'Package {code} - New wells {area_word} field WELL LIST',
            'source_file': 'Attachment-Example.pdf', 'source_page': f'p. {code}', 'notes': [], 'issues': [],
            'note_quantities': [], 'groups': [{'label': 'Construction scope', 'kind': 'construction',
                                               'summary': f'{wells} wells', 'items': [], 'calculated': wells}]}


REGISTERS = {'package_quantities': {'job_id': 'job-1', 'status': 'read',
                                    'sheets': [_sheet('1', 'North', 12), _sheet('2', 'South', 7)]},
             'disciplines': [], 'deliverables': [], 'requirements': {'items': [], 'counts': {}}}


def _ready(**extra):
    return patch('apps.sales.email_ai_provider.email_ai_configuration',
                 return_value={'enabled': True, 'ready': True, 'provider': 'anthropic', 'model': 'test-model',
                               'error_code': '', **extra})


def _answer(payload, schema, instructions='', output_token_limit=None):
    """A well-formed answer citing the request's first excerpt (no numbers, so the checks pass)."""
    first = payload['excerpts'][0]['id']

    def item(**fields):
        return {**fields, 'cites': [first]}

    group = {'heading': 'Client intent', 'bullets': [item(text='Engineering contract for the fields'),
                                                    item(text='Detail design and procurement support')]}
    slide = payload['slide']
    proposals = {
        'introduction': {'groups': [group, group], 'glance': [item(label='Areas', value='North and South')],
                         'basic': []},
        'objectives': {'groups': [group, group]},
        'packages': {'packages': [{'package': '1', 'name': 'North field wells', 'area': 'North', 'cites': ['P1']},
                                  {'package': '2', 'name': 'South field wells', 'area': 'South', 'cites': ['P2']}],
                     'groups': [], 'notes': []},
        'checks': {'clarifications': [{'question': 'Which field governs the shared tie-in?', 'cites': ['P1']}]},
        'schedule': {'rows': [item(milestone='Bid submission', status='TBC'), item(milestone='Kick-off', status='TBC'),
                              item(milestone='Clarifications', status='TBC')]},
    }
    return {'status': 'completed', 'provider': 'anthropic', 'model': 'test-model', 'usage': {'available': False},
            'proposal': proposals.get(slide, {})}


class CheckTests(SimpleTestCase):
    def setUp(self):
        self.payload = {'slide': 'schedule', 'excerpts': [
            {'id': 'A', 'kind': 'tender', 'source': 'SOW.pdf', 'location': 'p. 2', 'text': 'Execution within 18 months.'},
            {'id': 'B', 'kind': 'record', 'source': 'Opportunity record', 'location': '', 'text': 'Submission due soon.'}]}

    def test_items_need_a_valid_citation_and_every_number_in_a_cited_excerpt(self):
        content, issues = kw.check('schedule', {'rows': [
            {'milestone': 'Execution period', 'status': '18 months', 'cites': ['A']},       # kept
            {'milestone': 'Design review', 'status': '30% model', 'cites': ['A']},          # 30 not stated
            {'milestone': 'Award', 'status': 'twelve weeks', 'cites': ['A']},               # number word not stated
            {'milestone': 'Submission', 'status': 'TBC', 'cites': ['Z']},                   # unknown citation
            {'milestone': 'Submission', 'status': 'TBC by the bid manager', 'cites': ['B']},  # kept
            {'milestone': 'Kick-off', 'status': 'TBC', 'cites': ['B']},                     # kept
        ]}, self.payload)
        self.assertEqual([row['milestone'] for row in content['rows']], ['Execution period', 'Submission', 'Kick-off'])
        self.assertEqual(len(issues), 3)
        self.assertEqual(set(content['refs']), {'A', 'B'})

    def test_a_slide_with_too_little_supported_content_falls_back(self):
        content, issues = kw.check('schedule', {'rows': [{'milestone': 'Execution', 'status': '18 months',
                                                          'cites': ['A']}]}, self.payload)
        self.assertIsNone(content)
        self.assertIn('no-AI version', issues[-1])

    def test_package_rows_must_name_a_package_sheet_once(self):
        payload = {'slide': 'packages', 'excerpts': [
            {'id': 'P1', 'kind': 'register', 'source': 'A.pdf', 'location': 'p. 1', 'text': 'Package 1 sheet'},
            {'id': 'P2', 'kind': 'register', 'source': 'A.pdf', 'location': 'p. 2', 'text': 'Package 2 sheet'}]}
        content, _ = kw.check('packages', {'packages': [
            {'package': '1', 'name': 'Wells', 'area': '', 'cites': ['P1']},
            {'package': '1', 'name': 'Wells again', 'area': '', 'cites': ['P1']},
            {'package': '9', 'name': 'Unknown', 'area': '', 'cites': ['P1']},
            {'package': '2', 'name': 'More wells', 'area': '', 'cites': ['P2']}],
            'groups': [], 'notes': []}, payload)
        self.assertEqual([row['package'] for row in content['packages']], ['1', '2'])

    def test_numbers_reads_digits_words_and_subscripts(self):
        self.assertEqual(kw.numbers('H₂S, sixteen packages, 1,200 m'), {'2', '16', '1200'})


class WriterTests(SimpleTestCase):
    def test_without_ai_nothing_is_sent_and_every_slide_keeps_its_no_ai_text(self):
        with _ready(ready=False, error_code='disabled'), \
                patch('apps.sales.email_ai_provider.analyze_kick_off_sources') as send:
            writer = kw.write_slides(AGENDA, REGISTERS, TENDER)
        send.assert_not_called()
        self.assertEqual(writer['status'], 'no_ai')
        self.assertEqual(writer['slides'], {})
        self.assertTrue(writer['fallback'])
        self.assertIn('no-AI', writer['message'])

    def test_written_slides_are_checked_stored_and_reused_while_the_inputs_are_unchanged(self):
        with _ready(), patch('apps.sales.email_ai_provider.analyze_kick_off_sources', side_effect=_answer) as send:
            writer = kw.write_slides(AGENDA, REGISTERS, TENDER)
            sent = send.call_count
            again = kw.write_slides(AGENDA, REGISTERS, TENDER, previous=writer)
            self.assertEqual(send.call_count, sent)   # reused: no new request
            changed = [dict(item) for item in AGENDA]
            changed[1] = {**changed[1], 'facts': [{**changed[1]['facts'][0], 'text': 'A changed tender sentence.'}]}
            kw.write_slides(changed, REGISTERS, TENDER, previous=writer)
        self.assertGreater(send.call_count, sent)
        self.assertTrue(again['reused'])
        self.assertEqual(writer['status'], 'partial')   # slides without an answer keep the no-AI text
        self.assertEqual(set(writer['slides']), {'introduction', 'objectives', 'packages', 'checks', 'schedule'})
        self.assertEqual(writer['fallback'].get('background'), 'rejected')
        self.assertEqual(writer['ai_usage']['requests'], sent)
        refs = writer['slides']['introduction']['refs']
        self.assertTrue(all(ref['source'] in ('SOW-Example.pdf', 'Opportunity record') for ref in refs.values()))
        questions = kw.suggested_questions(writer)
        self.assertEqual([(q['question'], q['origin']) for q in questions],
                         [('Which field governs the shared tie-in?', 'ai')])

    def test_a_provider_failure_keeps_the_no_ai_text_for_that_slide_and_is_asked_again(self):
        def flaky(payload, *args, **kwargs):
            if payload['slide'] == 'schedule':
                return {'status': 'failed', 'error_code': 'provider_error', 'usage': {'available': False}}
            return _answer(payload, *args, **kwargs)

        with _ready(), patch('apps.sales.email_ai_provider.analyze_kick_off_sources', side_effect=flaky):
            writer = kw.write_slides(AGENDA, REGISTERS, TENDER)
        self.assertEqual(writer['fallback']['schedule'], 'provider_error')
        self.assertIn('schedule', writer['message'])
        with _ready(), patch('apps.sales.email_ai_provider.analyze_kick_off_sources', side_effect=_answer) as send:
            again = kw.write_slides(AGENDA, REGISTERS, TENDER, previous=writer)
        self.assertEqual([call.args[0]['slide'] for call in send.call_args_list], ['schedule'])
        self.assertIn('schedule', again['slides'])
        self.assertIn('introduction', again['slides'])

    def test_ai_suggestions_join_the_clarifications_and_leave_when_no_longer_suggested(self):
        from apps.sales.kom_registers import merge_clarifications

        with _ready(), patch('apps.sales.email_ai_provider.analyze_kick_off_sources', side_effect=_answer):
            writer = kw.write_slides(AGENDA, REGISTERS, TENDER)
        team = {'id': 'T-1', 'question': 'Who visits the site?', 'origin': 'team', 'include': True}
        rows = merge_clarifications([team], kw.suggested_questions(writer))
        self.assertEqual([row['origin'] for row in rows], ['team', 'ai'])
        self.assertEqual([row['origin'] for row in merge_clarifications(rows, [])], ['team'])
        edited = [rows[0], {**rows[1], 'question': 'Which field governs? (team wording)'}]
        self.assertEqual(len(merge_clarifications(edited, [])), 2)   # the team's wording is kept


class WrittenSlidesTests(SimpleTestCase):
    def _deck(self, writer):
        from pptx import Presentation

        from apps.sales.kom_pptx import render_deck

        row = SimpleNamespace(agenda=AGENDA, registers={**REGISTERS, 'kom_writer': writer}, decisions=[], compliance={},
                              clarifications=[], actions=[], attendees=[], meeting_at=None, location='Example City')
        deal = SimpleNamespace(client_id=None, client=None, deal_name='Example tie-in programme', deal_code='Q-EX-1',
                               submission_due_date=None)
        deck = Presentation(io.BytesIO(render_deck(row, deal)))
        titles = [next((p.text_frame.text for p in slide.placeholders if p.placeholder_format.idx == 12), '')
                  for slide in deck.slides]
        texts = [shape.text_frame.text for slide in deck.slides for shape in slide.shapes if shape.has_text_frame]
        cells = [cell.text for slide in deck.slides for shape in slide.shapes if shape.has_table
                 for table_row in shape.table.rows for cell in table_row.cells]
        return titles, texts, cells

    def test_written_slides_replace_the_fact_lists_and_quantities_come_from_the_sheets(self):
        with _ready(), patch('apps.sales.email_ai_provider.analyze_kick_off_sources', side_effect=_answer):
            writer = kw.write_slides(AGENDA, REGISTERS, TENDER)
        titles, texts, cells = self._deck(writer)
        for title in ('Basic information', 'Project introduction', 'Project background', 'Project objectives',
                      'Scope of work', 'Technical approach', 'Facilities', 'Discipline activities',
                      'Critical technical requirements', 'Engineering deliverables', 'Inputs required',
                      'Bid schedule and milestones'):
            self.assertIn(title, titles)
        self.assertIn('Tender at a glance', texts)
        self.assertIn('NORTH', texts)                       # packages split by area, side by side
        self.assertIn('12 wells', cells)                    # the sheet's quantity, not the AI's
        self.assertIn('North field wells', cells)
        self.assertTrue(any(text.startswith('Sources: SOW-Example.pdf') for text in texts))

    def test_without_written_slides_the_deck_is_drawn_from_the_facts(self):
        titles, texts, cells = self._deck({'status': 'no_ai', 'slides': {}})
        self.assertIn('Scope of work – package quantities', titles)
        self.assertNotIn('Tender at a glance', texts)
        self.assertFalse(any(text.startswith('Sources:') for text in texts))


GROUPS = [('Client intent', ['Engineering contract for the fields', 'Detail design and procurement support']),
          ('What is bought', ['Technical packages for each well', 'Site visits to the existing facilities']),
          ('Work split', ['The consultant prepares the packages', 'The contractor builds from them'])]
STEPS = [('Verify documents', 'Check the technical documents and raise clarifications'),
         ('Site visits', 'Visit the fields and confirm the existing data'),
         ('Detailed design', 'Prepare the design for each package'),
         ('Technical package', 'Compile the deliverables for the contractor')]
SLIDE_WIDTH, SLIDE_HEIGHT = 13.34, 7.5


class DesignTests(SimpleTestCase):
    """The varied designs: each fits the slide or draws nothing; the choice is stable per opportunity."""

    def _deck(self):
        from apps.sales.kom_pptx import Deck

        return Deck()

    def _inside(self, deck):
        for slide in deck.prs.slides:
            for shape in slide.shapes:
                right, bottom = (shape.left + shape.width) / 914400, (shape.top + shape.height) / 914400
                self.assertLessEqual(right, SLIDE_WIDTH, shape.name)
                self.assertLessEqual(bottom, SLIDE_HEIGHT, shape.name)

    def test_every_design_draws_one_slide_inside_the_page(self):
        deck = self._deck()
        self.assertTrue(deck.cards('Objectives', GROUPS, 'band'))
        self.assertTrue(deck.cards('Objectives', GROUPS, 'rule', strip=[('Areas', 'North and South'), ('Life', '25 years')]))
        self.assertTrue(deck.cards('Objectives', GROUPS, 'bar', foot='Common services: power and telecom'))
        self.assertTrue(deck.chevrons('Approach', STEPS, GROUPS[:2]))
        self.assertTrue(deck.steps('Approach', STEPS, GROUPS[:2]))
        self.assertTrue(deck.callout_table('Background', ['Area', 'What exists'], [2, 5],
                                           [['North', 'Wells and flowlines'], ['South', 'A cluster']],
                                           'Why the work is needed', ['Old wells are replaced']))
        self.assertTrue(deck.timeline('Schedule', [('Kick-off', 'TBC'), ('Clarifications', 'TBC'),
                                                   ('Bid submission', '10 Mar 2027')]))
        self.assertEqual(len(deck.prs.slides), 7)
        self._inside(deck)

    def test_content_that_does_not_fit_draws_nothing(self):
        deck = self._deck()
        self.assertFalse(deck.cards('One group', GROUPS[:1], 'band'))             # cards need two groups or more
        self.assertFalse(deck.cards('Too much', [(f'Group {n}', ['A long point about the work ' * 12] * 6)
                                                 for n in range(8)], 'band'))
        self.assertFalse(deck.chevrons('Approach', [('Interdisciplinaryengineeringcoordination', 'x')] * 4, []))
        self.assertFalse(deck.timeline('Schedule', [('Milestone', 'TBC')] * 12))
        self.assertEqual(len(deck.prs.slides), 0)

    def test_the_design_is_stable_per_opportunity_and_varies_between_opportunities(self):
        from apps.sales.kom_slides import choose

        def pick(seed, last=None):
            deck = self._deck()
            deck.seed, deck.last_design = seed, last
            choose(deck, 'objectives', [(name, lambda: True) for name in ('band', 'rule', 'bar', 'panel')])
            return deck.last_design

        self.assertEqual(pick('opportunity-1'), pick('opportunity-1'))
        self.assertGreater(len({pick(f'opportunity-{n}') for n in range(12)}), 1)
        first = pick('opportunity-1')
        self.assertNotEqual(pick('opportunity-1', last=first), first)   # never the same design twice in a row

    def test_a_design_that_does_not_fit_gives_way_to_the_next(self):
        from apps.sales.kom_slides import choose

        deck = self._deck()
        drawn = []
        self.assertTrue(choose(deck, 'schedule', [('timeline', lambda: False),
                                                  ('table', lambda: drawn.append('table'))]))
        self.assertEqual((drawn, deck.last_design), (['table'], 'table'))
