from django.test import SimpleTestCase

from apps.sales.local_proposal import validate_publication
from apps.sales.rft_structure import RFTStructureError, _table_rows, derived_structure, extract_structure, structure_config
from proposal_engine.authored import build_plan, load_authored_config, review_units
from proposal_engine.tender_analysis import analyse


def source(key, name, text):
    return {'source_key': key, 'source_name': name, 'chunks': [{'text': text, 'location': 'Page 3'}]}


class RftStructureTests(SimpleTestCase):
    def test_prescribed_lists_drive_distinct_plans_and_keep_sources(self):
        base = load_authored_config()
        for first, second in [('Work schedule', 'Quality assurance'), ('Quality assurance', 'Form of acknowledgement')]:
            with self.subTest(first=first):
                tender = source('rft', 'Request for Tender.pdf',
                                f'The technical proposal shall follow the following order:\n1. {first}')
                tender['folder'] = 'Tender'
                tender['chunks'].append({'location': 'Page 4', 'text': f'2. {second}'})
                outline = derived_structure([tender], None, 'snapshot', 'No table', base['standard_order'])
                analysis = analyse([tender], [], structure=outline)
                manifest = analysis['submission_manifest']
                self.assertEqual([row['page'] for row in manifest['sections']], [3, 4])
                self.assertEqual(manifest['order_instruction']['location'], 'Page 3')
                if second.startswith('Form'):
                    self.assertTrue(any(row['page'] == 4 for row in manifest['forms']))
                planned = derived_structure([tender], analysis, 'snapshot', 'No table', base['standard_order'])
                self.assertEqual(planned, outline)
                cfg = structure_config(base, planned)
                files = {row['key']: row['key'] + '.docx' for row in cfg['sections']}
                self.assertEqual([e['label'] for e in build_plan(cfg, files) if e['toc'] and e['key'] != 'letter'],
                                 [f'1 {first}', f'2 {second}'])
                self.assertEqual(cfg['templates'], base['templates'])

    def test_nested_order_and_conflicting_or_unordered_lists(self):
        lead = 'Technical proposal must be submitted in the following order:\n'
        tender = source('rft', 'RFT.pdf', lead + '1. Execution\n1.1 Work schedule\n2. Attachment A | Attach CVs')
        outline = derived_structure([tender], None, 'snapshot', 'No table', ['Standard'])
        self.assertEqual(outline['sections'][1]['parent'], '1')
        self.assertIn('SUB-2', analyse([tender], [], structure=outline)['submission_manifest']['attachments'])
        other = source('second', 'RFT revised.pdf', lead + '1. Quality\n2. Schedule')
        conflict = derived_structure([tender, other], None, 'snapshot', 'No table', ['Standard'])
        self.assertIn('Conflicting', conflict['derived_reason'])
        checklist = source('list', 'RFT.pdf', 'Technical proposal shall include:\na) Schedule\nb) Personnel')
        fallback = derived_structure([checklist], None, 'snapshot', 'No table', ['Standard'])
        self.assertEqual([r['title'] for r in fallback['sections']], ['Standard'])

    def setUp(self):
        self.rft = source('rft', 'Request for Tender.pdf',
                          'Appendix 8\nTECHNICAL BID STRUCTURE\n1. Quality assurance\n'
                          '3. Work schedule (If applicable) | Provide the accepted baseline')

    def test_outline_controls_title_order_and_numbers(self):
        structure = extract_structure([self.rft], lambda _: None)
        self.assertEqual(structure['appendix'], '8')
        self.assertEqual(structure['sections'][1]['applicability'], 'If applicable')
        self.assertEqual(structure['sections'][1]['location'], 'Page 3')
        cfg = structure_config(load_authored_config(), structure)
        self.assertEqual(review_units(cfg)[2:], [('quality', '1 Quality assurance'), ('schedule', '3 Work schedule')])
        # An RFT-driven binder lists the sections that produced a document (authored.build_plan).
        files = {'quality': 'quality.docx', 'schedule': 'schedule.docx'}
        self.assertEqual([e['label'] for e in build_plan(cfg, files) if e['toc']],
                         ['1 Quality assurance', '3 Work schedule'])

    def test_adjacent_note_does_not_hide_a_numbered_child(self):
        rows = _table_rows([
            ['Section 2', 'Technical Bid', 'Submit the following:'],
            ['Note to bidder: Enclose the schedule.', None, '1. Execution strategy'],
            [None, None, '2. Work schedule'],
        ], self.rft, 'Page 3')
        self.assertEqual([row['number'] for row in rows], ['2', '2.1', '2.2'])
        self.assertIn('Enclose the schedule.', rows[0]['instructions'])

    def test_latest_complete_replacement_is_used_and_partial_change_requires_review(self):
        old = source('tb1', 'Tender Bulletin 1.docx',
                     'Appendix 8 is replaced in full.\nTECHNICAL BID STRUCTURE\n1. Qualifications')
        new = source('tb2', 'Tender Bulletin 2.docx',
                     'Appendix 8 is replaced in full.\nTECHNICAL BID STRUCTURE\n1. Resources\n1.1. Key personnel')
        outline = extract_structure([self.rft, old, new], lambda _: None)
        self.assertEqual([row['source_key'] for row in outline['sections']], ['tb2', 'tb2'])
        self.assertEqual(outline['sections'][1]['parent'], '1')
        partial = source('tb3', 'Tender Bulletin 3.docx', 'Amend Appendix 8 to add the quality plan.')
        with self.assertRaisesMessage(RFTStructureError, 'Tender Bulletin 3'):
            extract_structure([self.rft, new, partial], lambda _: None)
        correction = {'governing_source_key': 'rft', 'sections': [{
            'number': '1', 'title': 'Quality plan', 'instructions': '', 'source_key': 'tb3', 'location': 'Page 3',
        }]}
        self.assertEqual(extract_structure([self.rft, partial], lambda _: None,
                                           correction=correction)['sections'][0]['source_key'], 'tb3')

    def test_named_instruction_attachment_must_be_selected(self):
        rft = source('rft', 'Request for Tender.pdf',
                     'TECHNICAL BID STRUCTURE\n1. Submit as per the attached document named Bid Checklist.')
        with self.assertRaisesMessage(RFTStructureError, 'single selected Bid Checklist'):
            extract_structure([rft], lambda _: None)
        checklist = source('checklist', 'Bid Checklist.pdf', 'Scope must include a witnessed test.')
        rows = extract_structure([rft, checklist], lambda _: None)['sections']
        self.assertEqual(rows[0]['instruction_source']['source_key'], 'checklist')

    def test_publication_requires_both_coverage_and_review_of_evidence(self):
        result = validate_publication([
            {'key': 'schedule', 'approved': False, 'attachments': [{'id': 'radai-1'}]},
        ], [], [], requirement_ids={'REQ-1'}, evidence_ids=set(), requirements=[{'id': 'REQ-1'}],
            build_findings=[], section_titles=[('schedule', '1 Work schedule')], rft_driven=True)
        self.assertFalse(result['ready'])
        self.assertEqual(result['blockers'], ['section_not_approved:schedule', 'tender_requirements_unaddressed:1'])
