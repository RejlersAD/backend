from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.sales.technical_proposal_folder import (
    compose_folder_proposal, extract_facts, scan_sources,
)
from apps.sales.proposal_workspace import _validate_content


def source(path, section_text='', blocks=None, **extra):
    return {
        'source_key': f'upload:{path}',
        'source_id': path,
        'source_identity': f'identity:{path}',
        'source_name': path.rsplit('/', 1)[-1],
        'source_path': path,
        'folder': 'tender',
        'size_mb': 1,
        'chunks': [{'location': 'Document text', 'text': section_text}],
        'blocks': blocks or [],
        **extra,
    }


class FolderProposalPipelineTests(SimpleTestCase):
    def test_scans_archive_paths_and_marks_format_twins(self):
        rows = scan_sources([
            source('Tender/0_Cover/Cover Letter.docx'),
            source('Tender/0_Cover/Cover Letter.pdf'),
            source('Tender/1_QS/Qualification Statement.docx'),
        ])

        self.assertEqual(rows[0]['section_key'], 'cover')
        self.assertIsNone(rows[0]['duplicate_of'])
        self.assertEqual(rows[1]['duplicate_of'], 'upload:Tender/0_Cover/Cover Letter.docx')
        self.assertEqual(rows[2]['section_key'], 'qs')

    def test_extracts_metadata_qualifications_personnel_and_queries(self):
        cover = source(
            'Tender/0_Cover/Cover.docx',
            'RFT Number: 12345678\nRev 3\n1 December 2026\n'
            'valid for (120) days\nADNOC Onshore\nRFT Title: Synthetic Tender',
            header_text='Q-101505',
        )
        qs = source(
            'Tender/1_QS/QS.docx',
            blocks=[{'kind': 'table', 'rows': [
                ['No.', 'Reference', 'Qualification', 'Justification'],
                ['1', '4.2', 'One qualification', 'Client to confirm'],
            ]}],
        )
        personnel = source(
            'Tender/Key Personnel List.docx',
            blocks=[{'kind': 'table', 'rows': [
                ['Name', 'Age', 'Nationality', 'Qualification', 'Years', 'HSE'],
                ['A. Example', '40', 'UAE', 'BSc', '18', 'Completed'],
            ]}],
        )
        queries = source(
            'Tender/TQ/TQ.xlsx',
            spreadsheets={'TQ': [
                ['Sl', 'Reference', 'Subject', 'Query', 'Response'],
                ['1', '4.2', 'Method', 'Question', 'Answer'],
            ]},
        )

        facts = extract_facts(scan_sources([cover, qs, personnel, queries]))

        self.assertEqual(facts['meta']['rft_number'], '12345678')
        self.assertEqual(facts['meta']['our_ref'], 'Q-101505')
        self.assertEqual(facts['qualifications'][0]['ref'], '4.2')
        self.assertEqual(facts['personnel'][0][0], 'A. Example')
        self.assertEqual(facts['tqs'][0]['response'], 'Answer')

    def test_composes_configured_sixteen_sections_and_build_report(self):
        rows = [
            source(
                'Tender/0_Cover/Cover.docx',
                'RFT Number: 12345678\nRFT Title: Synthetic Tender\n'
                'Q-101505\n1 December 2026\nRev 2\nvalid for (120) days\nADNOC Onshore',
            ),
            source(
                'Tender/1_QS/QS.docx',
                blocks=[{'kind': 'table', 'rows': [
                    ['No.', 'Reference', 'Qualification', 'Justification'],
                    ['1', '4.2', 'No deviation', 'Confirmed'],
                ]}],
            ),
            source('Tender/Previous Experience/Reference.pdf'),
            source(
                'Tender/Execution Plan/Plan.docx',
                blocks=[{'kind': 'heading', 'level': 1, 'text': 'Execution Strategy'},
                        {'kind': 'paragraph', 'text': 'Execute in controlled stages.'}],
            ),
            source('Tender/Organization and Resources/Org.pdf'),
            source(
                'Tender/Key Personnel List/Personnel.xlsx',
                blocks=[{'kind': 'table', 'rows': [
                    ['Name', 'Age', 'Nationality', 'Qualification', 'Years', 'HSE'],
                    ['A. Example', '40', 'UAE', 'BSc', '18', 'Completed'],
                ]}],
            ),
            source('Tender/HSE/HSE.pdf'),
        ]
        quote = SimpleNamespace(
            client=SimpleNamespace(company_name='ADNOC Onshore'),
            deal=SimpleNamespace(deal_name='Synthetic Tender', deal_code='VF-1'),
            quote_number='P-1', version=1, issue_date=None,
        )
        proposal = compose_folder_proposal(quote, {
            'all_sources': rows,
            'document_registry': [],
            'snapshot': 'snapshot-1',
            'selected_source_keys': [row['source_key'] for row in rows],
            'coverage': {},
            'requirements': [],
            'amendments': [],
        })

        self.assertEqual(proposal['template_version'], 'folder_pipeline_v1')
        self.assertEqual(len(proposal['sections']), 16)
        self.assertEqual(proposal['sections'][-1]['key'], 'annex')
        investment = next(section for section in proposal['sections'] if section['key'] == 'investment')
        self.assertIn('Not applicable', investment['paragraphs'][0]['text'])
        self.assertTrue(any(
            finding['severity'] == 'WARN' and finding['code'] == 'NO_QUALIFICATIONS'
            for finding in proposal['build_findings']
        ) is False)
        for section in proposal['sections']:
            section['approved'] = True
            section['status'] = 'approved'
        validated = _validate_content(proposal)
        self.assertTrue(validated['publication_validation']['ready'])
