from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales.proposal_composer import SECTION_TITLES, compose_technical_proposal


class ProposalComposerTests(SimpleTestCase):
    def test_composes_all_requested_sections_with_requirement_and_evidence_citations(self):
        requirement = {
            'id': 'TR-1',
            'requirement_text': 'The supplier shall provide ISO 9001 project references.',
            'source_id': 'tender-source',
            'source_identity': 'tender-identity',
            'source_file': 'RFT.pdf',
            'source_version': '2',
            'page': 14,
            'source_location': 'Page 14, part 1',
            'clause_location': '4.2',
            'requirement_type': 'qualification',
            'requirement_categories': ['qualification', 'technical'],
            'mandatory_optional': 'mandatory',
            'superseded_by': [],
            'amended_by': [],
        }
        evidence = {
            'source_id': 'company-source',
            'source_identity': 'company-identity',
            'source_file': 'Project reference.docx',
            'source_location': 'Document text, part 1',
            'evidence_type': 'project_reference',
            'excerpt': 'ISO 9001 inspection reference.',
        }
        matrix = {
            'status': 'ready',
            'requirements': [requirement],
            'capability_matches': [{
                'requirement_id': 'TR-1', 'candidate_evidence': [evidence], 'evidence_gap': False,
            }],
            'coverage': {
                'status': 'processed',
                'requirements_detected': 1,
                'requirements_captured': 1,
                'requirements_missing': 0,
                'requirement_coverage_percent': 100,
                'records_truncated': False,
                'source_files_unclassified': 0,
                'source_files_unreadable': 0,
                'source_files_partial': 0,
                'unlinked_candidates_excluded': 0,
            },
            'total': 1,
            'amendments': [],
        }
        quote = SimpleNamespace(
            client=SimpleNamespace(company_name='Example Energy'),
            deal=SimpleNamespace(deal_name='Inspection tender', deal_code='Q-100'),
            quote_number='P-100', version=2, issue_date=date(2026, 12, 1),
            scope='Review the inspection system design basis.',
            deliverables=['Design review report'],
            assumptions=['Client inputs to be confirmed.'],
            exclusions=['Fabrication excluded.'],
        )
        with patch('apps.sales.proposal_composer.analysis_requirements', return_value=matrix):
            proposal = compose_technical_proposal(quote, object(), analysis={'status': 'ready'})

        self.assertEqual(
            [(item['key'], item['title']) for item in proposal['sections']],
            list(SECTION_TITLES),
        )
        understanding = proposal['sections'][1]
        self.assertIn('The supplier shall provide ISO 9001 project references.',
                      understanding['items'][0]['text'])
        self.assertEqual(
            understanding['items'][0]['citation'],
            'RFT.pdf | Version 2 | Page 14 | Clause 4.2',
        )
        self.assertEqual(
            understanding['items'][0]['candidate_evidence'][0]['citation'],
            'Project reference.docx | Document text, part 1',
        )
        self.assertIn('No CV evidence candidate', proposal['sections'][7]['items'][0]['text'])
        self.assertTrue(any('Project reference.docx' in item['citation']
                            for item in proposal['sections'][11]['items']))
        self.assertEqual(proposal['requirements_included'], 1)
        self.assertFalse(proposal['requirements_truncated'])

    def test_composer_merges_requirements_and_capability_matches_from_every_page(self):
        requirement_count = 51
        requirements = []
        matches = []
        for index in range(requirement_count):
            requirement_id = f'TR-{index}'
            requirements.append({
                'id': requirement_id,
                'requirement_text': f'The supplier shall provide record {index}.',
                'source_id': 'tender-source',
                'source_identity': 'tender-identity',
                'source_file': 'RFT.pdf',
                'source_location': f'Page {index + 1}',
                'requirement_categories': ['technical'],
                'mandatory_optional': 'mandatory',
                'superseded_by': [],
            })
            matches.append({
                'requirement_id': requirement_id,
                'candidate_evidence': [{
                    'source_id': f'company-{index}',
                    'source_identity': f'company-identity-{index}',
                    'source_file': f'Evidence {index}.docx',
                    'source_location': 'Page 1',
                    'evidence_type': 'project_reference',
                    'excerpt': f'Reference {index}.',
                }],
            })
        coverage = {
            'status': 'processed',
            'requirements_detected': requirement_count,
            'requirements_captured': requirement_count,
            'requirements_missing': 0,
            'requirement_coverage_percent': 100,
            'records_truncated': False,
            'source_files_unclassified': 0,
            'source_files_unreadable': 0,
            'source_files_partial': 0,
            'unlinked_candidates_excluded': 0,
        }
        first_page = {
            'status': 'ready', 'stale': False,
            'requirements': requirements[:50], 'capability_matches': matches[:50],
            'coverage': coverage, 'total': requirement_count, 'next_offset': 50,
            'amendments': [],
        }
        final_page = {
            **first_page,
            'requirements': requirements[50:], 'capability_matches': matches[50:],
            'next_offset': None,
        }
        quote = SimpleNamespace(
            client=SimpleNamespace(company_name='Example Energy'),
            deal=SimpleNamespace(deal_name='Inspection tender', deal_code='Q-100'),
            quote_number='P-100', version=2, issue_date=date(2026, 12, 1),
            scope='Review the inspection system design basis.',
            deliverables=[], assumptions=[], exclusions=[],
        )
        with patch(
            'apps.sales.proposal_composer.analysis_requirements',
            side_effect=[first_page, final_page],
        ):
            proposal = compose_technical_proposal(quote, object())

        matrix_items = proposal['sections'][1]['items']
        self.assertEqual(proposal['requirements_included'], requirement_count)
        self.assertEqual(matrix_items[-1]['candidate_evidence'][0]['excerpt'], 'Reference 50.')
