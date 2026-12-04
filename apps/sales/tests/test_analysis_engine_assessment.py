"""Analysis engine v2, Phase 5: requirements and the scorecard with workings."""
from copy import deepcopy

from django.test import SimpleTestCase

from apps.sales.analysis_engine.assessment import build_scorecard, find_requirements
from apps.sales.analysis_engine.knowledge import load_profile
from apps.sales.evidence.rejlers_review import WEIGHTS

SCOPE = ('The Consultant shall provide process engineering, piping stress analysis and a HAZOP '
         'facilitation. Bidders must hold ISO 9001 certification.')


def refs(*keys):
    return {key: [{'source_id': 1, 'location': 'Page 1', 'excerpt': 'x', 'rule_id': f'requirement.{key[0]}.{key[1]}'}]
            for key in keys}


class RequirementTests(SimpleTestCase):
    def test_finds_disciplines_and_certifications_with_spans(self):
        found = {(item['kind'], item['key']): item for item in find_requirements(SCOPE)}
        self.assertEqual(set(found), {('discipline', 'process'), ('discipline', 'piping'), ('discipline', 'hse'),
                                      ('certification', 'iso_9001')})
        item = found[('certification', 'iso_9001')]
        self.assertEqual(SCOPE[item['start']:item['end']], 'ISO 9001')
        self.assertEqual(item['rule_id'], 'requirement.certification.iso_9001')
        self.assertIn('ISO 9001', item['excerpt'])

    def test_nothing_found_in_unrelated_text(self):
        self.assertEqual(find_requirements('Lunch will be served at noon.'), [])
        self.assertEqual(find_requirements(None), [])


class ScorecardTests(SimpleTestCase):
    def test_unknown_profile_gives_no_score_and_lists_what_to_confirm(self):
        card = build_scorecard(refs(('discipline', 'process'), ('certification', 'iso_9001')), load_profile(), WEIGHTS)
        self.assertIsNone(card['weighted_total'])
        self.assertEqual(card['recommendation'], 'insufficient_evidence')
        self.assertEqual(card['recommendation_rule'], 'recommendation.inputs_missing')
        capability = card['dimensions'][0]
        self.assertEqual((capability['status'], capability['score']), ('inputs_unknown', None))
        self.assertEqual(capability['workings'][0]['value'], 'unknown')
        self.assertTrue(capability['workings'][0]['sources'])
        self.assertIn('Approved Go / No-Go thresholds', card['missing_inputs'])
        self.assertTrue(any(text.startswith('Confirm capability') for text in card['missing_inputs']))
        self.assertEqual([item['key'] for item in card['dimensions']], list(WEIGHTS))

    def test_confirmed_profile_scores_matched_dimensions_only(self):
        profile = deepcopy(load_profile())
        for row in profile['disciplines']:
            row['capability'] = {'process': 'yes', 'piping': 'partner'}.get(row['key'], row['capability'])
        card = build_scorecard(refs(('discipline', 'process'), ('discipline', 'piping')), profile, WEIGHTS)
        capability, qualification = card['dimensions'][:2]
        self.assertEqual((capability['status'], capability['score']), ('scored', 75))
        self.assertEqual(qualification['status'], 'no_requirements_found')
        self.assertIsNone(card['weighted_total'])  # internal dimensions remain unknown

    def test_no_requirements_found_is_not_a_score(self):
        card = build_scorecard({}, load_profile(), WEIGHTS)
        self.assertTrue(all(item['score'] is None for item in card['dimensions']))
        self.assertEqual(card['dimensions'][0]['status'], 'no_requirements_found')
        self.assertEqual(card['recommendation'], 'insufficient_evidence')
