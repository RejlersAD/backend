"""DEC-TP-004 tailored no-AI writer. Invented tender values only (no client documents or tender text)."""
from django.test import SimpleTestCase

from apps.sales.tailored_authoring import (
    ANSWER_WRITERS, REFERENCE_LIST, addressee, deliverables_blocks, item_name, method_for, new_state,
    official_title, quantity_values, reference_kind, tailored_letter, tailored_section, tender_values, tidy_heading, upload_pages)
from proposal_engine.registers import deliverable_packages

ANALYSIS = {
    'classification': {'work_type': {'value': 'drafting'}, 'contract_type': {'value': 'call_off', 'evidence': []}},
    'fields': {'client': [{'value': 'NWP'}]},
    'governing': {'review_cycle': {'value': '10 working days'}, 'duration': {'value': '2 years'}},
    'client_contact': {'legal_name': 'Northwind Petrochemicals (NWP) W.L.L.',
                       'address': {'value': 'P.O. Box 1234, Harbour Road, Port Town'},
                       'contact': {'value': 'Alex Morgan', 'position': 'Contracts Lead'}},
    'quantity_tables': [{'total': 60, 'columns': {'Format Group Native CAD': 40, 'Scanned Image': 20},
                         'unverified': []}],
}
FACTS = {'client': 'NWP'}


def section(title, number='5', handler=None, parts=None, evidence=None, kind='authored'):
    return {'key': f'rft-{number}', 'number': number, 'title': title, 'handler': handler, 'kind': kind,
            'evidence': evidence or [], 'parts': parts if parts is not None else [{'key': f'rft-{number}-text',
                                                                                    'heading': title.upper()}]}


def texts(blocks):
    out = []
    for block in blocks:
        out.append(str(block.get('text') or ''))
        out += [str(item) for item in block.get('items') or []]
        out += [str(column) for column in block.get('columns') or []]
        out += [str(cell) for row in block.get('rows') or [] for cell in row]
    return ' '.join(out)


class HeadingTests(SimpleTestCase):
    def test_capitalised_title_prints_as_the_tender_writes_it(self):
        self.assertEqual(tidy_heading('COMPANY PROFILE WITH CHART IN GCC', 'Company profile with chart in GCC', 'NWP'),
                         'Company profile with chart in GCC')

    def test_defined_term_company_becomes_the_client_and_long_capitals_are_written_normally(self):
        self.assertEqual(tidy_heading('DRAWINGS ISSUED BY COMPANY TO THE CONTRACTOR',
                                      'Drawings issued by COMPANY to the CONTRACTOR', 'NWP'),
                         'Drawings issued by NWP to the Contractor')

    def test_sub_heading_in_sentence_case_keeps_acronyms_and_numerals(self):
        self.assertEqual(tidy_heading('APPENDIX II – LIST OF HSE DELIVERABLES', 'HSE deliverables', 'NWP'),
                         'Appendix II – list of HSE deliverables')


class UploadPageTests(SimpleTestCase):
    def test_checklist_shows_only_requests_still_open_after_render(self):
        from apps.sales.tailored_authoring import requirement_trace
        from proposal_engine.submission_document import matching_request

        titles = ['ISO 9001 certificate', 'ISO 14001 certificate']
        self.assertIsNone(matching_request(titles, 'ISO certificate.pdf'))
        self.assertEqual(matching_request(titles, 'ISO 9001 certificate.pdf'), titles[0])
        cfg = {'sections': [{'kind': 'evidence', 'number': '3', 'key': 'certs', 'title': 'Certificates'}]}
        drafted = {'certs': {'blocks': [{'type': 'paragraph', 'source': 'generated', 'text': f'Upload the {t}'}
                                        for t in titles]}}
        attached = {'certs': [{'name': 'ISO 9001 certificate.pdf'}]}
        row = requirement_trace(cfg, drafted, attached, [{'key': 'certs', 'title': titles[1]}])[0]
        self.assertEqual(row['missing_documents'], titles[1:])
        self.assertEqual(row['status'], 'missing_document')

    def placeholder(self):
        return [{'type': 'part', 'text': 'X'}, {'type': 'placeholder', 'text': '[Company evidence to be inserted: x]'}]

    def test_missing_document_prints_upload_line_in_normal_case(self):
        blocks = upload_pages(section('Copy of valid trade licence', '2', evidence=['Copy of valid trade licence']),
                              self.placeholder(), new_state(), FACTS)
        self.assertIn('Upload the Copy of valid trade licence', texts(blocks))
        self.assertTrue(all(block.get('keep_case') for block in blocks if block['type'] == 'part'))

    def test_a_document_asked_for_twice_is_requested_once(self):
        state = new_state()
        first = upload_pages(section('Resumes of the team', '7', evidence=['Resumes of the team', 'Interview results']),
                             self.placeholder(), state, FACTS)
        second = upload_pages(section('Submission of resumes of the team', '12',
                                      evidence=['Submission of resumes of the team', 'Interview results']),
                              self.placeholder(), state, FACTS)
        self.assertEqual(texts(first).count('Upload the'), 2)
        self.assertNotIn('Upload the', texts(second))
        self.assertIn('See item 7 (Interview results).', texts(second))

    def test_reference_list_page_is_printed_once_on_its_own_page(self):
        state = new_state()
        blocks = upload_pages(section('To provide another list of experience in the region', '9',
                                      evidence=['To provide another list of experience in the region']),
                              self.placeholder(), state, FACTS)
        again = upload_pages(section('Reference list of similar work', '10', evidence=['Reference list']),
                             self.placeholder(), state, FACTS)
        self.assertIn(f'Upload the {REFERENCE_LIST}', texts(blocks))
        self.assertIn('Upload the list of experience in the region', texts(blocks))
        self.assertIn({'type': 'paragraph', 'text': '\f'}, blocks)
        self.assertNotIn(REFERENCE_LIST, texts(again))

    def test_item_name_drops_the_request_verb(self):
        self.assertEqual(item_name('Bidder to provide the CONTRACTOR organisation chart'), 'Contractor organisation chart')


class LetterTests(SimpleTestCase):
    def test_addressee_is_the_tender_contact_full_name_and_address(self):
        self.assertEqual(addressee(ANALYSIS, 'NWP'), 'Alex Morgan, Contracts Lead\nNorthwind Petrochemicals (NWP) W.L.L.\n'
                                                     'P.O. Box 1234, Harbour Road, Port Town')
        self.assertEqual(tailored_letter(ANALYSIS)[0], 'Dear Alex Morgan,')

    def test_no_contact_named_prints_an_insert_field(self):
        self.assertEqual(addressee({}, 'NWP'), '[Insert contact name]\nNWP\n[Insert client address]')
        self.assertEqual(tailored_letter({})[0], 'Dear Sir or Madam,')

    def test_form_placeholder_and_unrelated_legal_name_are_not_an_addressee(self):
        found = {'client_contact': {'legal_name': 'Deliverable Phase Remark', 'contact': {'value': '[insert]'}}}
        self.assertEqual(addressee(found, 'NWP'), '[Insert contact name]\nNWP\n[Insert client address]')
        self.assertEqual(tailored_letter(found)[0], 'Dear Sir or Madam,')

    def test_stray_word_contractor_address_and_other_legal_name_are_not_used(self):
        found = {'client_contact': {'legal_name': 'Northwind Group (NWG)', 'contact': {'value': 'extensive'},
                                    'address': {'value': 'MAIN CONTRACTOR, Example Builders LLC, P.O. Box 1'}}}
        self.assertEqual(addressee(found, 'Northwind Onshore'),
                         '[Insert contact name]\nNorthwind Onshore\n[Insert client address]')
        self.assertEqual(tailored_letter(found)[0], 'Dear Sir or Madam,')
        self.assertEqual(tailored_letter({'client_contact': {'contact': {'value': 'Mr. Morgan'}}})[0], 'Dear Mr. Morgan,')

    def test_body_repeats_no_contact_details_from_the_letter_heading(self):
        body = ' '.join(tailored_letter(ANALYSIS, {'name': 'Rejlers', 'contact_email': 'bids@example.com',
                                                   'telephone': '01 234 5678'}))
        self.assertNotIn('bids@example.com', body)
        self.assertNotIn('01 234 5678', body)
        self.assertEqual(tailored_letter(ANALYSIS)[-1], 'Yours sincerely,')

    def test_letter_names_this_tenders_own_items(self):
        sections = [section('SITE SURVEY METHOD', '1'), section('Drawing checks', '2'),
                    section('Forms', '3', handler='tender_forms', kind='form'), section('Licence', '4', kind='evidence')]
        body = ' '.join(tailored_letter(ANALYSIS, {'name': 'Rejlers'}, sections))
        self.assertIn("Site survey method, Drawing checks, Forms and Licence", body)
        self.assertNotIn('completed', body)
        sections += [section('Other', str(n)) for n in range(5, 9)]
        sections += [section('Preliminary', 'F1'), section('Child', '3.a')]
        self.assertIn('8 main technical submission items', ' '.join(tailored_letter(ANALYSIS, {}, sections)))
        self.assertNotIn('it answers', ' '.join(tailored_letter(ANALYSIS, {'name': 'Rejlers'}, [])))

    def test_official_title_is_the_verified_tender_title(self):
        analysis = {'fields': {'title': [{'value': 'Two-year call-off for   drafting services', 'verified': True}]}}
        self.assertEqual(official_title(analysis), 'Two-year call-off for drafting services')
        self.assertIsNone(official_title({'fields': {'title': [{'value': 'Unchecked title text', 'verified': False}]}}))
        self.assertIsNone(official_title({}))
        self.assertEqual(official_title(analysis, 'Drafting services call-off'), 'Two-year call-off for drafting services')
        self.assertIsNone(official_title({'fields': {'title': [{'value': 'Head, Procurement Department', 'verified': True}]}},
                                         'Drafting services call-off'))

    def test_reference_kind_follows_the_tender_wording(self):
        self.assertEqual(reference_kind({'fields': {'reference': [{'value': 'A1-22', 'excerpt': 'Tender No.: RFQ # A1-22'}]}}),
                         'RFQ')
        self.assertIsNone(reference_kind({'fields': {'reference': [{'value': 'A1-22', 'excerpt': 'Tender A1-22'}]}}))
        self.assertIsNone(reference_kind({}))


class SectionWritingTests(SimpleTestCase):
    def test_scope_advice_is_not_printed_as_a_rejlers_commitment(self):
        from apps.sales.tailored_authoring import package_scope_blocks

        package = {'number': 1, 'title': 'Inspection', 'scope': {
            'background': [], 'objectives': [],
            'work': [
                {'text': 'The CONTRACTOR shall inspect the storage tanks.', 'answers': ['R1']},
                {'text': 'The CONTRACTOR should also survey the nearby pipe racks.', 'answers': ['R2']},
                {'text': 'NWP shall provide access to the tank area.', 'answers': ['R3']},
            ],
            'interfaces': [], 'deliverables': [], 'periods': [],
        }}
        blocks = package_scope_blocks(package, {'client': 'NWP'}, ('work',))
        self.assertEqual(blocks[0]['items'], ['Inspect the storage tanks'])
        self.assertEqual(blocks[1]['text'], 'Recommendations stated in the tender:')
        self.assertEqual(blocks[1]['items'], ['The tender recommends that Rejlers also survey the nearby pipe racks.'])
        self.assertNotIn('NWP shall provide access', texts(blocks))

    def test_promotional_client_context_is_not_printed_as_a_project_objective(self):
        from apps.sales.tailored_authoring import package_scope_blocks

        package = {'number': 1, 'title': 'Transformation', 'scope': {
            'background': [], 'objectives': [
                {'text': 'NWP is a world-class regional energy operator established in 1998.', 'answers': ['O1']},
                {'text': 'Design and implement a standardized ERP template across the organization.', 'answers': ['O2']},
            ], 'work': [], 'interfaces': [], 'deliverables': [], 'periods': [],
        }}
        blocks = package_scope_blocks(package, {'client': 'NWP'}, ('objectives',))
        body = texts(blocks)
        self.assertNotIn('world-class', body)
        self.assertIn('Design and implement a standardized ERP template', body)
        self.assertEqual(blocks[0]['answers'], ['O2'])

    def test_methodology_is_grouped_from_tender_actions_and_excludes_client_duties(self):
        from apps.sales.tailored_authoring import tender_method_rows

        package = {'number': 4, 'title': 'Electrical upgrade', 'scope': {'work': [
            {'text': 'The CONTRACTOR shall survey the existing switchboards.', 'answers': ['R1']},
            {'text': 'The CONTRACTOR shall update the single-line diagrams.', 'answers': ['R2']},
            {'text': 'The CONTRACTOR shall submit the checked drawings for review.', 'answers': ['R3']},
            {'text': 'NWP shall provide access to the operating plant.', 'answers': ['R4']},
        ]}}
        rows, answers = tender_method_rows({'client': 'NWP', 'packages': [package]})
        body = ' '.join(str(cell) for row in rows for cell in row)
        self.assertIn('Electrical upgrade', body)
        self.assertIn('Survey the existing switchboards', body)
        self.assertIn('Update the single-line diagrams', body)
        self.assertNotIn('provide access', body)
        self.assertEqual(set(answers), {'R1', 'R2', 'R3'})

    def test_deliverable_register_preserves_format_timing_and_issue_revision(self):
        from apps.sales.tailored_authoring import package_deliverables

        package = {'scope': {'deliverables': [
            {'text': 'The CONTRACTOR shall submit the as-built drawings in native DWG and PDF format at Revision A.',
             'answers': ['D1']},
            {'text': 'Monthly progress report shall be issued within 5 working days.',
             'answers': ['D2']},
        ]}}
        rows, answers, from_scope = package_deliverables(package, {}, {'client': 'NWP'})
        self.assertTrue(from_scope)
        self.assertIn('Format: native, DWG, PDF', rows[0][2])
        self.assertIn('Revision A', rows[0][2])
        self.assertIn('Monthly', rows[1][2])
        self.assertIn('within 5 working days', rows[1][2])
        self.assertEqual(answers, ['D1', 'D2'])

    def test_schedule_and_qa_checks_are_linked_to_actual_deliverables(self):
        from apps.sales.tailored_authoring import quality_blocks, schedule_blocks

        method = method_for(ANALYSIS)
        values = tender_values(ANALYSIS, FACTS)
        values['packages'] = [{'number': 1, 'title': 'Drawings', 'scope': {'deliverables': [
            {'text': 'The CONTRACTOR shall submit as-built drawings in native DWG and PDF.', 'answers': ['D1']},
        ]}}]
        schedule = next(block for block in schedule_blocks(method, values) if block.get('proposed_durations'))
        self.assertIn('Predecessor / start trigger', schedule['columns'])
        self.assertIn('Previous stage output:', str(schedule['rows'][1]))
        quality = quality_blocks(method, values)
        checks = next(block for block in quality if block.get('columns', [None])[0] == 'Tender deliverable')
        self.assertIn('As-built drawings', str(checks['rows']))
        self.assertIn('Check print', str(checks['rows']))
        self.assertEqual(checks['answers'], ['D1'])

    def test_repeated_work_preserves_citations_and_distinct_dimensions(self):
        from apps.sales.tailored_authoring import package_scope_blocks

        work = [{'text': f'The CONTRACTOR shall verify {size} mm clearances.', 'answers': [ref]}
                for size, ref in [('1.5', 'first'), ('1.5', 'second'), ('15', 'third')]]
        block, = package_scope_blocks({'scope': {'work': work}}, {'client': 'NWP'}, ('work',))
        self.assertEqual(block['items'], ['Verify 1.5 mm clearances', 'Verify 15 mm clearances'])
        self.assertEqual(block['answers'], ['first', 'second', 'third'])

    def test_transfer_milestone_requires_same_source_and_clause(self):
        from apps.sales.tailored_authoring import _scope_responses

        transfer = dict(id='files', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                        source_id=2, page=4, clause_location='3.1',
                        requirement_text='After final drawing approval, the document and drawing files shall be '
                                         'transferred to NWP using the approved media specified by NWP.')
        record = dict(transfer, id='record', requirement_text='All schedules and indexes shall then be updated '
                                                             'to record completion of this milestone.')
        self.assertIn('transfer_record', _scope_responses([transfer, record], 'NWP'))
        for change in (dict(page=5), dict(source_id=3), dict(clause_location='3.2'), dict(superseded_by=['new'])):
            self.assertNotIn('transfer_record', _scope_responses([dict(transfer, **change), record], 'NWP'))

    def test_review_preserves_revision_recipient_and_conditional_record_access(self):
        from apps.sales.tailored_authoring import _scope_responses

        issue = dict(id='issue', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                     requirement_text='Documents and drawings issued at Revision C for final NWP approval must '
                                      'be submitted to NWP for review and approval.')
        records = dict(issue, id='records', applicability='conditional', requirement_text=(
            'Complete quality records, review checklists, revision history and verification reports '
            'must be maintained and made available for NWP review on request.'))
        responses = _scope_responses([issue, records], 'NWP')
        self.assertIn('revision C', responses['issue_review']['text'])
        self.assertIn('on request', responses['qa_access']['text'])
        self.assertFalse(_scope_responses([issue, records], 'Another'))

    def test_access_notice_is_bound_to_recipient_duration_and_purpose(self):
        from apps.sales.tailored_authoring import _scope_responses, check_responses

        row = dict(id='access', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                   requirement_text='The supplier must notify NWP at least 4 working days in advance of '
                                    'lifting equipment required for inspections.')
        self.assertFalse(_scope_responses([row], 'Other'))
        self.assertFalse(_scope_responses([dict(row, amended_by_authority=['reply'])], 'NWP'))
        block = _scope_responses([row], 'NWP')['advance_access']
        self.assertIn('at least 4 working days', block['text'])
        self.assertIn('lifting equipment', block['text'])
        draft = {'access': {'blocks': [block]}}
        self.assertEqual(check_responses([row], draft, {}, client='NWP')['access']['sections'], ['access'])
        block['text'] = block['text'].replace('4 working days', '2 working days')
        self.assertTrue(check_responses([row], draft, {}, client='NWP')['access']['constraint_review'])

    def test_recovery_reporting_keeps_trigger_and_stop_conditions(self):
        from apps.sales.tailored_authoring import _scope_responses

        row = dict(id='progress', candidate_outcome='validated', source_role='scope', applicability='conditional',
                   requirement_text='If schedule delay occurs, daily reports must be submitted until the '
                                    'project returns to schedule or a revised schedule is agreed.')
        response = _scope_responses([row])['recovery']['text']
        self.assertIn('If the programme slips', response)
        self.assertIn('daily recovery reports', response)
        self.assertIn('back on schedule or a revised programme is agreed', response)
        self.assertFalse(_scope_responses([dict(row, applicability='optional')]))
        self.assertFalse(_scope_responses([dict(row, requirement_text='If instructed, staff must attend training.')]))

    def test_discipline_approval_overrides_method_and_revision_specific_formats_are_retained(self):
        from apps.sales.tailored_authoring import document_control_blocks, quality_blocks, resources_blocks

        rows = [dict(id=str(i), candidate_outcome='validated', source_role='scope', applicability='mandatory',
                     requirement_text=text) for i, text in enumerate([
            'Qualified senior discipline designers or engineers must check each deliverable and senior discipline '
            'engineers must approve it before submission to NWP.',
            'Drawings issued to NWP at revision C must include hard copy prints, native files and PDF files.',
        ])]
        values = tender_values(ANALYSIS, {**FACTS, '_requirements': rows})
        method = method_for(ANALYSIS)
        review = str(quality_blocks(method, values) + resources_blocks(method, values)).lower()
        self.assertIn('senior discipline engineer', review)
        self.assertNotIn('lead engineer approval', review)
        self.assertNotIn('{drawing_approver}', review)
        issue = next(b for b in document_control_blocks(method, values) if b.get('answers') == ['1'])
        self.assertIn('revision C', issue['text'])
        self.assertIn('PDF', issue['text'])
        self.assertEqual(tender_values(ANALYSIS, FACTS)['drawing_approver'], 'lead engineer')

    def test_personnel_timing_is_bound_to_the_trigger_and_consistent_numbers(self):
        from apps.sales.tailored_authoring import _scope_responses, check_responses

        row = dict(id='start', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                   requirement_text='Selected staff must report for duty within five (5) working days '
                                    'after interview results are confirmed.')
        block = _scope_responses([row])['start']
        self.assertIn('5 working days', block['text'])
        self.assertIn('interview results', block['text'])
        draft = {'team': {'blocks': [block]}}
        self.assertEqual(check_responses([row], draft, {})['start']['sections'], ['team'])
        block['text'] = block['text'].replace('working', 'calendar')
        self.assertFalse(check_responses([row], draft, {})['start']['sections'])
        for change in ({'applicability': 'conditional'}, {'client_responsibility': True},
                       {'requirement_text': row['requirement_text'].replace('(5)', '(7)')}):
            self.assertFalse(_scope_responses([{**row, **change}]))

    def test_handover_uses_named_recipient_and_keeps_conflicting_versions_open(self):
        from apps.sales.tailored_authoring import _scope_responses

        row = dict(id='transfer', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                   requirement_text='After final drawing approval, document and drawing files must be transferred '
                                    'to Northwind using approved media specified by Northwind.')
        self.assertFalse(_scope_responses([row], 'Other client'))
        duties = _scope_responses([row], 'Northwind')
        self.assertIn('After final drawing approval', duties['transfer']['text'])
        versions = [dict(row, id=str(year), requirement_text=f'CAD files must be saved in a licensed version of '
                         f'DesignCAD {year} or later.') for year in (2022, 2024)]
        self.assertIn('DesignCAD 2022 or later', _scope_responses(versions[:1])['cad_version']['text'])
        self.assertFalse(_scope_responses(versions))

    def test_scope_matches_require_both_sentences_and_preserve_constraints(self):
        from apps.sales.tailored_authoring import _scope_responses, check_responses

        row = dict(id='r', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                   requirement_text='Revision clouds must remain during review and be removed at final issue.')
        report = dict(row, id='p', requirement_text='Weekly reports must include progress and performance '
                      'monitoring. Daily reports may use a simplified format.')
        rows = [row, report]
        blocks = _scope_responses(rows)
        draft = {'plan': {'blocks': list(blocks.values())}}
        matches = check_responses(rows, draft, {})
        self.assertEqual(matches['r']['sections'], ['plan'])
        self.assertEqual(matches['p']['sections'], ['plan'])
        blocks['revision']['text'] = 'Revision clouds will remain during review and at final issue.'
        blocks['reporting']['text'] = blocks['reporting']['text'].replace('Weekly', 'Monthly')
        self.assertTrue(all(not m['sections'] for m in check_responses(rows, draft, {}).values()))
        deadline = dict(report, requirement_text=report['requirement_text'] + ' Submit within 2 days.')
        draft['plan']['blocks'] = list(_scope_responses([deadline]).values())
        self.assertTrue(check_responses([deadline], draft, {})['p']['constraint_review'])

    def test_reporting_uses_scope_frequency_and_does_not_choose_between_competing_duties(self):
        from apps.sales.tailored_authoring import _scope_responses

        row = dict(id='a', candidate_outcome='validated', source_role='scope', applicability='mandatory',
                   requirement_text='Quarterly reports must cover monitoring of performance and progress.')
        response = _scope_responses([row])['reporting']
        self.assertIn('Quarterly', response['text'])
        self.assertEqual(response['answers'], ['a'])
        self.assertFalse(_scope_responses([dict(row, applicability='optional')]))
        self.assertFalse(_scope_responses([dict(row, amended_by_authority=['Clarification'])]))
        other = dict(row, id='b', requirement_text=row['requirement_text'].replace('Quarterly', 'Weekly'))
        self.assertFalse(_scope_responses([row, other]))

    def test_clarification_links_require_all_current_decision_text(self):
        from apps.sales.tailored_authoring import check_responses, clarification_controls

        row = dict(id='req', client_answer=True, authority_rank={'tier': 4, 'number': 1, 'date': ''},
                   requirement_text='The owner may request staff for up to six weeks per year. '
                                    'There is no guarantee of minimum demand.')
        blocks = [{'type': 'paragraph', 'text': c['text'], 'answers': ['req']}
                  for c in clarification_controls([row]).values()]
        draft = {'work': {'blocks': blocks}}
        self.assertEqual(len(blocks), 2)
        self.assertEqual(check_responses([row], draft, {})['req']['sections'], ['work'])
        blocks[1]['text'] = 'A minimum volume of work is guaranteed.'
        self.assertFalse(check_responses([row], draft, {})['req']['sections'])

    def test_reviewed_claims_are_checked_against_the_latest_reply_in_both_formats(self):
        from apps.sales.tailored_authoring import clarification_controls, technical_output_issues

        def reply(number, text):
            return dict(id=str(number), client_answer=True, requirement_text=text,
                        authority_rank={'tier': 4, 'number': number, 'date': ''})

        replies = [reply(n, f'Owner may request additional staff for up to {n} weeks per year.') for n in (2, 4)]
        controls = clarification_controls(replies)
        self.assertEqual(controls['annual_staff']['answers'], ['4'])
        self.assertFalse(technical_output_issues(replies, {'PDF': controls['annual_staff']['text']}))
        wrong = technical_output_issues(replies, {'PDF': 'Deploy staff for 4 weeks per year.',
                                                 'Word': controls['annual_staff']['text']})
        self.assertTrue(any('fixed annual' in issue for issue in wrong))
        self.assertFalse(any('Word' in issue for issue in wrong))
        replies.append(reply(4, 'Owner may request additional staff for up to five weeks per year.'))
        self.assertEqual(clarification_controls(replies)['annual_staff']['text'], '')

    def test_register_retains_late_outputs_and_shared_name_prefixes(self):
        from apps.sales.tailored_authoring import package_deliverables

        output = 'Commissioning record for the electrical control and monitoring system '
        scope = {'deliverables': [{'text': output + str(i), 'answers': [i]} for i in range(26)]}
        rows, answers, _ = package_deliverables({'scope': scope}, {}, {'client': 'Operator'})
        self.assertEqual(len(rows), 26)
        self.assertIn(25, answers)

    def test_confirmation_is_never_stated_without_a_person(self):
        outcome = tailored_section(section('Confirm compliance with the site rules', handler='confirmation'),
                                   ANALYSIS, FACTS, {}, new_state())
        self.assertNotIn('complies in full', texts(outcome['blocks']))
        self.assertIn('[Insert the confirmation', texts(outcome['blocks']))
        self.assertIn('COMPLIANCE_TO_CONFIRM', {item['code'] for item in outcome['findings']})

    def test_draft_method_is_flagged_and_text_comes_from_the_method(self):
        outcome = tailored_section(section('Project execution plan', handler='execution'), ANALYSIS, FACTS, {}, new_state())
        body = texts(outcome['blocks'])
        self.assertIn('METHOD_NOT_APPROVED', {item['code'] for item in outcome['findings']})
        self.assertIn('NWP', body)
        self.assertIn('10 working days', body)
        self.assertIn('Estimated quantities', body)
        # The approval status is on the review screen only (RADAI_PROPOSAL_RULES §8).
        self.assertNotIn('Approval Required', body)
        self.assertNotIn('Draft:', body)
        self.assertTrue(outcome['blocks'][0].get('draft_mark'))

    def test_method_lines_for_work_the_tender_never_mentions_are_left_out(self):
        facts = {**FACTS, '_tender_text': 'Update the plant drawings to the as-built condition.'}
        with_scope = texts(tailored_section(section('Project execution plan', handler='execution'),
                                            ANALYSIS, facts, {}, new_state())['blocks'])
        self.assertNotRegex(with_scope, r'\bHAZOP\b')
        from apps.sales.tailored_authoring import _within_tender_scope

        blocks = [{'type': 'heading', 'level': 2, 'text': 'Safety studies'},
                  {'type': 'bullets', 'text': '', 'items': ['Run the HAZOP workshop']},
                  {'type': 'heading', 'level': 2, 'text': 'Drawings'},
                  {'type': 'table', 'rows': [['Survey', 'Walk the site'], ['Review', 'HAZID actions']]}]
        kept, dropped = _within_tender_scope(blocks, 'drawing survey tender')
        self.assertEqual(dropped, 2)
        self.assertEqual([b.get('text') for b in kept if b['type'] == 'heading'], ['Drawings'])
        self.assertEqual(kept[-1]['rows'], [['Survey', 'Walk the site']])

    def test_text_printed_under_an_earlier_item_becomes_a_pointer(self):
        state = new_state()
        first = tailored_section(section('Quality assurance and control', '20', handler='quality'), ANALYSIS, FACTS, {}, state)
        later = tailored_section(section('Project deliverables', '27', handler='deliverables'), ANALYSIS, FACTS, {}, state)
        self.assertIn('Engineering review and approval', texts(first['blocks']))
        body = texts(later['blocks'])
        self.assertNotIn('Engineering review and approval', body)
        self.assertIn('For the engineering review and approval, see item 20.', body)

    def test_items_the_method_answers_are_written_not_left_as_inserts(self):
        for title, expected in (('Clear mobilization plan from award', 'Days after award'),
                                ('Available software list and plotters', 'Software / tool'),
                                ('Verification of existing capacity and resources', 'Responsibility'),
                                ('Assumption list', 'assumptions')):
            outcome = tailored_section(section(title, handler='bid_input'), ANALYSIS, FACTS, {}, new_state())
            self.assertIn(expected, texts(outcome['blocks']), title)
        self.assertGreaterEqual(len(ANSWER_WRITERS), 4)

    def test_other_items_are_an_insert_field_with_a_finding(self):
        outcome = tailored_section(section('Owner details', handler='bid_input'), ANALYSIS, FACTS, {}, new_state())
        self.assertIn("[Insert Rejlers' response to item 5: Owner details]", texts(outcome['blocks']))

    def test_deliverables_fill_the_appendix_register(self):
        method = method_for(ANALYSIS)
        blocks = [{'type': 'part', 'text': 'APPENDIX II – LIST OF DELIVERABLES'},
                  *deliverables_blocks(method, tender_values(ANALYSIS, FACTS))]
        packages = deliverable_packages(blocks)
        self.assertEqual(len(packages), 1)
        self.assertEqual(len(packages[0]['rows']), len(method['deliverables']))


class GoverningStructureTests(SimpleTestCase):
    def test_an_email_named_rft_never_governs_the_section_order(self):
        from apps.sales.rft_structure import _governing

        def src(key, path, text):
            return {'source_key': key, 'source_path': path, 'source_name': path.rsplit('/', 1)[-1], 'folder': 'tender',
                    'chunks': [{'location': 'Page 1', 'text': text}], 'sha256': key}

        email = src('upload:e', '02_Tender/20270101 Client Email (RFT).msg', 'Please find the RFT documents attached.')
        tender = src('upload:p', '02_Tender/02_RFT/RFT Document.pdf', 'Request for Tender. Instructions to tenderers.')
        self.assertEqual(_governing([email, tender], None)['source_key'], 'upload:p')


class QuantityTests(SimpleTestCase):
    def test_quantities_come_from_the_quantity_table_without_its_group_label(self):
        values = quantity_values(ANALYSIS)
        self.assertEqual(values['quantity_rows'], [['Native CAD', '40'], ['Scanned Image', '20']])
        self.assertEqual(values['quantity_total'], '60')

    def test_no_table_read_is_an_insert_field(self):
        self.assertTrue(quantity_values({})['quantities'].startswith('[Insert'))

    def test_unchecked_or_competing_totals_and_conflicting_facts_stay_open(self):
        first = {'total': 5, 'columns': {'Native': 5}}
        second = {'total': 8, 'columns': {'Native': 8}}
        for tables in ([first, second], [{**first, 'unverified': [{'row': 2}]}]):
            self.assertEqual(quantity_values({'quantity_tables': tables})['quantity_rows'], [])
        analysis = {'needs_confirmation': ['duration', 'title'],
                    'fields': {'title': [{'verified': True, 'value': 'A previously stated title'}]}}
        self.assertIsNone(official_title(analysis))
        self.assertTrue(tender_values(analysis, {'completion_period': '12 months'})['duration'].startswith('[Insert'))


class ClientFormFillTests(SimpleTestCase):
    def test_form_choices_stay_open_after_filling_unrelated_text(self):
        from proposal_engine.submission_document import _unanswered_tables

        table = {'type': 'table', 'source': 'client_form', 'open_cells': 2,
                 'rows': [['1', 'Equipment checks', '', ''], ['1.1', 'Switch check', '☐ ☐ ☐', 'Reviewed']]}
        self.assertEqual(list(_unanswered_tables([table])), ['choice'])
        table['rows'] = [['Equipment check', 'Pass', 'Reviewed'], ['Headcount', '20', '22']]
        self.assertEqual(list(_unanswered_tables([table])), [])
        table['rows'] = [['1', 'Inspection records', '', '', '']]
        self.assertEqual(list(_unanswered_tables([table])), ['blank row'])
        table.update(columns=['Measure', 'Year N', 'Year N-1'], rows=[['Headcount', '20', '']])
        self.assertEqual(list(_unanswered_tables([table])), ['incomplete series'])

    def test_nested_form_requests_match_the_leaf_numbers_and_keep_effective_dates_open(self):
        from apps.sales.tender_analysis import form_requests
        from apps.sales.tailored_authoring import fill_form

        structure = {'sections': [{'number': '7', 'title': 'Complete the questionnaire', 'sub_parts': [
            {'label': 'a', 'title': 'Operations questionnaire'}, {'label': 'b', 'title': 'Company records'},
            {'label': 'c', 'title': 'Equipment checklist'}]}]}
        self.assertEqual(form_requests(structure), [('7.a', 'Operations questionnaire'), ('7.c', 'Equipment checklist')])
        blocks, count = fill_form([{'type': 'paragraph', 'text': 'From {{field:effective date}}'}],
                                  {}, {'submission_fields': {'issue_date': '30 June'}}, {})
        self.assertEqual(count, 1)
        self.assertEqual(blocks[0]['text'], 'From [Insert effective date]')

    def test_person_field_is_not_filled_with_company_name(self):
        from apps.sales.tailored_authoring import fill_form

        table = {'type': 'table', 'columns': [], 'open_cells': 2,
                 'rows': [['{{field:person of bidding contractor}}', '', '']]}
        blocks, count = fill_form([table], {}, {'company': {'name': 'Example Ltd'}}, {})
        self.assertEqual(count, 3)
        self.assertEqual(blocks[0]['rows'][0][0], '[Insert person of bidding contractor]')

    """A client form read as tables: the tender's own label lines never decide who signs."""
    CFG = {'company': {'name': 'Rejlers', 'signatory': 'A Person', 'signatory_title': ['Director'],
                       'office': {'address': 'P.O. Box 1, Port Town'}}}

    def test_label_table_naming_the_client_leaves_the_signing_table_to_the_bidder(self):
        from apps.sales.tailored_authoring import fill_form

        blocks = [{'type': 'heading', 'text': 'FORM OF RECEIPT', 'align': 'center', 'underline': True},
                  {'type': 'table', 'columns': ['', ''], 'header': False, 'label_value': True,
                   'rows': [['TO', 'NORTHWIND (NWP)'], ['TITLE', 'Contract for Drafting Services for NWP Plant']]},
                  {'type': 'table', 'columns': ['', ''], 'header': False, 'signing': True,
                   'rows': [['Signature', '{{field:Signature}}'], ['Name', '{{field:Name}}'],
                            ['On behalf of (Company)', '{{field:On behalf of (Company)}}'],
                            ['Fax number', '{{field:Fax number}}']]},
                  {'type': 'bullets', 'items': ['Return the form by {{field:date}}.']}]
        out, open_fields = fill_form(blocks, FACTS, self.CFG, ANALYSIS)
        self.assertEqual((out[0]['align'], out[0]['underline']), ('center', True))
        self.assertEqual([row[1] for row in out[2]['rows']],
                         ['[Insert authorised signatory signature]', 'A Person', 'Rejlers', '[Insert fax number]'])
        self.assertTrue(out[2]['keep_rows'])
        self.assertEqual(out[3]['items'], ['Return the form by [Insert date].'])
        self.assertEqual(open_fields, 1)   # the fax number