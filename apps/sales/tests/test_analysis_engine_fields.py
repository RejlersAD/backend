"""Analysis engine v2, Phase 3: dates, times, time zones and deadline fields (synthetic text)."""
from django.test import SimpleTestCase

from apps.sales.analysis_engine.fields import deadline_fields, find_datetimes

from . import analysis_engine_fixtures as fx


def first(text):
    found = find_datetimes(text)
    return (found[0]['date'], found[0]['time'], found[0]['zone']) if found else None


class DateTimeTests(SimpleTestCase):
    def test_required_date_and_time_formats(self):
        cases = {
            'due 29.11.2026 at 10 PM GST': ('2026-11-29', '22:00', 'Asia/Dubai'),
            'due 29/11/2026 22:00': ('2026-11-29', '22:00', ''),
            'due 29 November 2026, 2200 hrs (UAE time)': ('2026-11-29', '22:00', 'Asia/Dubai'),
            'due Nov 29, 2026 10:30 am': ('2026-11-29', '10:30', ''),
            'due 29th Nov 2026': ('2026-11-29', '', ''),
            'due 2026-11-29 at 14.00 hrs UTC+4': ('2026-11-29', '14:00', 'Asia/Dubai'),
            'by 10 PM on 29-11-2026 Gulf Standard Time': ('2026-11-29', '22:00', 'Asia/Dubai'),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(first(text), expected)

    def test_numeric_dates_read_day_first_and_flag_ambiguity(self):
        unambiguous, ambiguous, month_first = (find_datetimes(text)[0] for text in
                                               ('29.11.2026', '03.11.2026', '11/29/2026'))
        self.assertEqual((unambiguous['date'], unambiguous['day_first_assumed']), ('2026-11-29', False))
        self.assertEqual((ambiguous['date'], ambiguous['day_first_assumed']), ('2026-11-03', True))
        self.assertEqual((month_first['date'], month_first['day_first_assumed']), ('2026-11-29', False))

    def test_impossible_dates_and_plain_numbers_are_ignored(self):
        self.assertEqual(find_datetimes('31.02.2026, version 1.2.2026x, total 2026 units'), [])

    def test_spans_and_raw_text_point_into_the_source(self):
        text = 'Offers close on 29 November 2026 at 10 PM GST. Thank you.'
        found = find_datetimes(text)[0]
        self.assertEqual(text[found['start']:found['end']], '29 November 2026 at 10 PM GST')


class DeadlineFieldTests(SimpleTestCase):
    def test_forwarded_fixture_finds_the_submission_deadline(self):
        fields = deadline_fields(fx.FORWARDED_BODY)
        submission = [item for item in fields if item['field'] == 'submission_deadline']
        self.assertEqual([(item['date'], item['time'], item['zone']) for item in submission],
                         [('2026-11-29', '22:00', 'Asia/Dubai')])
        self.assertEqual(submission[0]['field_rule'], 'deadline.submission')

    def test_milestone_nearest_the_date_wins(self):
        text = ('Clarifications must be sent by 20.11.2026. Following the site visit, offers are due on 29.11.2026. '
                'The pre-bid meeting is on 15 November 2026.')
        self.assertEqual([(item['field'], item['date']) for item in deadline_fields(text)],
                         [('clarification_deadline', '2026-11-20'), ('submission_deadline', '2026-11-29'),
                          ('site_visit', '2026-11-15')])

    def test_dates_without_a_milestone_are_not_deadlines(self):
        self.assertEqual(deadline_fields('Revision 2 issued on 01.10.2026 for information.'), [])
