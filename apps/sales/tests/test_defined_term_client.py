"""A contract's defined term ("the GROUP COMPANY") is never read as the client's name. Invented text."""
from unittest import TestCase

from apps.sales.evidence.evidence_engine import build_unified_evidence, source_records


def records(name):
    return source_records({'organization_name': name, 'customer_name': name}, source_type='pdf',
                          source_name='Synthetic agreement.pdf', source_id='attachment:1', source_text='')


class DefinedTermClientTests(TestCase):
    def test_defined_terms_are_not_client_names(self):
        for term in ('the GROUP COMPANY', 'The CONTRACTOR', 'the COMPANY'):
            self.assertEqual(records(term), [], term)

    def test_real_names_are_kept(self):
        for name in ('Delta National Oil Company', 'DNOC', 'The Example Group LLC'):
            self.assertEqual({row['value'] for row in records(name)}, {name}, name)

    def test_the_email_name_is_no_longer_in_conflict(self):
        email = source_records({'organization_name': 'Delta National Oil Company'}, source_type='email',
                               source_name='Invitation', source_id='email:1', source_text='')
        evidence = build_unified_evidence([*email, *records('the GROUP COMPANY')])
        self.assertNotEqual(evidence['selected']['organization_name']['status'], 'manual_review_required')
        self.assertEqual(evidence['selected']['organization_name']['value'], 'Delta National Oil Company')
