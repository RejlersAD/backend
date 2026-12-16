"""RFT-driven outline keeps Rev 0 content and asks for bid inputs (Q-102142 V23 review).

RFT 6000116210 Appendix 4 prescribes six Technical Bid sections; Q-101505 Rev 0 also carried
Previous Experience and Proposed Subcontractors, and named key personnel. Decision (2026-12-11):
the RFT headings govern, Rev 0 content stays under them, and bid-team inputs are placeholders
that block publication until completed.
"""
from django.test import SimpleTestCase

from apps.sales.deterministic_authoring import KEY_PERSONNEL_ROLES, bid_input_part, draft_part_deterministic
from apps.sales.proposal_engine_service import config
from apps.sales.rft_structure import OUTLINE_REVISION, same_outline, structure_config
from proposal_engine.client_content import printable_blocks

APPENDIX_4 = ['Project Methodology & Execution Strategy', 'Organization and Resources', "Key personnel's",
              'Project Control requirements', 'HSE Management', 'Quality Management and Value Improvement Practices']


def outline(revision=OUTLINE_REVISION):
    rows = [{'number': '2', 'title': 'Technical Bid', 'parent': '', 'instructions': ''}]
    rows += [{'number': f'2.{index}', 'title': title, 'parent': '2', 'instructions': ''}
             for index, title in enumerate(APPENDIX_4, 1)]
    structure = {'rft_source': 'upload:rft', 'sections': rows}
    if revision > 1:
        structure['outline'] = revision
    return structure


class OutlineTests(SimpleTestCase):
    def sections(self, revision=OUTLINE_REVISION):
        return {row['title']: row for row in structure_config(config(), outline(revision))['sections'] if row.get('rft')}

    def test_rft_headings_govern_and_rev0_content_stays_under_methodology(self):
        sections = self.sections()
        self.assertEqual(list(sections), ['Technical Bid', *APPENDIX_4])
        parts = [part['key'] for part in sections[APPENDIX_4[0]]['parts']]
        self.assertIn('experience_reference', parts)
        self.assertIn('subcontractors', parts)
        before_appendix = parts.index('subcontractors') < min(
            (parts.index(key) for key in parts if key.startswith('appendix') or key == 'deliverables'), default=len(parts))
        self.assertTrue(before_appendix)
        personnel = sections["Key personnel's"]
        self.assertEqual((personnel['kind'], [p['key'] for p in personnel['parts']]), ('authored', ['key_personnel']))
        self.assertEqual(personnel['evidence'], ['Key personnel list', 'Key personnel CVs'])

    def test_stored_outlines_keep_their_original_reading(self):
        sections = self.sections(revision=1)
        self.assertEqual(sections["Key personnel's"]['kind'], 'evidence')
        parts = [part['key'] for part in sections[APPENDIX_4[0]]['parts']]
        self.assertNotIn('subcontractors', parts)
        self.assertNotIn('experience_reference', parts)

    def test_an_rft_that_names_the_sections_gets_no_duplicate_subsection(self):
        structure = outline()
        structure['sections'] += [{'number': '2.7', 'title': 'Proposed Subcontractors', 'parent': '2', 'instructions': ''},
                                  {'number': '2.8', 'title': 'Previous Experience', 'parent': '2', 'instructions': ''}]
        methodology = next(row for row in structure_config(config(), structure)['sections']
                           if row.get('title') == APPENDIX_4[0])
        self.assertFalse({'subcontractors', 'experience_reference'} & {part['key'] for part in methodology['parts']})

    def test_section_rebuild_accepts_the_new_drafting_revision(self):
        self.assertTrue(same_outline(outline(), outline(revision=1)))
        changed = outline()
        changed['sections'][1]['title'] = 'Methodology'
        self.assertFalse(same_outline(changed, outline(revision=1)))


class BidInputTests(SimpleTestCase):
    facts = {'quote_ref': 'Q-102142', 'completion_period': '9 months'}

    def test_key_personnel_are_named_roles_and_block_until_completed(self):
        blocks, _, findings = bid_input_part({'key': 'key_personnel', 'heading': 'KEY PERSONNEL'}, [], self.facts)
        table = next(block for block in blocks if block['type'] == 'table')
        self.assertEqual([row[0] for row in table['rows']], list(KEY_PERSONNEL_ROLES))
        self.assertEqual(table['columns'][:2], ['Proposed role', 'Name'])
        self.assertEqual(findings[0]['code'], 'BID_INPUT_REQUIRED')
        printed_findings = []
        printed = printable_blocks(blocks, 'Key personnel', self.facts, printed_findings)
        # Shown in the draft so the reviewer sees the fields (Rev 26 printed no table); publication stays blocked.
        self.assertIn(table, printed)
        self.assertIn('UNRESOLVED_PROPOSAL_FIELD', [code for _, code, _ in printed_findings])

    def test_subcontractors_never_claim_a_position(self):
        blocks, _, _ = bid_input_part({'key': 'subcontractors', 'heading': 'PROPOSED SUBCONTRACTORS'}, [], self.facts)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0]['text'].startswith('[Insert the proposed subcontractors'))

    def test_schedule_states_the_governing_duration_and_asks_for_dates(self):
        pool = [{'id': 'T1', 'kind': 'tender', 'text': 'Overall projects duration for all the11 Projects will be 9 months.',
                 'source': 'Tender Bulletin Form-Final.docx'},
                {'id': 'PLAN-1', 'kind': 'planning', 'text': 'Planned duration: 9 months.'}]
        blocks, cited, _ = bid_input_part({'key': 'schedule', 'heading': 'WORK SCHEDULE'}, pool, self.facts)
        self.assertIn('within 9 months', blocks[0]['text'])
        self.assertIn('PLAN-1', cited)
        table = blocks[-1]
        self.assertEqual(table['columns'], ['Activity / milestone', 'Planned start', 'Planned finish'])
        self.assertTrue(all(row[1] == '[Insert date]' for row in table['rows']))

    def test_other_parts_are_not_bid_inputs(self):
        self.assertIsNone(bid_input_part({'key': 'scope', 'heading': 'SCOPE'}, [], self.facts))

    def test_deterministic_drafting_uses_the_bid_input_writer(self):
        result = draft_part_deterministic({'key': 'key_personnel', 'heading': 'KEY PERSONNEL'}, [], [],
                                          dict(self.facts), {'rft_driven': True, 'deterministic': {}})
        self.assertEqual(result['blocks'][1]['type'], 'table')
