"""A detected value keeps the source sentence it was read from. Text is invented for the test."""
from unittest import TestCase

from apps.sales.email_analysis import _source_excerpt


class SourceExcerptTests(TestCase):
    SEGMENTS = [{'id': 'm1', 'body': 'Dear Sir. Delta National Oil Company has invited you to an EOI.  Regards.'}]

    def test_the_sentence_holding_the_value_is_returned(self):
        self.assertEqual(_source_excerpt(self.SEGMENTS, 'm1', 'Delta National Oil Company'),
                         'Delta National Oil Company has invited you to an EOI.')

    def test_a_value_not_in_the_source_gives_no_excerpt(self):
        self.assertEqual(_source_excerpt(self.SEGMENTS, 'm1', 'Other Company'), '')
        self.assertEqual(_source_excerpt(self.SEGMENTS, 'missing', 'Delta National Oil Company'), '')
        self.assertEqual(_source_excerpt(self.SEGMENTS, 'm1', ''), '')

    def test_a_long_sentence_is_cut_around_the_value(self):
        segments = [{'id': 'm1', 'body': 'word ' * 200 + 'Delta National Oil Company ' + 'word ' * 200}]
        excerpt = _source_excerpt(segments, 'm1', 'Delta National Oil Company')
        self.assertIn('Delta National Oil Company', excerpt)
        self.assertLessEqual(len(excerpt), 300)
