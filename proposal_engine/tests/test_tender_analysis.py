"""DEC-TP-004 Step A/B: tender analysis and the tailored-input guard.

Every tender here is invented for the test (no client document or tender text, decision 18).
"""
import unittest

from proposal_engine.inputs import ProhibitedInput, is_tailored, refuse, tailored_run
from proposal_engine.tender_analysis import (analyse, extract_fields, find_issues, governing, requirement_matrix,
                                             source_guard)


def source(key, path, pages, folder='tender'):
    return {'source_key': key, 'source_id': key, 'source_path': path, 'source_name': path.rsplit('/', 1)[-1],
            'folder': folder, 'parse_status': 'ready',
            'chunks': [{'location': f'Page {number}', 'text': text} for number, text in enumerate(pages, 1)]}


RFQ = source('upload:rfq', '02_Tender/02_RFT/RFQ NWP-77-301 As-built Drafting.pdf', [
    'Request for Quotation\nRFQ No.: NWP-77-301\nTitle: Update of As-built Drawings for the Northwind Polymers Plant\n'
    'The Contractor shall update 1,250 drawings to as-built status at the Northwind Polymers Plant.\n'
    'All drawings shall be delivered in AutoCAD and PDF format.',
    'Bids shall remain valid for 90 days from the closing date.\n'
    'Closing date: 10 March 2027.\n'
    'The call-off period shall be 12 months.\n'
    'Company will review each submission and return comments within 10 working days.\n'
    'Drafting shall be in accordance with ISO 128 and Company drafting standard procedures.\n'
    'The Contractor shall submit a weekly progress report.\n'
    'The Contractor shall provide CVs of the proposed draftsmen.\n'
    'Bids that do not include the signed Form of Tender shall be rejected.\n'
    'Technical evaluation: technical 70% and commercial 30%; minimum technical score 60 points.\n'
    'Liquidated damages of 0.5% per week shall apply.\n'
    'The number of site verification visits is to be confirmed.',
])
TB1 = source('upload:tb1', '02_Tender/03_TBs/TB1.pdf', [
    'Tender Bulletin No. 1\nThe closing date is extended. Closing date: 24 March 2027.\n'
    'Bids shall remain valid for 120 days from the closing date.',
])
FEED = source('upload:feed', '02_Tender/02_RFT/RFT 9100 FEED Gas Compression.pdf', [
    'Request for Tender\nRFT No.: 9100-445\nTitle: FEED for Gas Compression Upgrade at Delta Field\n'
    'The Contractor shall prepare the FEED package including PFDs, P&IDs and a HAZOP study.\n'
    'Process simulation shall be carried out in HYSYS.\n'
    'The overall duration shall be 9 months.',
])
STRUCTURE = {'form': 'Tenderer Data Requirements', 'sections': [
    {'number': '1', 'title': 'Signed Form of Tender', 'instructions': 'Complete, sign and stamp the Form of Tender. Mandatory.',
     'source': RFQ['source_path'], 'source_key': 'upload:rfq', 'location': 'Page 3'},
    {'number': '2', 'title': 'Key personnel CVs', 'instructions': 'Provide CVs of the proposed draftsmen and checker.',
     'source': RFQ['source_path'], 'source_key': 'upload:rfq', 'location': 'Page 3'},
    {'number': '3', 'title': 'Methodology', 'instructions': 'Describe the drafting method, checking and site verification.',
     'source': RFQ['source_path'], 'source_key': 'upload:rfq', 'location': 'Page 3'},
]}


class FieldExtractionTests(unittest.TestCase):
    def test_latest_bulletin_restatement_wins_but_internal_conflicts_stay_open(self):
        latest = source('latest', 'TB3.pdf', [
            'Closing date extended from 24 March 2027 to 10 March 2027.\n'
            'Contract duration: 9 working days.\nContract duration: 9 calendar days.'])
        result = analyse([TB1, RFQ, latest], [])
        self.assertEqual(result['governing']['closing_date']['source_key'], 'latest')
        self.assertEqual(result['governing']['closing_date']['value'], '10 March 2027')
        self.assertNotIn('duration', result['governing'])
        self.assertIn('duration', result['needs_confirmation'])

    def test_cited_numbers_must_match_the_clause_and_unit(self):
        from proposal_engine.tender_analysis import verify_values

        clause = 'Contract period: 12 working days.'
        tender = source('a', 'RFT.pdf', [clause + '\nBid validity: 2 months.'])
        values = [{'source': 'RFT.pdf', 'page': 1, 'excerpt': clause, 'value': value}
                  for value in ['12 working days', '2 working days', '12 months', '2 months']]
        verify_values({'duration': values}, [tender])
        self.assertEqual([v['verified'] for v in values], [True, False, False, False])

    def test_headings_and_submission_admin_are_not_technical_outputs(self):
        fields = extract_fields([source('scope', 'SOW.pdf', [
            '14 Project Controls\nBidder shall submit prices.\nBidder shall submit HSE documents.\n'
            'Contractor shall deliver 20 drawings.\nClarification deadline: 15 May 2027.'])])
        self.assertEqual([v['value'] for v in fields['quantities']], ['20 drawings'])
        self.assertEqual([v['value'] for v in fields['deliverables']], ['Contractor shall deliver 20 drawings.'])
        self.assertFalse(fields['closing_date'])

    def test_fields_carry_file_page_and_authority(self):
        fields = extract_fields([RFQ, TB1], client_record={'name': 'Northwind Polymers Company', 'address': 'Harbour Road'})
        self.assertEqual(governing(fields['reference'])['value'], 'NWP-77-301')
        self.assertIn('Northwind Polymers Plant', governing(fields['title'])['value'])
        self.assertTrue(any(item['value'] == '1,250 drawings' for item in fields['quantities']))
        self.assertTrue(any(item['value'] == 'AutoCAD' for item in fields['software']))
        self.assertTrue(any(item['value'].startswith('ISO 128') for item in fields['standards']))
        self.assertEqual(governing(fields['duration'])['value'], '12 months')
        self.assertEqual(governing(fields['review_cycle'])['value'], '10 working days')
        quantity = next(item for item in fields['quantities'] if item['value'] == '1,250 drawings')
        self.assertEqual((quantity['page'], quantity['authority']), (1, 'Tender document'))
        self.assertEqual(fields['client'][0]['value'], 'Northwind Polymers Company')
        self.assertGreater(fields['client'][0]['tender_mentions'], 0)

    def test_latest_bulletin_governs(self):
        fields = extract_fields([RFQ, TB1])
        self.assertEqual(governing(fields['closing_date'])['value'], '24 March 2027')
        self.assertEqual(governing(fields['closing_date'])['authority'], 'Tender Bulletin 1')
        self.assertEqual(governing(fields['validity'])['value'], '120 days')

    def test_topics_evaluation_and_disqualification(self):
        fields = extract_fields([RFQ])
        self.assertTrue(any('70%' in item['value'] for item in fields['evaluation_criteria']))
        self.assertTrue(any('rejected' in item['value'] for item in fields['disqualification']))
        self.assertTrue(any('weekly progress report' in item['value'] for item in fields['reporting']))
        self.assertTrue(any('CVs' in item['value'] for item in fields['manpower']))

    def test_submission_order_forms_and_mandatory_items_from_structure(self):
        fields = extract_fields([RFQ], structure=STRUCTURE)
        self.assertEqual([item['value'] for item in fields['submission_order']],
                         ['1. Signed Form of Tender', '2. Key personnel CVs', '3. Methodology'])
        self.assertIn('1. Signed Form of Tender', [item['value'] for item in fields['forms']])
        self.assertEqual(len(fields['mandatory_items']), 3)

    def test_different_tenders_give_different_facts(self):
        drafting, feed = extract_fields([RFQ]), extract_fields([FEED])
        self.assertEqual(governing(feed['duration'])['value'], '9 months')
        self.assertIn('HYSYS', [item['value'] for item in feed['software']])
        self.assertNotIn('HYSYS', [item['value'] for item in drafting['software']])
        self.assertFalse(drafting['sites'] == feed['sites'])

    def test_no_value_is_invented(self):
        empty = extract_fields([source('upload:x', '02_Tender/notes.pdf', ['General information only.'])])
        self.assertEqual(empty['reference'], [])
        self.assertEqual(empty['duration'], [])


class MatrixAndIssueTests(unittest.TestCase):
    REQUIREMENTS = [
        {'id': 'TR-1', 'requirement_text': 'The Contractor shall provide CVs of the proposed draftsmen.', 'page': 2,
         'source_path': RFQ['source_path'], 'authority': 'Tender document', 'applicability': 'mandatory',
         'kind': 'technical_scope'},
        {'id': 'TR-2', 'requirement_text': 'The Contractor shall submit a weekly progress report.', 'page': 2,
         'source_path': RFQ['source_path'], 'authority': 'Tender document', 'applicability': 'mandatory',
         'kind': 'technical_scope'},
        {'id': 'TR-3', 'requirement_text': 'Payment terms shall be 60 days from invoice.', 'page': 2,
         'source_path': RFQ['source_path'], 'authority': 'Tender document', 'applicability': 'mandatory',
         'kind': 'commercial'},
    ]

    def test_every_row_has_page_section_evidence_and_status(self):
        rows = requirement_matrix(self.REQUIREMENTS, STRUCTURE)
        by_id = {row['id']: row for row in rows}
        self.assertEqual(by_id['SUB-1']['evidence_needed'], ['Signed client form'])
        self.assertTrue(by_id['SUB-1']['mandatory'])
        self.assertEqual(by_id['TR-1']['section'], '2. Key personnel CVs')
        self.assertEqual(by_id['TR-1']['evidence_needed'], ['CVs of proposed staff'])
        self.assertEqual(by_id['TR-1']['status'], 'evidence_required')
        self.assertEqual(by_id['TR-3']['section'], 'Commercial proposal (outside the technical proposal)')
        self.assertEqual(by_id['TR-2']['page'], 2)

    def test_unmapped_requirement_is_reported_not_blocking(self):
        rows = requirement_matrix([{'id': 'TR-9', 'requirement_text': 'The Contractor shall maintain a drawing register.',
                                    'applicability': 'mandatory', 'kind': 'technical_scope'}],
                                  {'sections': [{'number': '1', 'title': 'Signed Form of Tender', 'instructions': ''}]})
        self.assertEqual(rows[-1]['status'], 'unmapped')
        issues = find_issues({}, [], rows)
        unmapped = [item for item in issues if 'without a proposal section' in item['title']]
        self.assertEqual(len(unmapped), 1)
        self.assertEqual(unmapped[0]['severity'], 'WARN')

    def test_conflicts_risks_and_unclear_points(self):
        fields = extract_fields([RFQ, TB1])
        issues = find_issues(fields, [RFQ, TB1], [])
        titles = [item['title'] for item in issues]
        self.assertIn('Closing date changed by Tender Bulletin 1', titles)
        self.assertIn('Liquidated damages or penalties', titles)
        self.assertTrue(any(item['kind'] == 'unclear' and 'to be confirmed' in item['detail'] for item in issues))
        same_level = dict(RFQ, source_key='upload:rfq2', source_path='02_Tender/02_RFT/Other.pdf',
                          chunks=[{'location': 'Page 1', 'text': 'RFQ No.: NWP-77-999'}])
        clash = find_issues(extract_fields([RFQ, same_level]), [], [])
        self.assertTrue(any(item['kind'] == 'conflict' and item['title'].startswith('Tender reference') for item in clash))


class MatrixMappingRuleTests(unittest.TestCase):
    """The causes found in the 20-row checks, each with an invented requirement."""
    STRUCTURE = {'sections': [
        {'number': '1', 'title': 'Signed Form of Tender', 'instructions': 'Sign it.'},
        {'number': '2', 'title': 'Similar experience of the Contractor in drafting', 'instructions':
         'The Contractor shall list similar drafting work, with client, scope, value and dates for each project.'},
        {'number': '3', 'title': 'Audited reports of the last three years', 'instructions': ''},
        {'number': '4', 'title': 'Project management requirements', 'instructions': '', 'sub_parts': [
            {'label': 'a', 'title': 'Project execution plan'}, {'label': 'b', 'title': 'Master schedule'}]},
        {'number': '5', 'title': 'Available software list and tools', 'instructions': ''},
    ]}

    def row(self, text, kind='technical_scope', role='scope'):
        parts = {'default': {'x.pdf': {'role': role, 'title': role}}}
        rows = requirement_matrix([{'id': 'R', 'requirement_text': text, 'kind': kind, 'source_path': 'x.pdf',
                                    'applicability': 'mandatory'}], self.STRUCTURE, parts)
        return rows[-1]

    def test_catalogue_kind_does_not_move_a_scope_requirement_out(self):
        row = self.row('The Contractor shall verify that its mark-ups are accurate across related drawings.', 'contractual')
        self.assertNotEqual(row['status'], 'outside_technical')

    def test_form_wording_is_a_client_form(self):
        # Form wording goes to the tender's own form item; without one, to the client-form heading.
        self.assertEqual(self.row('If awarded, we will comply with the latest site rules.')['section'],
                         '1. Signed Form of Tender')
        rows = requirement_matrix([{'id': 'R', 'requirement_text': 'We hereby confirm the above.', 'kind': ''}])
        self.assertEqual(rows[-1]['section'], 'Client form (complete and sign)')

    def test_bid_validity_is_bid_preparation_not_the_work_schedule(self):
        self.assertEqual(self.row('This Tender shall remain valid for ninety (90) calendar days from the closing date.')
                         ['section'], 'Submission instructions (bid preparation)')

    def test_instructions_to_tenderers_are_bid_preparation(self):
        self.assertEqual(self.row('Clarifications will be issued to all tenderers as bulletins.', role='instructions')
                         ['section'], 'Submission instructions (bid preparation)')

    def test_common_words_do_not_match_an_item_and_sub_items_are_targets(self):
        row = self.row('The Contractor shall provide a programme of the drafting work with progress reporting.')
        self.assertEqual(row['section'], '4.a. Project execution plan')

    def test_software_goes_to_the_software_item(self):
        self.assertEqual(self.row('CAD files shall be saved in a licensed version of AutoCAD.')['section_number'], '5')

    def test_appendix_is_not_ppe(self):
        from proposal_engine.tender_analysis import _section_kind

        self.assertEqual(_section_kind('The Contractor shall be compensated as provided in Appendix B.'), 'commercial')


class ClientContactTests(unittest.TestCase):
    def test_legal_name_postal_address_and_named_contact(self):
        from proposal_engine.tender_analysis import client_contact

        tender = source('upload:itt', '02_Tender/ITT.pdf', [
            'Northwind Polymers Company (NWP) W.L.L., having its office in Port Town, P.O. Box 4321, invites tenders.\n'
            'For NORTHWIND POLYMERS COMPANY (NWP) W.L.L.\n   Name: Alex Morgan  \n   Position: Contracts Lead  \n',
            'The original bond shall be handed over at the following address:\n'
            'Northwind Polymers Company (NWP) W.L.L.\nHead Office, P.O. Box 4321,\nBuilding; 7, Harbour Road\nPort Town, Atlantis\n'
            'Tel: +000 1234\nAttention: Contracts Department\n'])
        found = client_contact([tender], {'name': 'Northwind Polymers Company (NWP)'})
        self.assertEqual(found['legal_name'], 'Northwind Polymers Company (NWP) W.L.L.')
        self.assertEqual(found['address']['value'], 'Head Office, P.O. Box 4321, Building 7, Harbour Road, Port Town, Atlantis')
        self.assertEqual(found['address']['page'], 2)
        self.assertEqual((found['contact']['value'], found['contact']['position']), ('Alex Morgan', 'Contracts Lead'))
        self.assertEqual(found['attention']['value'], 'Contracts Department')

    def test_nothing_named_gives_empty_values(self):
        from proposal_engine.tender_analysis import client_contact

        found = client_contact([source('upload:x', 'x.pdf', ['The Contractor shall update drawings.'])])
        self.assertEqual((found['legal_name'], found['address'], found['contact']), ('', {}, {}))


class SharedItemUploadTests(unittest.TestCase):
    def test_a_shared_copy_points_to_the_owner_instead_of_a_second_upload(self):
        from proposal_engine.submission_document import _see_owner

        owner = {'number': '9.c', 'title': 'Checklist'}
        plain = _see_owner({'type': 'paragraph', 'text': 'Upload the Site checklist'}, owner)
        self.assertEqual(plain['text'], 'See item 9.c (Site checklist).')
        rich = _see_owner({'type': 'paragraph', 'text': 'Upload the Site checklist',
                           'rich': {'ppr': None, 'runs': [{'t': 'Upload the Site checklist', 'rpr': None}]}}, owner)
        self.assertEqual(rich['rich']['runs'][0]['t'], 'See item 9.c (Site checklist).')
        other = {'type': 'paragraph', 'text': 'Text'}
        self.assertIs(_see_owner(other, owner), other)


class SourceGuardTests(unittest.TestCase):
    def test_flags_a_proposal_but_not_a_tender(self):
        proposal = source('upload:old', '02_Tender/Q-101234 Technical Proposal Rev 0.pdf', [
            'Technical Proposal\nWe are pleased to submit our technical proposal for the works.'])
        flagged = source_guard([RFQ, TB1, proposal])
        self.assertEqual([item['source_key'] for item in flagged], ['upload:old'])
        self.assertIn('File name reads like a proposal', flagged[0]['reasons'])

    def test_tender_that_mentions_proposals_is_not_flagged(self):
        tender = source('upload:itt', '02_Tender/Instructions to Tenderers.pdf', [
            'The Technical Proposal shall be submitted in a separate envelope.'])
        self.assertEqual(source_guard([tender]), [])


class AnalyseTests(unittest.TestCase):
    def test_whole_analysis_is_tender_only_and_reports_inputs(self):
        result = analyse([RFQ, TB1, source('upload:p', 'Proposal/notes.pdf', ['x'], folder='proposal')],
                         MatrixAndIssueTests.REQUIREMENTS, structure=STRUCTURE)
        self.assertEqual(result['schema'], 'tender_analysis_v1')
        self.assertEqual([item['source_key'] for item in result['sources']], ['upload:tb1', 'upload:rfq'])
        self.assertEqual(result['governing']['closing_date']['value'], '24 March 2027')
        self.assertEqual(result['matrix_counts']['requirements'], 6)
        self.assertGreater(result['issue_counts']['risk'], 0)


# An invented tender package in one PDF: instructions, a form, contract conditions, the scope, a
# client procedure and prices, each page carrying its running header.
PACKAGE = source('upload:pkg', '02_Tender/02_RFT/Tender Package.pdf', [
    'RFQ No. ZX-12-090, Instructions to Tenderer Page 1 of 2\n'
    'Tenders shall be valid for a period not less than one hundred\ntwenty (120) days from the closing date.\n'
    'The Tenderer must return the Form of Acknowledgment within three (3) working days.\n'
    'The following documents shall be submitted with the\ntechnical offer:\n'
    'a) Signed Form of Tender.\nb) Detailed methodology as per the Scope of Work.\n'
    'c) Copy of trade licence (Mandatory Requirement).\n'
    'The validity of the Bank Guarantee must be not less than one hundred fifty (150) days from the closing date.',
    'RFQ: ZX-12-090, Form of Tender Page 1 of 1\nTender Title: 2 Years Contract for Survey and Drafting of Pipe Racks at\n'
    'Southgate Fertiliser Complex\nThis Tender shall remain valid for a period of one hundred and twenty (120) calendar days.\n'
    'Closing date: 17th May 2027.',
    'General Conditions of Contract TEMP-01 Page 1 of 9\nCONTRACTOR shall indemnify COMPANY against all claims.\n'
    'CONTRACTOR shall submit invoices in duplicate as required by COMPANY.',
    'Appendix-A Scope of Work RFQ: ZX-12-090 Page 1 of 3\nThe CONTRACTOR shall survey 40 pipe racks and update the drawings.\n'
    'The CONTRACTOR shall allow ten (10) SOUTHGATE working days for each review.\n'
    'Closing date: 17 May 2027.',
    'Appendix-A Scope of Work RFQ: ZX-12-090 Page 2 of 3\n3. Health, Safety and Quality standards apply to all staff.\n'
    'The CONTRACTOR shall provide a monthly progress report.',
    'SG-HS-04 Rev. 03 Contractor Safety Rules Page 1 of 20\nContractors shall wear PPE as required.\n'
    'Permits shall be obtained as required by the area authority.',
    'RFQ: ZX-12-090, Schedule of Prices Page 1 of 2\nThe TENDERER shall price all items.',
])


class TenderPackagePartTests(unittest.TestCase):
    def test_parts_follow_the_running_headers(self):
        from proposal_engine.tender_analysis import document_parts

        pages = document_parts([PACKAGE])['pages'][PACKAGE['source_path']]
        self.assertEqual([pages[page]['role'] for page in range(1, 8)],
                         ['instructions', 'form', 'contract', 'scope', 'scope', 'client_standard', 'commercial'])
        self.assertEqual(pages[6]['title'], 'SG-HS-04 Contractor Safety Rules')

    def test_wrapped_lines_dates_and_periods_are_read_whole(self):
        fields = extract_fields([PACKAGE])
        self.assertEqual([item['value'] for item in fields['validity']], ['120 days'])   # one value, not a bond's
        self.assertEqual(len(fields['closing_date']), 1)                                  # 17th May = 17 May
        self.assertEqual(governing(fields['duration'])['value'], '2 years')
        self.assertIn('Southgate Fertiliser Complex', governing(fields['title'])['value'])
        # The review period comes from the scope, not the deadline for returning a form.
        self.assertEqual([item['value'] for item in fields['review_cycle']], ['10 working days'])
        self.assertIn('SG-HS-04 Contractor Safety Rules', [item['value'] for item in fields['standards']])
        # Contract and procedure clauses are not the tender's reporting or HSE answers.
        self.assertTrue(all(item['page'] in (1, 2, 4, 5) for item in fields['hse'] + fields['reporting']))

    def test_submission_list_is_a_candidate_order_and_flags_mandatory_items(self):
        fields = extract_fields([PACKAGE])
        self.assertEqual([item['value'][:2] for item in fields['submission_order']], ['a)', 'b)', 'c)'])
        self.assertEqual(fields['submission_order'][0]['basis'], 'list in the tender instructions')
        self.assertEqual([item['value'][:2] for item in fields['mandatory_items']], ['c)'])
        # A governing bid structure decides the order when one is read.
        self.assertTrue(all(item['authority'] == 'Governing bid structure'
                            for item in extract_fields([PACKAGE], structure=STRUCTURE)['submission_order']))

    def test_matrix_accepts_contract_and_procedure_clauses_instead_of_answering_them(self):
        from proposal_engine.tender_analysis import document_parts

        path = PACKAGE['source_path']
        requirements = [
            {'id': 'R1', 'requirement_text': 'CONTRACTOR shall indemnify COMPANY against all claims.', 'page': 3,
             'source_path': path, 'applicability': 'mandatory', 'kind': 'contractual'},
            {'id': 'R2', 'requirement_text': 'Contractors shall wear PPE as required.', 'page': 6, 'source_path': path,
             'applicability': 'mandatory', 'kind': 'technical_scope'},
            {'id': 'R3', 'requirement_text': 'The CONTRACTOR shall survey 40 pipe racks and update the drawings.', 'page': 4,
             'source_path': path, 'applicability': 'mandatory', 'kind': 'technical_scope'},
            {'id': 'R4', 'requirement_text': 'The TENDERER shall price all items.', 'page': 7, 'source_path': path,
             'applicability': 'mandatory', 'kind': 'commercial'},
        ]
        rows = {row['id']: row for row in requirement_matrix(requirements, None, document_parts([PACKAGE]))}
        self.assertEqual(rows['R1']['status'], 'accept_or_deviate')
        self.assertEqual(rows['R2']['status'], 'confirm_compliance')
        self.assertEqual(rows['R3']['status'], 'to_answer')
        self.assertEqual(rows['R3']['section'], 'Methodology and execution')
        self.assertEqual(rows['R4']['status'], 'outside_technical')

    def test_opportunity_record_has_no_tender_authority(self):
        facts = {'tender_title': {'value': 'Pipe rack drafting', 'source': 'Opportunity record', 'authority': 'Tender document'}}
        fields = extract_fields([PACKAGE], facts=facts)
        crm = next(item for item in fields['title'] if item['value'] == 'Pipe rack drafting')
        self.assertEqual((crm['tier'], crm['authority']), (-1, 'Opportunity record'))
        self.assertIn('Southgate', governing(fields['title'])['value'])
        self.assertFalse([issue for issue in find_issues(fields, [PACKAGE], []) if issue['kind'] == 'conflict'])


class ClassificationAndConfidenceTests(unittest.TestCase):
    def test_work_contract_tender_type_and_country_come_from_the_tender(self):
        from proposal_engine.tender_analysis import analyse

        drafting = analyse([PACKAGE, source('upload:sow2', '02_Tender/SOW.pdf', [
            'Appendix-A Scope of Work\nThe CONTRACTOR shall update as-built drawings from redline markups under each '
            'Contract Release Order of this call-off contract in Qatar.\nDrafting shall use the client CAD files.'])], [],
            client_record={'name': 'Southgate Fertiliser Company', 'address': 'Doha, Qatar'})
        kinds = drafting['classification']
        self.assertEqual(kinds['work_type']['value'], 'drafting')
        self.assertEqual(kinds['contract_type']['value'], 'call_off')
        self.assertEqual(kinds['tender_type']['value'], 'RFQ')
        self.assertEqual(kinds['country']['value'], 'Qatar')
        feed = analyse([FEED], [])['classification']['work_type']
        self.assertEqual(feed['value'], 'feed')
        self.assertTrue(feed['evidence'])

    def test_values_are_checked_against_their_page_and_low_confidence_is_asked(self):
        from proposal_engine.tender_analysis import analyse

        result = analyse([PACKAGE], [], facts={'tender_title': {'value': 'Pipe rack drafting', 'source': 'Opportunity record'}})
        validity = result['fields']['validity'][0]
        self.assertIs(validity['verified'], True)
        self.assertEqual(result['unverified_values'], 0)
        self.assertEqual(result['confidence']['validity']['confidence'], 'high')       # p.1 and p.2 agree
        self.assertEqual(result['confidence']['evaluation_criteria']['confidence'], 'missing')
        self.assertIn('evaluation_criteria', result['needs_confirmation'])
        self.assertTrue(any('evaluation criteria' in item['question'] for item in result['client_questions']))


class TailoredInputGuardTests(unittest.TestCase):
    def test_copy_sources_are_refused_only_inside_a_tailored_run(self):
        refuse('Anything')   # outside a tailored run: the existing engine is unchanged
        self.assertFalse(is_tailored())
        with tailored_run():
            self.assertTrue(is_tailored())
            with self.assertRaises(ProhibitedInput):
                refuse('The stored standard methodology text')
        self.assertFalse(is_tailored())

    def test_reference_import_is_refused(self):
        from proposal_engine.reference_import import split_reference

        with tailored_run(), self.assertRaises(ProhibitedInput):
            split_reference('unused.docx', [])


if __name__ == '__main__':
    unittest.main()
