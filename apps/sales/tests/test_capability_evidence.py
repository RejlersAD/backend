"""Company evidence for tender requirements: cited evidence or unknown, never an automatic gap."""
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from apps.sales.company_evidence_models import CompanyEvidenceDocument
from apps.sales.evidence.capability_evidence import (capability_evidence, library_documents,
                                                     match_requirements, requirement_rows)


def evaluation(**facts):
    return {'opportunity_summary': {'project_facts': {
        key: [{'value': value, 'source_file': 'SOW.pdf', 'source_page': 'Page 3'} for value in values]
        for key, values in facts.items()}}}


DOCUMENT = {'id': 'doc-1', 'title': 'Service portfolio', 'version': 2, 'category_label': 'Company capability statement',
            'chunks': [['Page 4', 'Our process safety team performs HAZOP and SIL studies for oil and gas plants.\n'
                                  'We deliver acoustic leak detection surveys using acoustic cameras.']]}


class MatchingTests(SimpleTestCase):
    def test_requirement_with_matching_company_passage_is_cited_for_confirmation(self):
        rows = requirement_rows(evaluation(scope=['Acoustic camera based leak detection survey of the plant.']))
        result = match_requirements(rows, [DOCUMENT])[0]
        self.assertEqual(result['status'], 'evidence_found')
        self.assertEqual(result['evidence']['page'], 'Page 4')
        self.assertEqual(result['evidence']['version'], 2)
        self.assertIn('acoustic leak detection', result['evidence']['quote'])
        self.assertEqual(result['source_page'], 'Page 3')

    def test_unrelated_or_generic_requirement_stays_unknown_and_never_a_gap(self):
        rows = requirement_rows(evaluation(
            scope=['The contractor shall provide the required services within the project period.',
                   'Marine piling design for the new jetty extension.']))
        results = match_requirements(rows, [DOCUMENT])
        self.assertTrue(all(row['status'] == 'unknown' and row['evidence'] is None for row in results))
        self.assertNotIn('gap', {row['status'] for row in results})

    def test_acronyms_count_as_terms(self):
        rows = requirement_rows(evaluation(scope=['HAZOP and SIL studies for the gas plant.']))
        self.assertEqual(match_requirements(rows, [DOCUMENT])[0]['status'], 'evidence_found')

    def test_requirements_are_deduplicated_cited_and_limited(self):
        rows = requirement_rows(evaluation(
            scope=['Acoustic leak detection survey.', 'acoustic leak detection survey.', 'Too short'],
            deliverables=[f'Survey report number {index} for the plant areas.' for index in range(40)]))
        self.assertEqual(rows[0]['kind'], 'scope')
        self.assertEqual(sum(row['requirement'].casefold() == 'acoustic leak detection survey.' for row in rows), 1)
        self.assertEqual(len(rows), 25)


class LibraryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username='library-manager')
        self.today = date(2026, 12, 23)

    def document(self, category, title, status='approved', **dates):
        return CompanyEvidenceDocument.objects.create(
            category=category, title=title, file_name=f'{title}.pdf', sha256=title.encode().hex()[:64].ljust(64, '0'),
            size=100, pages=1, status=status, uploaded_by=self.user, **dates)

    def test_only_approved_in_date_capability_documents_are_read(self):
        self.document('capability', 'Capability statement')
        self.document('reference_list', 'Reference list', valid_until=self.today + timedelta(days=90))
        self.document('hse_policy', 'HSE policy')
        self.document('company_profile', 'Draft profile', status='draft')
        self.document('quality_certificate', 'Expired ISO', valid_until=self.today - timedelta(days=1))
        self.document('experience_list', 'Future list', valid_from=self.today + timedelta(days=5))
        with patch('apps.sales.evidence.capability_evidence._document_text',
                   return_value=([['Page 1', 'text']], True)) as read:
            documents, state = library_documents(self.today)
        self.assertEqual(sorted(row['title'] for row in documents), ['Capability statement', 'Reference list'])
        self.assertEqual(state['expired_skipped'], 2)
        self.assertEqual(read.call_count, 2)

    def test_empty_library_reports_no_library_and_every_requirement_unknown(self):
        result = capability_evidence(evaluation(scope=['Acoustic leak detection survey of the plant.']), self.today)
        self.assertEqual(result['status'], 'no_library')
        self.assertEqual(result['counts']['requirements'], 1)
        self.assertEqual(result['counts']['unknown'], 1)
        self.assertEqual(sum(result['counts'].values()), 2)
        self.assertIn('not that Rejlers lacks the capability', result['note'])

    def test_unreadable_document_is_reported_and_not_cached(self):
        self.document('capability', 'Broken statement')
        with patch('apps.sales.evidence.capability_evidence._document_text', side_effect=ValueError('bad pdf')):
            result = capability_evidence(evaluation(scope=['Acoustic leak detection survey.']), self.today)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['library']['unreadable'], ['Broken statement'])
        with patch('apps.sales.evidence.capability_evidence._document_text',
                   return_value=([['Page 2', 'We deliver acoustic leak detection surveys for plants.']], True)):
            result = capability_evidence(evaluation(scope=['Acoustic leak detection survey.']), self.today)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['requirements'][0]['evidence']['page'], 'Page 2')
