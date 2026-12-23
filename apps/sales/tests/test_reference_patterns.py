"""PR and opportunity references are read only from an explicit label and a value with a digit.
Text is invented for the test."""
from unittest import TestCase

from apps.sales.evidence.evidence_engine import source_records


def values(text, field):
    return [row['value'] for row in source_records({}, source_type='email', source_name='Synthetic email',
                                                   source_id='email:1', source_text=text) if row['field'] == field]


class ReferencePatternTests(TestCase):
    def test_words_starting_with_pr_are_not_pr_references(self):
        text = ('Please find our proposal attached. Data protection applies to printed copies. '
                'Fire prevention is in scope. Link: https://eur01.safelinks.protection.outlook.com/x')
        self.assertEqual(values(text, 'pr_reference'), [])

    def test_labelled_pr_references_are_read(self):
        self.assertEqual(values('Our PR No. 70059386 covers the study.', 'pr_reference'), ['70059386'])
        self.assertEqual(values('Purchase Requisition: PR-2026/114 is approved.', 'pr_reference'), ['PR-2026/114'])

    def test_an_opportunity_reference_needs_a_value_with_a_digit(self):
        self.assertEqual(values('This is an opportunity for Rejlers to bid.', 'opportunity_reference'), [])
        self.assertEqual(values('Opportunity Ref: OPP-4471', 'opportunity_reference'), ['OPP-4471'])
