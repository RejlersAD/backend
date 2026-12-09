from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales.proposal_authoring import (
    ProposalAuthoringError, compose_ai_technical_proposal,
    compose_ai_technical_proposal_section,
)


class RetiredProposalAuthoringTests(SimpleTestCase):
    def test_ai_authoring_fails_before_context_or_provider_access(self):
        with patch('apps.sales.proposal_authoring._authoring_context') as context, patch(
            'apps.sales.proposal_authoring.analyze_technical_proposal_sources',
        ) as provider:
            with self.assertRaises(ProposalAuthoringError) as raised:
                compose_ai_technical_proposal(None, None)

            self.assertEqual(raised.exception.status_code, 410)
            self.assertEqual(raised.exception.detail['code'], 'local_proposal_authoring_only')
            context.assert_not_called()
            provider.assert_not_called()

            with self.assertRaises(ProposalAuthoringError) as section_raised:
                compose_ai_technical_proposal_section(None, None, 'methodology')

            self.assertEqual(section_raised.exception.status_code, 410)
            context.assert_not_called()
            provider.assert_not_called()
