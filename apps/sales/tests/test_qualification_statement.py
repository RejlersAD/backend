"""Qualification Statement in the Rejlers company form's layout."""
import copy
from unittest.mock import patch

from django.test import SimpleTestCase
from docx import Document

from apps.sales import qualification_statement as qs
from apps.sales.proposal_engine_service import config
from proposal_engine.authored import MIN_COLUMN_WIDTH, write_blocks

FACTS = {'rft_number': '6000116210', 'rft_title': 'THE STUDY & FEED FOR MISCELLANEOUS WORKS',
         'tender_title': 'C & F The Study & Feed', 'client': 'ADNOC', 'quote_ref': 'Q-1', 'company': 'Rejlers'}
OPEN = {'id': 'R1', 'kind': 'tender', 'requirement': True, 'primary': True, 'categories': ['technical'],
        'source': 'P14460B-30-99-93-0601-STUDY-SOW.pdf', 'location': 'p. 4, clause 3.2',
        'text': 'The exact number of wells for the GLOP package is not known at this stage of the project.'}
FEES = {'id': 'R2', 'kind': 'tender', 'requirement': True, 'primary': True, 'categories': ['commercial'],
        'source': 'Pricing Schedule BOQ.xlsx', 'location': 'Sheet 1',
        'text': 'Third-party costs shall be quoted separately from the man-hour rates in the Schedule of Fees.'}
REFERENCE = {**OPEN, 'id': 'R3', 'primary': False, 'text': 'Data not known at this stage shall be assumed by the Consultant.'}


def part_and_config(mode):
    cfg = copy.deepcopy(config())
    cfg['author']['mode'] = mode
    section = next(item for item in cfg['sections'] if item['key'] == 'qs')
    return section['parts'][0], cfg


def texts(blocks):
    return [block.get('text') or '' for block in blocks]


class QualificationWithoutAITests(SimpleTestCase):
    def test_approved_qualifications_apply_where_the_tender_triggers_them(self):
        part, cfg = part_and_config('deterministic')
        result = qs.draft_qualification(part, [OPEN, FEES, REFERENCE], [], {**FACTS, 'project_duration_months': 12}, cfg)
        lead, blocks = result['lead_blocks'], result['blocks']
        self.assertEqual(texts(lead), ['RFT Title: THE STUDY & FEED FOR MISCELLANEOUS WORKS', 'RFT Number: 6000116210'])
        self.assertIn('We hereby confirm that our Bid is in full and strict compliance with all the requirements '
                      'stipulated in the RFT, except for the following qualifications:', texts(blocks))
        tables = [block for block in blocks if block['type'] == 'table']
        self.assertEqual(len(tables), 2)
        technical, commercial = tables
        self.assertEqual(technical['columns'], ['No.', 'Ref. No.', 'Qualification', 'Justification'])
        self.assertEqual(technical['caption_rows'], ['RFT No: 6000116210', 'RFT Title: THE STUDY & FEED FOR MISCELLANEOUS WORKS'])
        self.assertEqual(technical['header_fill'], '')
        first, schedule = technical['rows']
        self.assertEqual(first[0], '1.')
        self.assertIn('The Bidder understands that the number of wells for the GLOP package is not known', first[2])
        self.assertIn('variation to scope, schedule and fee', first[2])
        self.assertEqual(schedule[1:], ['Overall Project Schedule',
                                        'Considering the number of packages and the quantum of work, the Bidder '
                                        'proposes a 12-month schedule as a realistic timeline.', 'As a realistic timeline.'])
        self.assertEqual(commercial['rows'][0][1], 'Schedule of Fees')
        self.assertIn('separate line item for the third-party costs', commercial['rows'][0][2])
        self.assertEqual(result['cited'], {'R1', 'R2'})     # reference standards do not trigger rules
        for row in technical['rows'] + commercial['rows']:
            self.assertNotIn('[', ' '.join(row))            # no placeholders
        self.assertIn('Name: Mr. Jarmo Suominen', texts(blocks)[-1])
        self.assertNotIn('EDITORIAL_REVIEW_REQUIRED', [item['code'] for item in result['findings']])

    def test_schedule_qualification_needs_the_project_duration(self):
        part, cfg = part_and_config('deterministic')
        result = qs.draft_qualification(part, [OPEN], [], FACTS, cfg)
        technical = next(block for block in result['blocks'] if block['type'] == 'table')
        self.assertEqual(len(technical['rows']), 1)
        self.assertIn('QUALIFICATION_INPUT_MISSING', [item['code'] for item in result['findings']])

    def test_company_furnished_input_keeps_its_wording(self):
        part, cfg = part_and_config('deterministic')
        model = {**OPEN, 'id': 'R5', 'text': "Existing plant's as-built 3D Review Model will be provided by COMPANY."}
        result = qs.draft_qualification(part, [model], [], FACTS, cfg)
        row = next(block for block in result['blocks'] if block['type'] == 'table')['rows'][0]
        self.assertIn("assume that the existing plant's as-built 3D Review Model will be provided by COMPANY", row[2])

    def test_nothing_found_never_states_full_compliance_automatically(self):
        # RADAI_PROPOSAL_RULES §7: a person completes the qualifications or confirms there are none.
        part, cfg = part_and_config('deterministic')
        result = qs.draft_qualification(part, [], [], FACTS, cfg)
        body = ' '.join(texts(result['blocks']))
        self.assertNotIn('stipulated in the RFT.', body)
        self.assertIn('stipulated in the RFT, except for the following qualifications:', body)
        self.assertNotIn('No qualifications.', body)
        tables = [block for block in result['blocks'] if block['type'] == 'table']
        self.assertEqual([table['rows'] for table in tables], [[qs.OPEN_ROW]] * 2)

    def test_ordinary_requirements_are_not_qualified(self):
        part, cfg = part_and_config('deterministic')
        plain = {**OPEN, 'text': 'The Consultant shall prepare the FEED deliverables in accordance with the SOW.'}
        result = qs.draft_qualification(part, [plain], [], FACTS, cfg)
        self.assertEqual(result['cited'], set())


class QualificationWithAITests(SimpleTestCase):
    def test_rows_without_a_tender_source_are_removed(self):
        part, cfg = part_and_config('ai')
        proposal = {'technical': [
            {'reference': 'Project No.: P14460B', 'qualification': 'The Bidder will prepare typical drawings for the GLOP wells.',
             'justification': 'As the number of wells are unknown.', 'citations': ['R1']},
            {'reference': 'General', 'qualification': 'Invented assumption.', 'justification': '', 'citations': ['X9']},
        ], 'commercial': [], 'open_points': []}
        with patch.object(qs, '_call', return_value={'status': 'completed', 'proposal': proposal}) as call:
            result = qs.draft_qualification(part, [OPEN, FEES], [], FACTS, cfg)
        self.assertIs(call.call_args.args[1], qs.SCHEMA)
        technical = next(block for block in result['blocks'] if block['type'] == 'table')
        self.assertEqual(technical['rows'], [['1.', 'Project No.: P14460B',
                                              'The Bidder will prepare typical drawings for the GLOP wells.',
                                              'As the number of wells are unknown.']])
        self.assertEqual(result['cited'], {'R1', 'R2'})
        self.assertIn('UNSUPPORTED_STATEMENT_REMOVED', [item['code'] for item in result['findings']])
        commercial = [block for block in result['blocks'] if block['type'] == 'table'][1]
        self.assertEqual(commercial['rows'][0][1], 'Schedule of Fees')   # approved rule fills an empty table

    def test_provider_failure_is_reported_so_the_previous_text_can_be_kept(self):
        part, cfg = part_and_config('ai')
        with patch.object(qs, '_call', return_value={'status': 'failed', 'error_code': 'provider_unavailable'}):
            result = qs.draft_qualification(part, [OPEN], [], FACTS, cfg)
        self.assertTrue(result['provider_failed'])
        self.assertEqual(result['blocks'], [])


class QualificationTableRenderingTests(SimpleTestCase):
    def test_signing_space_sits_below_the_prompt_in_document_flow(self):
        part, cfg = part_and_config('deterministic')
        blocks = qs.draft_qualification(part, [OPEN], [], FACTS, cfg)['blocks']
        self.assertEqual([block.get('anchor') for block in blocks[-2:]], [None, None])
        self.assertEqual(blocks[-2]['space_before'], 12)
        self.assertEqual(blocks[-1]['space_before'], qs.SIGNATURE_SPACE)
        document = Document()
        write_blocks(document, blocks, numbered=False)
        frame = document.paragraphs[-1]._p.pPr.find(
            '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}framePr')
        self.assertIsNone(frame)
        self.assertEqual(document.paragraphs[-2].text, 'Signed by:')
        self.assertEqual(document.paragraphs[-1].paragraph_format.space_before.pt, qs.SIGNATURE_SPACE)

    def test_legacy_bottom_anchored_signatory_is_rendered_in_document_flow(self):
        document = Document()
        write_blocks(document, [
            {'type': 'paragraph', 'text': 'Signed by:', 'anchor': 'page_bottom'},
            {'type': 'paragraph', 'text': 'Name: Mr. Jarmo Suominen\nTitle: CEO', 'anchor': 'page_bottom'},
        ], numbered=False)
        for paragraph in document.paragraphs:
            self.assertIsNone(paragraph._p.pPr.find(
                '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}framePr'))
        self.assertEqual(document.paragraphs[-2].paragraph_format.space_before.pt, 12)
        self.assertEqual(document.paragraphs[-1].paragraph_format.space_before.pt, qs.SIGNATURE_SPACE)

    def test_caption_rows_span_the_table_and_the_index_column_stays_readable(self):
        document = Document()
        rows = [['1.', 'Project No.: P14460B STANDARDIZATION OF GAS FLOW METERING SYSTEM', 'x ' * 120, 'y ' * 30]]
        write_blocks(document, [{'type': 'table', 'text': '', 'columns': ['No.', 'Ref. No.', 'Qualification', 'Justification'],
                                 'caption_rows': ['RFT No: 6000116210', 'RFT Title: THE STUDY'], 'rows': rows}],
                     numbered=False)
        table = document.tables[0]
        self.assertEqual(table.rows[0].cells[0].text, 'RFT No: 6000116210')
        self.assertIs(table.rows[0].cells[0]._tc, table.rows[0].cells[-1]._tc)   # merged across the width
        self.assertEqual([cell.text for cell in table.rows[2].cells], ['No.', 'Ref. No.', 'Qualification', 'Justification'])
        self.assertEqual(table.rows[3].cells[0].text, '1.')
        self.assertGreaterEqual(table.columns[0].width, MIN_COLUMN_WIDTH)
