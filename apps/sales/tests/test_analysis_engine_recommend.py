"""Analysis engine v2, Phase 6: next steps and clarification questions from sourced findings."""
from django.test import SimpleTestCase

from apps.sales.analysis_engine.recommend import SOURCES_KEPT, build_next_steps

REF = {'source_id': 3, 'location': 'Page 2', 'chunk_id': 9, 'start': 0, 'end': 10}


def candidate(date, time='', day_first=False):
    return {'date': date, 'time': time, 'day_first_assumed': day_first, 'source': REF}


class NextStepTests(SimpleTestCase):
    def test_missing_submission_deadline_is_a_question(self):
        steps = build_next_steps({}, {'missing_inputs': []}, {})
        self.assertEqual([(item['kind'], item['rule_id'], item['field']) for item in steps],
                         [('clarification', 'next.field_not_found', 'submission_deadline')])

    def test_conflicting_values_are_listed_with_their_sources(self):
        fields = {'submission_deadline': {'status': 'conflict', 'selected': None,
                                          'values': [{'date': '2026-11-29', 'time': ''}, {'date': '2026-12-06', 'time': '14:00'}],
                                          'candidates': [candidate('2026-11-29')] * 8, 'candidates_total': 12}}
        step = build_next_steps(fields, {}, {})[0]
        self.assertEqual(step['rule_id'], 'next.field_values_differ')
        self.assertIn('2026-11-29, 2026-12-06 14:00', step['text'])
        self.assertEqual((len(step['sources']), step['sources_total']), (SOURCES_KEPT, 12))

    def test_assumed_day_first_date_is_confirmed(self):
        fields = {'submission_deadline': {'status': 'agreed', 'selected': {'date': '2026-03-04', 'time': ''},
                                          'values': [{'date': '2026-03-04', 'time': ''}],
                                          'candidates': [candidate('2026-03-04', day_first=True)], 'candidates_total': 1}}
        step = build_next_steps(fields, {}, {})[0]
        self.assertEqual(step['rule_id'], 'next.date_order_assumed')
        self.assertEqual(step['sources'], [REF])

    def test_agreed_unambiguous_field_needs_no_step(self):
        fields = {'submission_deadline': {'status': 'agreed', 'selected': {'date': '2026-11-29', 'time': ''},
                                          'values': [{'date': '2026-11-29', 'time': ''}],
                                          'candidates': [candidate('2026-11-29')], 'candidates_total': 1}}
        self.assertEqual(build_next_steps(fields, {}, {}), [])

    def test_clause_reviews_and_internal_inputs(self):
        clauses = {'liability': {'sources': [REF], 'total': 4}, 'scope': {'sources': [REF], 'total': 9}}
        steps = build_next_steps({'submission_deadline': {'status': 'agreed', 'candidates': []}},
                                 {'missing_inputs': ['Approved Go / No-Go thresholds']}, clauses)
        self.assertEqual([(item['kind'], item.get('category')) for item in steps],
                         [('review', 'liability'), ('internal', None)])  # scope needs no legal review
        self.assertEqual(steps[0]['sources_total'], 4)
        self.assertEqual(steps[1]['text'], 'Approved Go / No-Go thresholds')
