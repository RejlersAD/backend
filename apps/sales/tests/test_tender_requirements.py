from django.test import SimpleTestCase

from apps.sales.analysis_content import CHUNK_CHARS
from apps.sales.tender_requirements import (
    extract_tender_requirements,
    map_capability_evidence,
    normalize_requirements,
    proposal_source_coverage_is_complete,
    requirement_matrix_is_complete,
)


def source(source_id, name, folder, text, location='Page 1, part 1', document_version='1'):
    return {
        'source_id': source_id,
        'source_identity': f'identity-{source_id}',
        'source_name': name,
        'source_version': document_version,
        'folder': folder,
        'parse_status': 'ready',
        'parse_reason': '',
        'chunks': [{'location': location, 'text': text}],
    }


class TenderRequirementExtractionTests(SimpleTestCase):
    def test_answer_column_is_authoritative_even_without_a_modal_verb(self):
        import pymupdf
        from proposal_engine.precedence import clarification_chunks

        with pymupdf.open() as pdf:
            page = pdf.new_page()
            for x in (20, 70, 320, 565):
                page.draw_line((x, 20), (x, 120))
            for y in (20, 55, 120):
                page.draw_line((20, y), (565, y))
            for x, header, body in [(25, 'Item', '7'), (75, 'Bidder question', 'Supplier shall install two pumps?'),
                                    (325, 'Owner reply', 'One pump only, on request.')]:
                page.insert_text((x, 40), header)
                page.insert_text((x, 82), body)
            chunks = clarification_chunks(pdf)
        rows, _, _ = extract_tender_requirements([dict(folder='tender', source_id=1, source_identity='a',
                                                       source_name='Bulletin 2.pdf', chunks=chunks)], intelligence=True)
        self.assertEqual([(row['requirement_text'], row['source_location']) for row in rows],
                         [('One pump only, on request.', 'Page 1, response 7')])
        self.assertTrue(rows[0]['client_answer'])

    def test_extracts_individual_source_linked_classified_requirements(self):
        tender = source(
            'rft-1', 'Tender RFT.docx', 'tender',
            'Request for Tender\n\n4.2 Technical requirements\n'
            'The contractor shall install the inspection system by 1 July 2026. '
            'The system should include remote monitoring.\n\n'
            '5.1 Commercial response\nThe bidder must submit the pricing schedule and rates.',
            'Page 4, part 1',
        )

        requirements, amendments, coverage = extract_tender_requirements([tender])

        self.assertEqual(len(requirements), 3)
        self.assertEqual(amendments, [])
        self.assertEqual(requirements[0]['clause_location'], '4.2')
        self.assertEqual(requirements[0]['requirement_type'], 'technical')
        self.assertEqual(requirements[0]['mandatory_optional'], 'mandatory')
        self.assertEqual(requirements[1]['mandatory_optional'], 'optional')
        self.assertIn('submission', requirements[2]['requirement_categories'])
        self.assertIn('commercial', requirements[2]['requirement_categories'])
        self.assertTrue(all(item['source_id'] == 'rft-1' for item in requirements))
        self.assertTrue(all(item['page'] == 4 for item in requirements))
        self.assertEqual(coverage['source_provenance_percent'], 100)
        self.assertTrue(coverage['source_linkage_complete'])
        self.assertFalse(coverage['semantic_completeness_verified'])

    def test_recognizes_supported_source_types_from_content(self):
        examples = (
            ('RFT', 'Request for Tender'),
            ('SOW', 'Statement of Work'),
            ('Bulletin', 'Tender Bulletin No. 2'),
            ('Addendum', 'Addendum 1'),
        )
        for expected, title in examples:
            with self.subTest(expected=expected):
                requirements, _, _ = extract_tender_requirements([
                    source(expected, f'{expected}.txt', 'tender',
                           f'{title}\n\nThe supplier shall provide inspection records.')
                ])
                self.assertEqual(requirements[0]['source_type'], expected)

    def test_specification_obligations_enter_the_release_matrix(self):
        specification = source(
            'spec-1', 'Electrical Works Specification.pdf', 'tender',
            'Technical Specification\n\n'
            'Cables shall be routed on dedicated trays. '
            'Earthing shall comply with the project standard.',
        )
        governing = source(
            'sow-1', 'Scope of Work.pdf', 'tender',
            'Statement of Work\n\nThe contractor shall submit the execution plan.',
        )

        requirements, _, coverage = extract_tender_requirements([specification, governing])

        self.assertEqual([item['source_type'] for item in requirements], ['Specification', 'Specification', 'SOW'])
        self.assertEqual(coverage['specification_statements_indexed'], 2)
        self.assertEqual(coverage['specification_sources'], 1)
        self.assertEqual(coverage['requirements_extracted'], 3)
        self.assertFalse(coverage['records_truncated'])

    def test_exact_duplicate_normalization_keeps_every_original_reference(self):
        requirement_text = 'The contractor shall submit the signed inspection report.'
        original, _, _ = extract_tender_requirements([
            source('rft-a', 'Request for Tender A.txt', 'tender', f'Request for Tender\n\n{requirement_text}'),
            source('rft-b', 'Request for Tender B.txt', 'tender', f'Request for Tender\n\n{requirement_text}'),
        ])
        normalized, audit = normalize_requirements(original)

        self.assertEqual(len(original), 2)
        self.assertEqual(len(normalized), 1)
        self.assertEqual(len(normalized[0]['source_references']), 2)
        self.assertEqual(len(audit['audit']), 2)
        self.assertEqual(audit['duplicate_requirements'], 1)

    def test_equivalent_mandatory_modals_merge_without_losing_evidence(self):
        original, _, _ = extract_tender_requirements([
            source(
                'rft-shall', 'Request for Tender A.txt', 'tender',
                'Request for Tender\n\nThe contractor shall submit the signed inspection report.',
            ),
            source(
                'rft-must', 'Request for Tender B.txt', 'tender',
                'Request for Tender\n\nThe contractor must submit the signed inspection report.',
            ),
            source(
                'rft-negative', 'Request for Tender C.txt', 'tender',
                'Request for Tender\n\nThe contractor must not submit the signed inspection report.',
            ),
        ])

        normalized, audit = normalize_requirements(original)

        self.assertEqual(len(normalized), 2)
        equivalent = next(item for item in normalized if len(item['source_references']) == 2)
        self.assertEqual(len(equivalent['original_requirement_ids']), 2)
        self.assertEqual(
            audit['audit'][1]['action'],
            'merged_equivalent_requirement',
        )
        self.assertEqual(audit['duplicate_requirements'], 1)

    def test_extracts_more_than_six_thousand_requirements_without_truncation(self):
        requirement_count = 6001
        text = 'Request for Tender\n\n' + '\n'.join(
            f'The supplier shall provide inspection record {index}.'
            for index in range(requirement_count)
        )

        requirements, _, coverage = extract_tender_requirements([
            source('large-rft', 'Large Request for Tender.txt', 'tender', text)
        ])

        self.assertEqual(len(requirements), requirement_count)
        self.assertEqual(coverage['requirements_detected'], requirement_count)
        self.assertEqual(coverage['requirements_captured'], requirement_count)
        self.assertEqual(coverage['requirements_missing'], 0)
        self.assertFalse(coverage['records_truncated'])
        self.assertTrue(requirement_matrix_is_complete(coverage, len(requirements)))

    def test_extracts_every_file_across_successive_fifty_source_passes(self):
        files = [
            source(
                f'rft-{index}', f'Request for Tender {index}.txt', 'tender',
                f'Request for Tender\n\nThe supplier shall provide inspection record {index}.',
            )
            for index in range(101)
        ]

        requirements, _, coverage = extract_tender_requirements(files)

        self.assertEqual(len(requirements), 101)
        self.assertEqual(coverage['requirement_extraction_passes'], 3)
        self.assertEqual(coverage['requirement_extraction_pass_size'], 50)

    def test_preserves_long_requirement_text(self):
        statement = 'The supplier shall provide ' + ('detailed inspection requirements ' * 100)
        requirements, _, _ = extract_tender_requirements([
            source('long-rft', 'Request for Tender.txt', 'tender',
                   'Request for Tender\n\n' + statement)
        ])

        self.assertEqual(requirements[0]['requirement_text'], statement.strip())

    def test_requirement_crossing_storage_chunks_is_not_truncated(self):
        statement = 'The supplier shall provide ' + ('detailed inspection requirements ' * 1500) + 'by handover.'
        text = 'Request for Tender\n\n' + statement
        item = source('split-rft', 'Request for Tender.txt', 'tender', '')
        item['chunks'] = [
            {
                'location': f'Page 1, part {index // CHUNK_CHARS + 1}',
                'text': text[index:index + CHUNK_CHARS],
            }
            for index in range(0, len(text), CHUNK_CHARS)
        ]

        requirements, _, coverage = extract_tender_requirements([item])

        self.assertEqual(len(requirements), 1)
        self.assertEqual(requirements[0]['requirement_text'], statement)
        self.assertEqual(coverage['requirements_missing'], 0)

    def test_tracks_amendment_and_only_marks_superseded_for_replacement_actions(self):
        original = source(
            'rft', 'Request for Tender', 'tender',
            'Request for Tender\n\n4.2 Technical requirements\nThe supplier shall provide two spare units.',
        )
        addendum = source(
            'addendum', 'Addendum', 'tender',
            'Addendum 1\n\nClause 4.2 is amended and shall require the supplier to provide three spare units.',
            'Page 2, part 1', document_version='2',
        )

        requirements, amendments, _ = extract_tender_requirements([original, addendum])

        self.assertEqual(len(amendments), 1)
        self.assertEqual(amendments[0]['action'], 'amends')
        self.assertEqual(amendments[0]['resolution_status'], 'matched_unique_source')
        original_requirement = next(item for item in requirements if item['source_id'] == 'rft')
        self.assertEqual(original_requirement['amended_by'], [amendments[0]['id']])
        self.assertEqual(original_requirement['superseded_by'], [])
        addendum_requirement = next(item for item in requirements if item['source_id'] == 'addendum')
        self.assertEqual(addendum_requirement['source_version'], '2')

    def test_explicit_replacement_links_and_supersedes_the_prior_clause(self):
        original = source(
            'rft', 'Request for Tender', 'tender',
            'Request for Tender\n\n4.2 The supplier shall provide two spare units.',
        )
        addendum = source(
            'addendum', 'Addendum', 'tender',
            'Addendum 1\n\nClause 4.2 is replaced.\n\n'
            '4.2 The supplier must provide three spare units.',
            'Page 2, part 1', document_version='2',
        )

        requirements, amendments, _ = extract_tender_requirements([original, addendum])

        prior = next(item for item in requirements if item['source_id'] == 'rft')
        self.assertEqual(prior['superseded_by'], [amendments[0]['id']])
        self.assertEqual(amendments[0]['linked_requirement_ids'], [prior['id']])
        self.assertEqual(amendments[0]['resolution_status'], 'matched_unique_source')

    def test_unlocated_candidates_are_excluded_and_coverage_is_partial(self):
        unlinked = source(
            None, 'Request for Tender', 'tender',
            'Request for Tender\n\nThe supplier shall provide inspection records.',
            location='Document text',
        )

        requirements, amendments, coverage = extract_tender_requirements([unlinked])

        self.assertEqual(requirements, [])
        self.assertEqual(amendments, [])
        self.assertEqual(coverage['unlinked_candidates_excluded'], 1)
        self.assertEqual(coverage['status'], 'partial')
        self.assertFalse(coverage['source_linkage_complete'])

    def test_maps_only_reviewable_company_evidence_candidates(self):
        tender = source(
            'rft', 'Request for Tender', 'tender',
            'Request for Tender\n\nThe supplier shall provide ISO 9001 project references.',
        )
        internal = source(
            'company-evidence', 'Internal evidence', 'internal',
            'Project reference: ISO 9001 inspection system delivery for a regional operator.',
            'Document text, part 1',
        )
        requirements, _, _ = extract_tender_requirements([tender])

        mappings, coverage = map_capability_evidence(requirements, [tender, internal])

        self.assertEqual(len(mappings), 1)
        self.assertFalse(mappings[0]['evidence_gap'])
        self.assertEqual(mappings[0]['candidate_evidence'][0]['evidence_type'], 'project_reference')
        self.assertEqual(mappings[0]['candidate_evidence'][0]['source_id'], 'company-evidence')
        self.assertEqual(mappings[0]['candidate_evidence'][0]['status'], 'candidate_needs_human_review')
        self.assertFalse(coverage['capability_or_compliance_claimed'])

    def test_captures_all_matching_evidence_chunks_across_files(self):
        tender = source(
            'rft', 'Request for Tender', 'tender',
            'Request for Tender\n\nThe supplier shall provide a project reference for an ISO 9001 inspection system delivery.',
        )
        requirements, _, _ = extract_tender_requirements([tender])
        evidence_sources = []
        expected_chunks = 0
        for source_index in range(51):
            item = source(
                f'evidence-{source_index}', f'Evidence {source_index}.txt', 'internal',
                '',
            )
            item['chunks'] = [
                {
                    'location': f'Page {chunk_index + 1}, part {chunk_index + 1}',
                    'text': 'Project reference: ISO 9001 inspection system delivery for a regional operator.',
                }
                for chunk_index in range(22)
            ]
            expected_chunks += len(item['chunks'])
            evidence_sources.append(item)

        mappings, coverage = map_capability_evidence(requirements, evidence_sources)

        self.assertEqual(coverage['evidence_capture_passes'], 2)
        self.assertEqual(coverage['company_evidence_chunks_considered'], expected_chunks)
        self.assertEqual(len(mappings[0]['candidate_evidence']), expected_chunks)

    def test_matrix_completeness_rejects_partial_or_missing_source_coverage(self):
        coverage = {
            'requirements_detected': 1,
            'requirements_captured': 1,
            'requirements_missing': 0,
            'requirement_coverage_percent': 100,
            'records_truncated': False,
            'source_files_unclassified': 0,
            'source_files_unreadable': 0,
            'source_files_partial': 0,
            'unlinked_candidates_excluded': 0,
        }

        self.assertTrue(requirement_matrix_is_complete(coverage, 1))
        for key in ('source_files_unclassified', 'source_files_unreadable', 'source_files_partial'):
            with self.subTest(key=key):
                incomplete = {**coverage, key: 1}
                self.assertFalse(requirement_matrix_is_complete(incomplete, 1))
        self.assertFalse(requirement_matrix_is_complete(
            {**coverage, 'requirements_missing': 1, 'requirement_coverage_percent': 0}, 1,
        ))

    def test_proposal_source_coverage_requires_every_mandatory_file(self):
        coverage = {
            'files_selected': 2,
            'files_processed': 2,
            'files_failed': 0,
            'files_unreadable': 0,
            'files_partial': 0,
            'mandatory_documents_processed': True,
            'critical_file_failures': 0,
            'source_selection_complete': True,
        }

        self.assertTrue(proposal_source_coverage_is_complete(coverage))
        self.assertFalse(proposal_source_coverage_is_complete({
            **coverage, 'mandatory_documents_processed': False,
        }))

    def test_maps_specialist_subcontractor_evidence_as_a_subcontractor_candidate(self):
        tender = source(
            'rft', 'Request for Tender', 'tender',
            'Request for Tender\n\nThe supplier shall provide a cooling-water design report prepared by a specialist subcontractor.',
        )
        internal = source(
            'company-evidence', 'Subcontractor record', 'internal',
            'A specialist subcontractor prepared a cooling-water design report for engineering projects.',
            'Document text, part 1',
        )
        requirements, _, _ = extract_tender_requirements([tender])

        mappings, _ = map_capability_evidence(requirements, [tender, internal])

        self.assertEqual(mappings[0]['candidate_evidence'][0]['evidence_type'], 'subcontractor')

    def test_internal_evidence_is_not_assumed_and_no_match_is_an_explicit_gap(self):
        tender = source(
            'rft', 'Request for Tender', 'tender',
            'Request for Tender\n\nThe supplier shall provide offshore welding certification.',
        )

        requirements, _, _ = extract_tender_requirements([tender])
        mappings, coverage = map_capability_evidence(requirements, [tender])

        self.assertTrue(mappings[0]['evidence_gap'])
        self.assertEqual(mappings[0]['candidate_evidence'], [])
        self.assertEqual(coverage['requirements_without_candidate_evidence'], 1)
