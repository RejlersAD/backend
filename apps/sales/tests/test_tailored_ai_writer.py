"""AI mode of the tailored writer with a simulated provider (no API key, no network, invented data).

Checks that every requirement of a part is sent (in batches, none dropped), that the prose limit grows
with the requirements of a call, that a failed call keeps the no-AI draft, and that a requirement counts
as answered only where the claimed sentence answers it with substance.

Run: python manage.py test apps.sales.tests.test_tailored_ai_writer
"""
from unittest import mock

from django.test import SimpleTestCase

from apps.sales import tailored_ai_writer as writer
from proposal_engine.method_match import elements

METHOD = {
    'steps': [['Site survey', 'Walk the cable routes on site and record every difference from the drawings.',
               'Survey records'],
              ['Drafting', 'Update the drawings for each area from the survey records.', 'Updated drawings']],
    'checks': ['Each drawing checked against the survey records before issue'],
}
SECTION = {'key': 'plan', 'number': '7', 'title': 'Execution plan'}
SEGMENT = [{'type': 'paragraph', 'text': 'Rejlers carries out the work in stages.'}]


def requirement(number, text=None):
    return {'id': f'R{number}', 'applicability': 'mandatory', 'suggested_sections': ['plan'],
            'requirement_text': text or f'The Contractor shall survey cable route {number} on site.'}


def context(rows):
    return {'company_name': 'Rejlers', 'requirements': rows, 'pool': [], 'stop': None, 'company': {},
            'tender': {'client': 'Acme'}, 'method': {}, 'party': ['Acme'], 'tender_shingles': set(),
            'elements': elements(METHOD)}


def reply(blocks, answers=()):
    return {'status': 'completed', 'proposal': {'blocks': blocks, 'answers': list(answers), 'open_points': []}}


class BatchingTests(SimpleTestCase):
    def test_every_requirement_is_sent_once_in_batches_with_a_scaled_word_limit(self):
        rows = [requirement(n) for n in range(1, 46)]
        calls = []

        def fake(payload, schema, instructions, stop):
            calls.append((payload, instructions))
            return reply([{'type': 'paragraph', 'text': 'Rejlers walks each cable route on site.', 'items': []}])

        with mock.patch.object(writer, '_call', side_effect=fake):
            blocks, _, status = writer.write_part(SECTION, 'Execution plan', SEGMENT, context(rows))
        self.assertEqual(status, 'ai')
        self.assertEqual(len(calls), 3)                                    # 45 requirements: 20 + 20 + 5
        sent = [line['id'] for payload, _ in calls for line in payload['requirements']]
        self.assertEqual(sorted(sent), sorted(row['id'] for row in rows))   # none dropped, none twice
        self.assertIn('at most 1200 words', calls[0][1])
        self.assertIn('at most 600 words', calls[2][1])
        # The first call rewrites the draft; later calls continue after the text already written.
        self.assertIn('draft', calls[0][0])
        self.assertNotIn('earlier_text', calls[0][0])
        self.assertIn('walks each cable route', calls[1][0]['earlier_text'])
        self.assertIn('continues a part already written', calls[1][1])
        self.assertTrue(blocks)

    def test_a_small_part_costs_one_call_as_before(self):
        with mock.patch.object(writer, '_call', return_value=reply(
                [{'type': 'paragraph', 'text': 'Rejlers walks each cable route on site.', 'items': []}])) as call:
            writer.write_part(SECTION, 'Execution plan', SEGMENT, context([requirement(1), requirement(2)]))
        self.assertEqual(call.call_count, 1)

    def test_each_requirement_carries_the_method_lines_that_apply(self):
        line, = writer.requirement_lines([requirement(1, 'The Contractor shall survey the cable routes on site.')],
                                         context([]))
        self.assertEqual(line['type'], 'activity')
        self.assertTrue(any('Walk the cable routes on site' in text for text in line['method']))

    def test_a_failed_call_keeps_the_whole_no_ai_draft(self):
        rows = [requirement(n) for n in range(1, 31)]
        answers = iter([reply([{'type': 'paragraph', 'text': 'Rejlers walks each cable route.', 'items': []}]),
                        {'status': 'failed', 'error_code': 'provider_unavailable'}])
        with mock.patch.object(writer, '_call', side_effect=lambda *args: next(answers)):
            blocks, findings, status = writer.write_part(SECTION, 'Execution plan', SEGMENT, context(rows))
        self.assertEqual(status, 'provider_failed')
        self.assertEqual(blocks, SEGMENT)
        self.assertEqual(findings, [])


class LetterParagraphTests(SimpleTestCase):
    DRAFT = 'This proposal sets out how we will meet the requirements of Acme.'
    ITEMS = [{'key': 'a', 'title': 'Execution methodology', 'kind': 'authored'},
             {'key': 'letter', 'title': 'Covering Letter', 'kind': 'letter'}]

    def write(self, answer):
        calls = []

        def fake(payload, schema, instructions, stop):
            calls.append(payload)
            return answer

        rows = [{**requirement(1, 'The Contractor shall survey the cable routes on site.'),
                 'source_role': 'scope', 'candidate_outcome': 'validated'}]
        with mock.patch.object(writer, '_call', side_effect=fake):
            result = writer.ai_letter_paragraph(context(rows), self.DRAFT, 'Cable route survey', self.ITEMS)
        return result, calls

    def test_the_ai_paragraph_is_used_when_it_passes_the_checks(self):
        text = 'Our proposal explains how we will survey the cable routes for Acme and record every difference.'
        (written, status), calls = self.write({'status': 'completed', 'proposal': {'text': text}})
        self.assertEqual((written, status), (text, 'ai'))
        self.assertEqual(calls[0]['proposal_items'], ['Execution methodology'])   # the letter itself is not an item
        self.assertEqual(calls[0]['draft'], self.DRAFT)

    def test_an_invented_fact_or_a_failed_call_keeps_the_no_ai_paragraph(self):
        invented = {'status': 'completed', 'proposal': {'text': 'We have completed 250 similar surveys for Acme.'}}
        self.assertEqual(self.write(invented)[0], (self.DRAFT, 'fallback'))
        self.assertEqual(self.write({'status': 'failed'})[0], (self.DRAFT, 'provider_failed'))
        long = {'status': 'completed', 'proposal': {'text': 'We will survey the routes for Acme. ' * 20}}
        self.assertEqual(self.write(long)[0], (self.DRAFT, 'fallback'))


class AnswerEvidenceTests(SimpleTestCase):
    def test_a_claim_counts_only_when_the_sentence_answers_with_substance(self):
        survey = requirement(1, 'The Contractor shall survey the cable routes on site.')
        drafting = requirement(2, 'The Contractor shall update the drawings of each area.')
        approach = ('Rejlers will survey the cable routes on site, walking each route and recording every '
                    'difference on marked-up prints that the lead engineer checks before drafting.')
        restated = 'Rejlers will update the drawings of each area.'
        result = reply([{'type': 'paragraph', 'text': f'{approach} {restated}', 'items': []}],
                       [{'requirement_id': 'R1', 'response': approach},
                        {'requirement_id': 'R2', 'response': restated},
                        {'requirement_id': 'R9', 'response': approach}])   # an id that was never given
        with mock.patch.object(writer, '_call', return_value=result):
            blocks, findings, status = writer.write_part(SECTION, 'Execution plan', SEGMENT,
                                                         context([survey, drafting]))
        self.assertEqual(status, 'ai')
        answered = {rid for block in blocks for rid in block.get('answers') or []}
        self.assertEqual(answered, {'R1'})
        missing = next(item for item in findings if item['code'] == 'AI_ANSWER_MISSING')
        self.assertIn('R2', missing['message'])
