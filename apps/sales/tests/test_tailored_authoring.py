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

    APPROVED = ['Dear Sir,', 'Thank you for the opportunity to submit our Technical Proposal for {tender_title}.',
                'Example Engineering is a consulting firm.', 'We serve the process industries.',
                '{validity_sentence} We look forward to your feedback.', 'Yours sincerely,']

    def test_letter_keeps_the_approved_wording_and_adds_one_paragraph_on_this_tender(self):
        sections = [section('EXECUTION METHODOLOGY', '1'), section('Project organisation chart', '2'),
                    section('Quality plan', '3'), section('Forms', '4', handler='tender_forms', kind='form')]
        letter = tailored_letter(ANALYSIS, {'name': 'Example Engineering'}, sections, self.APPROVED, 'NWP')
        self.assertEqual(letter[0], 'Dear Alex Morgan,')
        self.assertEqual(letter[1], self.APPROVED[1])
        self.assertEqual(letter[2], 'Example Engineering is a consulting firm. We serve the process industries.')
        self.assertEqual(letter[3], 'This proposal sets out our approach and methodology, project organisation and '
                                    'resources and quality management, showing how we will meet the requirements of '
                                    'NWP over a contract period of 2 years.')
        self.assertEqual(letter[4:], self.APPROVED[4:])
        self.assertLessEqual(len(letter), 6)   # greeting, four body lines of the template, closing
        self.assertNotIn('submission items', ' '.join(letter))

    def test_compact_form_says_the_same_in_one_line_less_and_only_when_it_fits_two_lines(self):
        sections = [section('EXECUTION METHODOLOGY', '1'), section('Project organisation chart', '2'),
                    section('Quality plan', '3')]
        letter = tailored_letter(ANALYSIS, {}, sections, self.APPROVED, 'NWP', compact=True)
        self.assertEqual(letter[3], 'This proposal sets out our approach and methodology, project organisation and '
                                    'resources and quality management for NWP\'s 2-year contract.')
        self.assertEqual(letter[:3] + letter[4:], tailored_letter(ANALYSIS, {}, sections, self.APPROVED, 'NWP')[:3]
                         + tailored_letter(ANALYSIS, {}, sections, self.APPROVED, 'NWP')[4:])
        every = [section(title, str(n)) for n, title in enumerate(
            ['Understanding of the scope', 'Methodology', 'Organisation', 'Schedule', 'Quality', 'HSE plan',
             'Experience'], 1)]
        long = tailored_letter(ANALYSIS, {}, every, self.APPROVED, 'Northwind Petrochemicals Company', compact=True)
        self.assertIn('showing how we will meet', long[3])   # still three lines: the full form is kept

    def test_a_tall_letter_heading_is_recognised_from_the_addressee_and_subject(self):
        from proposal_engine.authored import tall_heading

        address = 'A Person, Contracts Lead\nExample Company W.L.L.\n' + 'Building 1, Street 2, Zone 3, ' * 3
        self.assertTrue(tall_heading({'addressee': address, 'tender_title': 'Three-year call-off contract for '
                                      'provision of design and drafting of as-built drawings in the complex'}))
        self.assertFalse(tall_heading({'addressee': 'A Person\nExample Company\nperson@example.com',
                                       'tender_title': 'Studies consultancy framework agreement'}))

    def test_letter_paragraph_states_no_unconfirmed_period_and_works_without_known_items(self):
        unsure = {**ANALYSIS, 'governing': {'duration': {'value': '3 months per year'}}}
        letter = tailored_letter(unsure, {}, [], self.APPROVED, 'NWP')
        self.assertEqual(letter[3], 'This proposal sets out how we will meet the requirements of NWP.')

    def test_ai_letter_paragraph_is_kept_and_braces_cannot_break_the_template(self):
        letter = tailored_letter(ANALYSIS, {}, [], self.APPROVED, 'NWP', scope='We set out our {plan} for NWP.')
        self.assertEqual(letter[3], 'We set out our {{plan}} for NWP.')
        self.assertEqual(letter[3].format(), 'We set out our {plan} for NWP.')

    def test_without_approved_wording_the_short_letter_is_written(self):
        letter = tailored_letter(ANALYSIS, {'name': 'Rejlers'})
        self.assertIn('Rejlers is pleased to submit its Technical Proposal for {tender_title}.', letter)
        self.assertIn('{validity_sentence}', letter)

    def test_missing_validity_is_an_open_field_in_a_tailored_proposal(self):
        from proposal_engine.authored import _validity_sentence

        self.assertIn('[Insert offer validity period]', _validity_sentence({'_tailored': True}))
        self.assertIn('120 days', _validity_sentence({'_tailored': True, 'validity_days': '120'}))
        self.assertEqual(_validity_sentence({}), 'Our offer is valid for the period required by the tender.')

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
        rows, _ = tender_method_rows(method_for(ANALYSIS), {'client': 'NWP', 'packages': [package]})
        listed = [activity for _, groups, alone in rows for activity in [*[a for g in groups for a in g[2]], *alone]]
        body = str(listed)
        self.assertIn('Electrical upgrade', body)
        self.assertIn('Survey the existing switchboards', body)
        self.assertIn('Update the single-line diagrams', body)
        self.assertNotIn('provide access', body)
        self.assertEqual({ref for _, _, refs in listed for ref in refs}, {'R1', 'R2', 'R3'})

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
        # One row per kind of the tender's deliverables, with the check and its evidence; the
        # deliverables themselves are answered in the deliverables register, not here.
        checks = next(block for block in quality if block.get('columns', [None])[0] == 'Kind of deliverable')
        self.assertIn('(1 tender deliverable)', str(checks['rows']))
        self.assertIn('Check print', str(checks['rows']))
        self.assertNotIn('answers', checks)

    def test_planning_draft_follows_the_proposal_schedule(self):
        from apps.sales.tailored_authoring import planning_activities, planning_draft

        method = method_for(ANALYSIS)
        values = tender_values(ANALYSIS, FACTS)
        values['packages'] = [{'number': 1, 'title': 'Drawings', 'duration': '6 months'}]
        draft = planning_draft(method, values, ANALYSIS)
        activities, missing = planning_activities(draft, 5)
        steps = [row for row in activities if row['id'].startswith('PROP-S') and row['id'][6:].isdigit()]
        # The same steps, proposed durations and start triggers as the printed Schedule table.
        self.assertEqual([row['name'] for row in steps], [step[0] for step in method['steps']])
        self.assertEqual([row['original_duration_days'] for row in steps], method['durations'])
        self.assertEqual(steps[0]['predecessors'][0]['id'], 'PROP-START')
        self.assertEqual(steps[1]['predecessors'][0]['id'], steps[0]['id'])
        self.assertTrue(all(row['duration_source'] == 'proposal (proposed)' for row in steps))
        self.assertEqual(activities[0]['name'], 'Contract start')
        # The tender's own package duration, converted on the project calendar and labelled.
        package = next(row for row in activities if row['id'] == 'PROP-P01')
        self.assertEqual((package['original_duration_days'], package['duration_source']), (130, 'tender'))
        self.assertIn('6 months at 5 working days per week', package['duration_basis'])
        self.assertEqual(missing, [])
        self.assertEqual([node['code'] for node in draft['wbs']], ['PROP', 'PROP.1', 'PROP.2'])

    def test_planning_draft_never_invents_a_duration(self):
        from apps.sales.tailored_authoring import planning_activities, planning_draft

        method = {'steps': [['Mobilise', 'how', 'Team on site'], ['Service', 'how', 'Monthly report'],
                            ['Close-out', 'how', 'Final report']], 'durations': [5, 0]}
        analysis = {**ANALYSIS, 'needs_confirmation': ['duration']}
        draft = planning_draft(method, tender_values(analysis, FACTS), analysis)
        activities, missing = planning_activities(draft, 5)
        by_name = {row['name']: row for row in activities}
        # "Throughout the contract" needs a confirmed contract duration; a step without one stays empty.
        self.assertIsNone(by_name['Service']['original_duration_days'])
        self.assertIsNone(by_name['Close-out']['original_duration_days'])
        self.assertEqual(missing, ['Service', 'Close-out'])
        # A step that runs throughout the contract starts with the contract, beside the others.
        self.assertEqual(by_name['Service']['predecessors'][0]['id'], 'PROP-START')
        self.assertEqual(by_name['Close-out']['predecessors'][0]['id'], 'PROP-S01')

        confirmed = planning_draft(method, tender_values(ANALYSIS, FACTS), ANALYSIS)   # 2 years
        activities, _ = planning_activities(confirmed, 6)
        service = next(row for row in activities if row['name'] == 'Service')
        self.assertEqual(service['original_duration_days'], 626)
        self.assertEqual(service['duration_source'], 'tender contract duration')

    def test_repeated_work_preserves_citations_and_distinct_dimensions(self):
        from apps.sales.tailored_authoring import package_scope_blocks

        work = [{'text': f'The CONTRACTOR shall verify {size} mm clearances.', 'answers': [ref]}
                for size, ref in [('1.5', 'first'), ('1.5', 'second'), ('15', 'third')]]
        block, = package_scope_blocks({'scope': {'work': work}}, {'client': 'NWP'}, ('work',))
        self.assertEqual(block['items'], ['Verify 1.5 mm clearances', 'Verify 15 mm clearances'])
        self.assertEqual(block['answers'], ['first', 'second', 'third'])

    # Scope duties become Rejlers' actions by general rules (proposal_engine.method_match.duty_action):
    # the tender's own limits stay, and anything conditional, amended, contradictory or unclear stays
    # with a person on the review screen.

    def duty(self, identifier, text, **extra):
        return {**dict(id=identifier, candidate_outcome='validated', source_role='scope', applicability='mandatory',
                       requirement_text=text), **extra}

    def duties(self, rows, client='NWP'):
        from apps.sales.tailored_authoring import scope_duties

        values = {'client': client, 'packages': [], 'requirements': rows}
        return [(text, ids) for group in scope_duties({}, values).values() for text, ids, _ in group['items']]

    def test_duties_keep_their_trigger_recipient_and_limits(self):
        transfer = self.duty('files', 'After final drawing approval, the document and drawing files shall be '
                                      'transferred to NWP using the approved media specified by NWP.')
        issue = self.duty('issue', 'Documents and drawings issued at Revision C for final NWP approval must be '
                                   'submitted to NWP for review and approval.')
        notice = self.duty('access', 'The supplier must notify NWP at least 4 working days in advance of lifting '
                                     'equipment required for inspections.')
        found = dict((ids[0], text) for text, ids in self.duties([transfer, issue, notice]))
        self.assertIn('after final drawing approval', found['files'].lower())
        self.assertIn('approved media specified by NWP', found['files'])
        self.assertIn('Revision C', found['issue'])
        self.assertIn('are submitted to NWP', found['issue'])     # the subject's number is kept
        self.assertIn('at least 4 working days', found['access'])
        self.assertIn('lifting equipment', found['access'])

    def test_conditional_amended_superseded_and_client_duties_stay_with_a_person(self):
        row = self.duty('files', 'After final drawing approval, the document and drawing files shall be '
                                 'transferred to NWP using the approved media specified by NWP.')
        for change in (dict(applicability='conditional'), dict(applicability='optional'),
                       dict(amended_by_authority=['reply']), dict(superseded_by=['new']),
                       dict(client_responsibility=True)):
            self.assertEqual(self.duties([dict(row, **change)]), [], change)
        recovery = self.duty('progress', 'If schedule delay occurs, daily reports must be submitted until the '
                                         'project returns to schedule or a revised schedule is agreed.')
        self.assertEqual(self.duties([recovery]), [])            # the trigger is never rewritten away
        mixed = self.duty('p', 'Weekly reports must include progress and performance monitoring. '
                               'Daily reports may use a simplified format.')
        (text, ids), = self.duties([mixed])
        self.assertIn('weekly reports include progress', text)
        self.assertNotIn('simplified', text)                     # the optional sentence stays with a person
        self.assertEqual(ids, ['p'])

    def test_contradictory_or_unclear_numbers_are_never_promised(self):
        versions = [self.duty(str(year), f'CAD files must be saved in a licensed version of DesignCAD {year} '
                                         f'or later.') for year in (2022, 2024)]
        self.assertIn('DesignCAD 2022 or later', self.duties(versions[:1])[0][0])
        self.assertEqual(self.duties(versions), [])
        reports = [self.duty(key, f'{frequency} reports must cover monitoring of performance and progress.')
                   for key, frequency in (('a', 'Quarterly'), ('b', 'Weekly'))]
        self.assertEqual(self.duties(reports[:1]), [('Ensure that quarterly reports cover monitoring of performance '
                                                     'and progress', ['a'])])
        self.assertEqual(self.duties(reports), [])
        start = self.duty('start', 'Selected staff must report for duty within five (5) working days after interview '
                                   'results are confirmed.')
        self.assertIn('selected staff report for duty within five (5) working days', self.duties([start])[0][0])
        self.assertEqual(self.duties([dict(start, requirement_text=start['requirement_text'].replace('(5)', '(7)'))]),
                         [])

    def test_a_duty_catalogued_twice_is_written_once_with_both_ids(self):
        full = self.duty('a', 'The supplier shall submit all native files of the reports, calculation files and model '
                              'files, etc. produced under this contract.')
        short = self.duty('b', 'The supplier shall submit all native files of the reports, calculation files and model '
                               'files, etc.')
        (text, ids), = self.duties([full, short])
        self.assertIn('produced under this contract', text)
        self.assertEqual(sorted(ids), ['a', 'b'])

    def test_a_method_sentence_leading_duties_is_printed_once_across_items(self):
        from apps.sales.tailored_authoring import _point_to_earlier

        state = {'titles': {'1': 'Understanding', '6': 'Methodology'}}
        rule = 'Native files of the models and calculations are issued with each report for client review.'
        duty = 'Submit all native files of the reports, calculation files and model files'
        _point_to_earlier([{'type': 'bullets', 'text': 'Rejlers will:', 'items': [duty]}], state, '1')
        later = _point_to_earlier([{'type': 'bullets', 'text': f'{rule} Rejlers will:', 'items': [duty]}], state, '6')
        self.assertEqual(later[0]['text'], rule)                 # the method sentence stays
        self.assertIn('see item 1', texts(later[1:]).lower())    # the duty points to where it is answered
        review = _point_to_earlier([{'type': 'bullets', 'text': '', 'items': [rule, 'Comment sheets are logged and '
                                                                              'tracked until every comment is closed.']}],
                                   state, '7')
        self.assertEqual(review[0]['items'], ['Comment sheets are logged and tracked until every comment is closed.'])

    def test_a_duty_response_is_checked_against_the_tender_limits(self):
        from apps.sales.tailored_authoring import check_responses

        row = self.duty('access', 'The supplier must notify NWP at least 4 working days in advance of lifting '
                                  'equipment required for inspections.')
        (text, _), = self.duties([row])
        block = {'type': 'bullets', 'text': 'Rejlers will:', 'items': [text]}
        draft = {'access': {'blocks': [block]}}
        found = check_responses([row], draft, {}, client='NWP')['access']
        self.assertEqual(found['sections'], ['access'])
        self.assertNotEqual(found['status'], 'answered')          # a restatement: partly addressed, for review
        block['items'] = [text.replace('4 working days', '2 working days')]
        found = check_responses([row], draft, {}, client='NWP')['access']
        self.assertTrue(found['constraint_review'])
        self.assertEqual(found['sections'], [])
        clouds = self.duty('r', 'Revision clouds must remain during review and be removed at final issue.')
        (text, _), = self.duties([clouds])
        self.assertIn('remain during review and are removed at final issue', text)
        changed = {'plan': {'blocks': [{'type': 'paragraph',
                                        'text': 'Revision clouds will remain during review and at final issue.'}]}}
        self.assertNotEqual(check_responses([clouds], changed, {})['r']['status'], 'answered')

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
        self.assertIn('revision C', str(issue['items']))
        self.assertIn('PDF', str(issue['items']))
        self.assertEqual(tender_values(ANALYSIS, FACTS)['drawing_approver'], 'lead engineer')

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