from django.test import SimpleTestCase

from apps.sales.deterministic_authoring import _recover_deliverables
from apps.sales.local_proposal import validate_publication
from apps.sales.tender_requirement_intelligence import catalogue, update_matrix
from apps.sales.tender_requirements import extract_tender_requirements
from proposal_engine.precedence import apply_precedence


def document(identifier, path, chunks):
    return {'source_id': identifier, 'source_identity': f'source-{identifier}', 'source_name': path.rsplit('/', 1)[-1],
            'source_path': path, 'source_version': '3', 'folder': 'tender', 'parse_status': 'ready',
            'chunks': [{'location': f'Page {number}, part 1', 'text': text} for number, text in enumerate(chunks, 1)]}


class TenderIntelligenceTests(SimpleTestCase):
    def test_client_approval_trigger_survives_line_wrap(self):
        rows, _ = self.catalogue([document(1, 'Scope.pdf', [
            'Submit the initial issue. Upon \nNWP approval, the NWP title block must be updated to the next revision.',
        ])])
        self.assertTrue(rows[-1]['requirement_text'].startswith('Upon'))
        self.assertEqual(rows[-1]['page'], 1)

    def test_contextual_duties_and_list_introductions_do_not_invite_rewrites(self):
        from apps.sales.tender_requirement_intelligence import reconcile_analysis

        rows, audit = self.catalogue([document(1, 'Scope.pdf', [
            '4.1 Northwind may request additional survey staff.\n'
            'The supplier must mobilise such staff under the agreed terms.\n'
            'For marine work, Northwind shall issue advance notice.\n'
            'The inspection stages shall follow the sequence below.\n'
            '4.2 The supplier shall train such staff on instrument calibration.',
        ])])
        analysis = {'matrix': [dict(id=r['id'], source='Scope.pdf', page=1, part='scope') for r in rows]}
        reconcile_analysis(rows, analysis, [], 'Northwind')
        content = {'sections': [], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        update_matrix(content, {}, responses={})
        matrix = content['compliance_matrix']
        self.assertEqual([r['can_confirm_gap'] for r in matrix], [False, False, False, False, True])
        self.assertEqual(matrix[1]['review_group'], 'Conditional context: verify the trigger')
        self.assertEqual(matrix[2]['review_group'], 'Client responsibilities')
        self.assertFalse(any(r['release_resolved'] for r in matrix))

    def test_split_coverage_is_evidence_for_review_not_a_gap_or_approval(self):
        from apps.sales.tailored_authoring import check_responses

        rows, audit = self.catalogue([document(1, 'Scope.pdf', [
            'The contractor shall provide thermal expansion calculations and hydraulic surge diagrams.',
            'If requested, the supplier shall prepare acoustic predictions.',
            'An optional pump inspection is available.',
        ])])
        for row in rows:
            row['source_role'] = 'scope'
        passage = ('Rejlers will prepare the thermal expansion calculations. '
                   'Rejlers will also supply the hydraulic surge diagrams.')
        draft = {'work': {'blocks': [{'type': 'paragraph', 'text': passage}]}}
        content = {'sections': [], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        update_matrix(content, {}, responses=check_responses(rows, draft, {}))
        update_matrix(content, {}, content['compliance_matrix'])
        candidate, conditional, optional = content['compliance_matrix']
        self.assertEqual(candidate['possible_coverage'], {'section': 'work', 'excerpt': passage})
        self.assertFalse(candidate['release_resolved'])
        self.assertEqual(content['requirement_coverage']['confirmed_gaps'], 0)
        self.assertEqual(conditional['review_group'], 'Conditional requirements')
        self.assertEqual(optional['review_group'], 'Optional services')
        self.assertFalse(conditional['can_confirm_gap'] or optional['can_confirm_gap'])
        draft['work']['blocks'][0]['source'] = 'client_form'
        update_matrix(content, {}, content['compliance_matrix'], responses=check_responses(rows, draft, {}))
        self.assertIsNone(content['compliance_matrix'][0]['possible_coverage'])

    def test_confirmed_gap_is_version_bound_and_never_resolves_release(self):
        rows, audit = self.catalogue([document(1, 'Scope.pdf', [
            'The supplier shall perform ultrasonic thickness measurements.',
        ])])
        rows[0]['source_role'] = 'scope'
        rid = rows[0]['id']
        section = dict(key='work', kind='authored', approved=False, requirement_review_basis='returned')
        content = {'sections': [section], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        update_matrix(content, {}, responses={})
        row = content['compliance_matrix'][0]
        self.assertTrue(row['can_confirm_gap'])
        self.assertEqual(content['requirement_coverage']['confirmed_gaps'], 0)
        row['review'] = dict(disposition='confirmed_gap', section_key='work', section_basis='returned',
                             reviewer_id='1', note='Measurements are missing throughout the draft.', basis=rid)
        update_matrix(content, {}, [row])
        self.assertEqual(content['requirement_coverage']['confirmed_gaps'], 1)
        self.assertEqual(content['requirement_coverage']['unresolved_release_requirements'], 1)
        self.assertFalse(content['compliance_matrix'][0]['release_resolved'])
        update_matrix(content, {}, content['compliance_matrix'], responses={rid: {'status': 'answered'}})
        self.assertEqual(content['requirement_coverage']['confirmed_gaps'], 0)
        self.assertFalse(content['compliance_matrix'][0]['can_confirm_gap'])

    def test_output_list_keeps_instruction_source_and_stops_before_next_duty(self):
        from apps.sales.tailored_authoring import scope_duties

        rows, _ = self.catalogue([document(1, 'Scope.pdf', [
            '2.3 Quality records\nThe supplier must submit:\n• Inspection and test plan.\n'
            '•\nDocument register\nThe supplier shall maintain the inspection equipment.',
            '2.4 Final package\nThe final documentation package must include editable native files in the '
            'following preferred formats:\n▪ Writer format for reports.\n▪ Calc format for schedules.',
        ])])
        self.assertEqual([(r['page'], r['clause_location']) for r in rows], [(1, '2.3'), (1, '2.3'), (2, '2.4')])
        values = {'client': 'Northwind', 'packages': [],
                  'requirements': [dict(r, source_role='scope', candidate_outcome='validated', applicability='mandatory')
                                   for r in rows]}
        duties = [entry for group in scope_duties({}, values).values() for entry in group['items']]
        records = next(entry for entry in duties if 'Inspection and test plan' in entry[0])
        self.assertEqual(records[1], [rows[0]['id']])
        self.assertIn('Document register', records[0])
        self.assertNotIn('inspection equipment', records[0])   # the next duty is its own
        formats = next(entry for entry in duties if 'preferred formats' in entry[0])
        self.assertIn('Calc format for schedules', formats[0])

    def test_mandatory_fragment_in_mixed_document_needs_source_review(self):
        from apps.sales.tailored_authoring import check_responses

        text = 'The supplier shall maintain a calibration register for the'
        sources = [document(1, 'Combined.pdf', [text])]
        candidates, _, _ = extract_tender_requirements(sources, intelligence=True)
        rows, audit = catalogue(candidates, [], self.config, [], lambda row: False)
        draft = {'method': {'blocks': [{'type': 'paragraph', 'text': text + ' instruments.'}]}}
        content = {'sections': [], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        update_matrix(content, {}, responses=check_responses(rows, draft, {}))
        self.assertEqual(content['requirement_coverage']['unresolved_release_requirements'], 1)
        self.assertEqual(content['requirement_coverage']['unmatched_groups'], {'Check source and applicability': 1})

    def test_staff_clarification_links_only_related_deployment_for_review(self):
        from apps.sales.tender_requirement_intelligence import reconcile_analysis

        duty = 'The contractor shall deploy engineers for six weeks per year.'
        rows, audit = self.catalogue([document(1, 'Scope.pdf', [
            duty, 'The contractor shall assign personnel for six weeks per year.',
            'The contractor shall inspect premises for six weeks per year.', duty,
        ])])
        for i, row in enumerate(rows):
            row['package_keys'] = ['B' if i == 3 else 'A']
        reply = dict(id='answer', client_answer=True, package_keys=['A'],
                     authority_rank={'tier': 4, 'number': 1, 'date': ''},
                     requirement_text='Owner may request staff for up to six weeks per year.')
        matrix = [dict(id=r['id'], part='scope', source='Scope.pdf', page=r['page']) for r in rows]
        reconcile_analysis([*rows, reply], {'matrix': matrix}, [])
        self.assertEqual([r.get('clarification_review') for r in rows], [['answer'], ['answer'], None, None])
        content = {'sections': [], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        update_matrix(content, {}, responses={})
        self.assertEqual(content['requirement_coverage']['unresolved_release_requirements'], 4)

    def test_source_roles_route_review_without_resolving_or_crossing_pages(self):
        from apps.sales.tender_requirement_intelligence import reconcile_analysis
        rows, audit = self.catalogue([document(1, 'Tender.pdf', [
            'The contractor shall follow the access control procedure.',
            'The contractor shall prepare the equipment test report.',
            'Northwind shall provide site access for testing.',
        ])])
        analysis = {'matrix': [{'id': row['id'], 'part': 'client_standard', 'page': 1,
                                'source': 'Tender.pdf', 'section_number': '4.a'} for row in rows]}
        reconcile_analysis(rows, analysis, [{'key': 'safety', 'number': '4.a'}], 'Northwind')
        content = {'sections': [], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        update_matrix(content, {}, responses={})
        matrix = content['compliance_matrix']
        self.assertEqual(matrix[0]['suggested_sections'][0], 'safety')
        self.assertFalse(matrix[0]['sections'])
        self.assertEqual([row['review_group'] for row in matrix], [
            'Client procedures and standards', 'Check source and applicability', 'Client responsibilities'])
        self.assertFalse(any(row['can_confirm_gap'] for row in matrix))
        self.assertEqual(content['requirement_coverage']['unresolved_release_requirements'], 3)

    def test_reconciliation_preserves_matches_until_text_changes(self):
        from proposal_engine.response_check import check_responses

        rows, audit = self.catalogue([document(1, 'Scope.pdf', [
            'The contractor shall deliver the electrical survey report in PDF within 5 working days.',
            'The contractor shall provide inspection records after contract award.',
            'The contractor shall submit a company profile.',
        ])])
        from apps.sales.tender_requirement_intelligence import reconcile_analysis
        reconcile_analysis(rows, {'matrix': [{'id': rows[2]['id'], 'source': 'Scope.pdf', 'page': 3,
                                              'evidence_needed': ['Company profile']}]}, [])
        content = {'sections': [], 'build_meta': {'tailored': True}, 'requirement_matrix': rows,
                   'requirement_coverage': {}, 'requirement_normalization': {'audit': audit}}
        text = 'We will deliver the electrical survey report in PDF within 5 working days.'
        responses = check_responses(rows, {'method': [text]})
        update_matrix(content, {rows[0]['id']: {'method'}}, responses=responses)
        update_matrix(content, {rows[0]['id']: {'method'}}, content['compliance_matrix'])
        matrix = content['compliance_matrix']
        # A restatement of the requirement takes up its subject but says nothing of how: partly addressed.
        self.assertEqual([row['review_group'] for row in matrix], [
            'Partly addressed: approach incomplete', 'Post-award obligations', 'Company evidence review'])
        self.assertEqual(matrix[0]['response_excerpt'], text)
        self.assertFalse(any(row['release_resolved'] for row in matrix))
        with_approach = ('We will deliver the electrical survey report in PDF within 5 working days, after the lead '
                         'engineer checks each measurement against the site records.')
        update_matrix(content, {}, matrix, responses=check_responses(rows, {'method': [with_approach]}))
        self.assertEqual(content['compliance_matrix'][0]['review_group'], 'Draft responses awaiting verification')
        self.assertFalse(content['compliance_matrix'][0]['release_resolved'])
        update_matrix(content, {rows[0]['id']: {'method'}}, responses=responses)
        update_matrix(content, {rows[0]['id']: {'method'}}, content['compliance_matrix'])
        matrix = content['compliance_matrix']
        for replacement in ('7 working days', '5 calendar days'):
            responses = check_responses(rows, {'method': [text.replace('5 working days', replacement)]})
            update_matrix(content, {}, matrix, responses=responses)
            self.assertTrue(content['compliance_matrix'][0]['constraint_review'])
            self.assertEqual(content['compliance_matrix'][0]['response_excerpt'], '')
            self.assertEqual(sum(content['requirement_coverage']['unmatched_groups'].values()), len(rows))

    def test_placeholders_client_forms_and_opposite_meaning_do_not_answer(self):
        from proposal_engine.response_check import block_units, check_responses

        text = 'The contractor shall submit a pipeline inspection report in PDF.'
        units = block_units([{'type': 'paragraph', 'text': text, 'source': 'client_form'},
                             {'type': 'paragraph', 'text': 'Upload Document: pipeline inspection report in PDF.'},
                             {'type': 'paragraph', 'text': 'Submit the pipeline inspection report in PDF [Insert date].'}])
        self.assertEqual(units, [])
        for answer in (text.replace('shall', 'will not'), text.replace('PDF', 'DWG')):
            result = check_responses([{'id': 'one', 'requirement_text': text}], {'scope': [answer]})
            self.assertEqual(result['one']['sections'], [])
            self.assertTrue(result['one']['constraint_review'])

    config = {'sections': [{'key': 'method', 'title': 'Method', 'kind': 'authored', 'evidence_role': 'execution'},
                           {'key': 'quality', 'title': 'Quality', 'kind': 'authored', 'evidence_role': 'quality'}]}

    def catalogue(self, sources, packages=()):
        candidates, amendments, _ = extract_tender_requirements(sources, intelligence=True)
        indexed = apply_precedence(candidates, amendments, sources)
        return catalogue(indexed['active'], indexed['superseded'], self.config, packages, lambda row: True)

    def test_wrapped_clause_and_exact_source_page(self):
        rows, audit = self.catalogue([document(1, 'Governing SOW.pdf', [
            '4.2 Technical requirements\nThe contractor shall provide a design and\nquality inspection report.',
            '4.3 Technical requirements\nThe contractor shall design the system to 1.5 bar.',
        ])])
        self.assertEqual(len(audit), 2)
        self.assertEqual(rows[0]['requirement_text'], 'The contractor shall provide a design and quality inspection report.')
        self.assertEqual(rows[0]['suggested_sections'], ['method', 'quality'])
        self.assertEqual([(row['page'], row['clause_location']) for row in rows], [(1, '4.2'), (2, '4.3')])
        self.assertIn('1.5 bar', rows[1]['requirement_text'])

    def test_wrapped_acronyms_and_sentence_endings_do_not_absorb_lists_or_pages(self):
        rows, audit = self.catalogue([document(1, 'Scope.pdf', [
            'The supplier shall check the\nCAD files for\nerrors. Each file must be issued at Rev A.\n'
            'The contractor shall inspect the equipment\ni. Submit a separate inspection record.',
            'and shall prepare an independent equipment register.',
        ])])
        self.assertEqual([r['requirement_text'] for r in rows[:2]], [
            'The supplier shall check the CAD files for errors.', 'Each file must be issued at Rev A.'])
        self.assertEqual(audit[1]['outcome'], 'validated')
        self.assertEqual(rows[2]['requirement_text'], 'The contractor shall inspect the equipment')
        self.assertEqual(rows[-1]['page'], 2)

    def test_optional_services_and_client_requests_are_not_firm_commitments(self):
        rows, _ = self.catalogue([document(1, 'Scope.pdf', [
            'An optional inspection report is available for the pump package.',
            'The owner may request an additional electrical inspection report.',
            'The contractor shall prepare a report for all installed pumps.',
        ])])
        self.assertEqual([row['applicability'] for row in rows], ['optional', 'conditional', 'mandatory'])
        self.assertTrue(all(row['release_required'] for row in rows))

    def test_same_clause_duplicate_keeps_provenance_but_units_and_conditions_stay_distinct(self):
        path = 'SOW/Package SOW.pdf'
        rows, audit = self.catalogue([document(1, path, [
            '3.1 Resources and design\nIf approved, the contractor shall design P11111 and P22222 to 1.5 bar.\n'
            'If approved, the contractor shall design P11111 and P22222 to 1.5 bar.\n'
            'If approved, the contractor shall design P11111 and P22222 to 15 bar.\n'
            'The contractor shall provide the',
        ])], [{'key': 'P11111', 'items': [{'source_path': path}]}, {'key': 'P22222', 'items': []}])
        self.assertEqual([row['outcome'] for row in audit], ['validated', 'duplicate', 'validated', 'incomplete_fragment'])
        self.assertEqual(rows[0]['package_keys'], ['P11111', 'P22222'])
        self.assertEqual(rows[0]['applicability'], 'conditional')
        self.assertEqual(len(rows[0]['source_references']), 2)
        self.assertTrue(rows[2]['release_required'])

    def test_reference_directive_and_superseded_clause_remain_auditable(self):
        rows, audit = self.catalogue([
            document(1, 'Scope of Work.pdf', ['3.1 Requirements\nThe contractor shall prepare a verification report.']),
            document(2, 'Tender Bulletin 2.pdf', ['Clause 3.1 is replaced. The contractor shall prepare a survey report.']),
            document(3, 'Attachment/AGES-03.pdf', ['Cables shall be installed on dedicated trays.']),
        ])
        self.assertEqual([row['outcome'] for row in audit], ['validated', 'reference_applicability_pending', 'superseded'])
        self.assertEqual(len(rows), 1)
        self.assertIn('survey report', rows[0]['requirement_text'])

    def test_mapping_cannot_publish_and_review_is_invalid_after_return(self):
        rows, audit = self.catalogue([document(1, 'Scope of Work.pdf', [
            'The contractor shall provide a report describing design verification within 5 working days.',
        ])])
        rid = rows[0]['id']
        section = {'key': 'method', 'title': 'Method', 'kind': 'authored', 'approved': True,
                   'requirement_review_basis': 'issued-approval', 'paragraphs': [
                       {'id': 'p1', 'kind': 'reviewer', 'text': 'Rejlers will issue a design verification report within 5 working days.'}]}
        content = {'sections': [section], 'requirement_matrix': rows, 'requirement_coverage': {},
                   'requirement_normalization': {'audit': audit}}

        def validation():
            return validate_publication([section], content['compliance_matrix'], [], requirement_ids={rid},
                                        evidence_ids=set(), requirements=rows, build_findings=[],
                                        section_titles=[('method', 'Method')], rft_driven=True, tender_intelligence=True)

        update_matrix(content, {rid: {'method'}})
        self.assertEqual(content['requirement_coverage']['mapped_requirements'], 1)
        self.assertEqual(content['requirement_coverage']['substantively_addressed'], 0)
        self.assertFalse(validation()['ready'])
        review = {'reviewer_id': '1', 'section_key': 'method', 'section_basis': 'issued-approval',
                  'note': 'Compared the signed design commitment to the tender.',
                  'disposition': 'proposal_content', 'basis': 'p1'}
        update_matrix(content, {}, [{'requirement_id': rid, 'review': review}])
        self.assertTrue(validation()['ready'])
        paragraph = section['paragraphs'][0]
        original = paragraph['text']
        paragraph['text'] = original.replace('5 working', '8 calendar')
        self.assertFalse(validation()['ready'])
        update_matrix(content, {}, content['compliance_matrix'])
        self.assertFalse(content['compliance_matrix'][0]['release_resolved'])
        paragraph['text'] = original
        update_matrix(content, {}, [{'requirement_id': rid, 'review': review}])
        self.assertTrue(validation()['ready'])
        section['requirement_review_basis'] = 'new-approval'
        update_matrix(content, {}, content['compliance_matrix'])
        self.assertEqual(content['requirement_coverage']['substantively_addressed'], 0)
        self.assertFalse(validation()['ready'])

    def test_package_deliverables_can_continue_on_next_page(self):
        docs = {'scope.pdf': [
            {'id': 'T1', 'location': 'Page 16', 'text': '7.0\nDELIVERABLE LIST\nMinimum outputs include:'},
            {'id': 'T2', 'location': 'Page 17', 'text': '7.1\nHSE\n▪\nProject HSE Plan\n▪\nHydraulic Calculation Report'},
            {'id': 'T3', 'location': 'Page 18', 'text': '8.0\nOTHER REQUIREMENTS\n▪\nManagement report'},
        ]}
        rows, citations, headings = _recover_deliverables(docs, {'HSE': r'\bHSE\b'})
        self.assertIn(['1', 'Project HSE Plan', ''], rows)
        self.assertIn(['1', 'Hydraulic Calculation Report', ''], rows)
        self.assertNotIn('Management report', [row[1] for row in rows])
        self.assertEqual(citations, ['T2'])
        self.assertEqual(headings[0]['location'], 'Page 16')
