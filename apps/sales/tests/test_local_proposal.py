from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.sales.local_proposal import (
    SECTION_TITLES, validate_publication,
)
from apps.sales.proposal_authoring import ProposalAuthoringError, compose_ai_technical_proposal
from apps.sales.proposal_draft_ai import draft_proposal_field
from apps.sales.proposal_workspace import _validate_content


class LocalProposalValidationTests(SimpleTestCase):
    def setUp(self):
        requirement_id = 'TR-ORIGINAL-1'
        evidence_id = 'EVD-1'
        self.requirement_ids = {requirement_id}
        self.evidence_ids = {evidence_id}
        self.sections = [
            {
                'key': key,
                'title': title,
                'approved': True,
                'paragraphs': [{
                    'id': f'PAR-{index}',
                    'text': f'Source-backed response for {title}.',
                    'requirement_ids': [requirement_id],
                    'evidence_ids': [evidence_id],
                }],
            }
            for index, (key, title) in enumerate(SECTION_TITLES, start=1)
        ]
        self.compliance = [{
            'requirement_id': requirement_id,
            'proposal_section': SECTION_TITLES[0][0],
            'compliance_status': 'Covered',
            'evidence_reference': [evidence_id],
        }]
        self.traceability = [{
            'requirement_id': requirement_id,
            'proposal_paragraphs': [
                {'paragraph_id': f'PAR-{index}', 'section_key': key}
                for index, (key, _) in enumerate(SECTION_TITLES, start=1)
            ],
            'result': 'mapped',
        }]
        self.requirements = [{
            'id': requirement_id,
            'mandatory_optional': 'mandatory',
        }]

    def validate(self):
        return validate_publication(
            self.sections, self.compliance, self.traceability,
            requirement_ids=self.requirement_ids,
            evidence_ids=self.evidence_ids,
            requirements=self.requirements,
        )

    def test_complete_source_traceable_and_reviewed_model_is_publishable(self):
        result = self.validate()

        self.assertTrue(result['ready'])
        self.assertEqual(result['blockers'], [])

    def test_mandatory_gap_blocks_publication(self):
        self.compliance[0]['compliance_status'] = 'Partially Covered'

        result = self.validate()

        self.assertFalse(result['ready'])
        self.assertTrue(any(
            item.startswith('mandatory_requirement_not_covered:')
            for item in result['blockers']
        ))

    def test_unapproved_or_untraceable_section_blocks_publication(self):
        self.sections[0]['approved'] = False
        self.sections[1]['paragraphs'][0]['evidence_ids'] = []

        result = self.validate()

        self.assertFalse(result['ready'])
        self.assertTrue(any(item.startswith('section_not_approved:') for item in result['blockers']))
        self.assertTrue(any(item.startswith('untraceable_paragraph:') for item in result['blockers']))


class LocalProposalWorkspaceValidationTests(SimpleTestCase):
    @staticmethod
    def content():
        requirement_id = 'REQ-ORIGINAL-1'
        normalized_id = 'REQ-NORMALIZED-1'
        evidence_id = 'EVD-1'
        sections = [
            {
                'key': key,
                'title': title,
                'paragraphs': [],
                'requirement_ids': [],
                'status': 'gap',
                'approved': False,
            }
            for key, title in SECTION_TITLES
        ]
        sections[0].update({
            'paragraphs': [{
                'id': 'PAR-1',
                'text': 'Source-backed response.',
                'requirement_ids': [requirement_id],
                'evidence_ids': [evidence_id],
            }],
            'requirement_ids': [requirement_id],
            'status': 'draft',
            'approved': True,
        })
        requirement = {
            'id': requirement_id,
            'requirement_text': 'The supplier shall provide a test report.',
            'source_id': 'SRC-1',
            'source_identity': 'identity-1',
            'source_file': 'RFT.pdf',
            'source_location': 'Page 1',
            'mandatory_optional': 'optional',
        }
        source_reference = {
            'original_requirement_id': requirement_id,
            'source_id': 'SRC-1',
            'source_identity': 'identity-1',
            'source_file': 'RFT.pdf',
            'source_location': 'Page 1',
            'evidence_snippet': requirement['requirement_text'],
        }
        return {
            'title': 'Technical Proposal',
            'template_version': 'neutral_13_section_v1',
            'client_name': 'Client',
            'opportunity_title': 'Tender',
            'opportunity_reference': 'T-1',
            'proposal_number': 'P-1',
            'revision': 1,
            'issue_date': '2026-12-01',
            'analysis_status': 'ready',
            'source_snapshot': 'snapshot-1',
            'selected_source_keys': ['SRC-1'],
            'requirement_coverage': {
                'requirements_detected': 1,
                'requirements_captured': 1,
            },
            'requirement_matrix': [requirement],
            'normalized_requirement_matrix': [{
                'id': normalized_id,
                'requirement_text': requirement['requirement_text'],
                'original_requirement_ids': [requirement_id],
                'source_references': [source_reference],
            }],
            'requirement_normalization': {'audit': [{
                'original_requirement_id': requirement_id,
                'normalized_requirement_id': normalized_id,
            }]},
            'compliance_matrix': [{
                'requirement_id': requirement_id,
                'normalized_requirement_id': normalized_id,
                'proposal_section': SECTION_TITLES[0][0],
                'compliance_status': 'Gap',
                'evidence_reference': [evidence_id],
                'source_references': [source_reference],
                'review_note': 'Awaiting human review.',
            }],
            'traceability_matrix': [{
                'requirement_id': requirement_id,
                'normalized_requirement_id': normalized_id,
                'proposal_paragraphs': [{
                    'paragraph_id': 'PAR-1',
                    'section_key': SECTION_TITLES[0][0],
                }],
                'result': 'mapped',
            }],
            'evidence_registry': {
                evidence_id: {'requirement_id': requirement_id},
            },
            'publication_validation': {'ready': False, 'blockers': []},
            'sections': sections,
            'document_registry': [],
        }

    def test_compliance_edit_requires_affected_approved_section_to_be_unapproved(self):
        content = self.content()
        prior = self.content()
        content['compliance_matrix'][0]['compliance_status'] = 'Covered'

        with self.assertRaisesMessage(
            ValidationError, 'Compliance changes require re-approval of every affected section.',
        ):
            _validate_content(content, prior=prior)

    def test_unapproving_section_allows_compliance_edit_as_new_version(self):
        content = self.content()
        prior = self.content()
        content['compliance_matrix'][0]['compliance_status'] = 'Covered'
        content['sections'][0]['approved'] = False

        saved = _validate_content(content, prior=prior)

        self.assertEqual(saved['compliance_matrix'][0]['compliance_status'], 'Covered')
        self.assertFalse(saved['publication_validation']['ready'])

    def test_legacy_ai_proposal_writers_fail_explicitly(self):
        with self.assertRaises(ProposalAuthoringError) as authoring_error:
            compose_ai_technical_proposal(None, None)
        self.assertEqual(authoring_error.exception.status_code, 410)

        with self.assertRaises(ValidationError) as draft_error:
            draft_proposal_field(None, {})
        self.assertEqual(draft_error.exception.detail['code'], 'local_proposal_authoring_only')
