"""Submission-order outlines: a tender that orders its technical submission in a numbered
"Notes to Tenderer – Tenderer Data Requirement" table (QAPCO RFQ P05-01-216), not an ADNOC
"Technical Bid Structure"."""
import re

import pymupdf
from django.test import SimpleTestCase

from apps.sales.rft_structure import (RFTStructureError, _classify, _front_documents, _sub_parts,
                                      _submission_row, correction_sources, extract_structure, structure_config)

MARK = 'Notes to Tenderers - Tenderer Data Requirement'
ORDER = 'Bidders are required to set the technical submission in the below order.'
WIDTHS = (40, 330, 40, 40, 80)


def table_pdf(pages):
    """A PDF whose pages carry a header line, a ruled table and optional text under it."""
    document = pymupdf.open()
    for header, rows, tail in pages:
        page = document.new_page(width=595, height=842)
        page.insert_text((50, 60), header, fontsize=10)
        y = 90
        for row in rows:
            x = 50
            for width, cell in zip(WIDTHS, row):
                page.draw_rect(pymupdf.Rect(x, y, x + width, y + 30), color=(0, 0, 0), width=0.8)
                page.insert_textbox(pymupdf.Rect(x + 2, y + 4, x + width - 2, y + 28), cell, fontsize=7)
                x += width
            y += 30
        if tail:
            page.insert_text((50, y + 40), tail, fontsize=9)
    data = document.tobytes()
    document.close()
    return data


def row(number, text):
    return [str(number), text, '', '', '']


HEADER = ['S. N', 'Description', 'Submitted', '', 'Remarks']
NOTES = 'Important Notes and conditions: 1) Mandatory requirement - Core business. 2) Office visit.'
QUESTIONNAIRE = ('Request for Bidder HSE Performance Demonstration',
                 [row(1, 'HSE Policy'), row(2, 'HSE Organization Chart'), row(3, 'Incident reporting')], '')


def binder(rows_page_1, rows_page_2):
    return table_pdf([
        ('INVITATION TO TENDER', [], ''),
        (f'{MARK}  {ORDER}', [HEADER, *rows_page_1], ''),
        (MARK, rows_page_2, NOTES),
        QUESTIONNAIRE,
    ])


def source(key, path, text):
    return {'source_key': key, 'source_path': path, 'chunks': [{'text': text, 'location': 'Page 1, part 1'}]}


TENDER_TEXT = f'INVITATION TO TENDER\n{MARK}\n{ORDER}'


class SubmissionOrderOutlineTests(SimpleTestCase):
    def outline(self, data, sources=None):
        sources = sources or [source('binder', '02_Tender/02_RFT/TD Drawings.pdf', TENDER_TEXT)]
        return extract_structure(sources, lambda item: data if item['source_key'] == 'binder' else None)

    def test_rows_follow_the_table_and_stop_before_the_questionnaire_and_notes(self):
        data = binder([row(1, 'Signed Secrecy Declaration and Form of Acknowledgment'),
                       row(2, 'Copy of valid Tax Card (for local companies)')],
                      [row(3, 'Compliance with quality requirements: Quality Assurance & Control (SOW:13).'),
                       row(4, 'Local office in Qatar - is mandatory')])  # base-14 fonts print "–" as "?"
        structure = self.outline(data)
        self.assertEqual(structure['form'], 'submission_order')
        self.assertEqual([r['number'] for r in structure['sections']], ['1', '2', '3', '4'])
        self.assertEqual([r['location'] for r in structure['sections']], ['Page 2', 'Page 2', 'Page 3', 'Page 3'])
        self.assertEqual([r['title'] for r in structure['sections']][1:],
                         ['Copy of valid Tax Card', 'Compliance with quality requirements', 'Local office in Qatar'])
        self.assertIn('Quality Assurance & Control', structure['sections'][2]['instructions'])
        self.assertEqual([r['handler'] for r in structure['sections']],
                         ['tender_forms', 'company_documents', 'quality', 'bid_input'])

    def test_a_gap_or_duplicate_requires_a_reviewed_correction(self):
        data = binder([row(1, 'Signed Secrecy Declaration'), row(2, 'Copy of valid Tax Card')],
                      [row(4, 'Local office in Qatar')])
        with self.assertRaisesMessage(RFTStructureError, 'not numbered 1 to 3 (missing 3)'):
            self.outline(data)
        data = binder([row(1, 'Signed Secrecy Declaration'), row(2, 'Copy of valid Tax Card')],
                      [row(2, 'Local office in Qatar')])
        with self.assertRaisesMessage(RFTStructureError, 'repeated 2'):
            self.outline(data)

    def test_governing_binder_is_found_by_folder_or_content_not_only_its_name(self):
        data = binder([row(1, 'Signed Secrecy Declaration')], [row(2, 'Local office in Qatar')])
        rates = source('rates', '02_Tender/02_RFT/Schedule of Rates.xlsx', 'Schedule of Rates Table 1')
        bulletin = source('tb1', '02_Tender/03_TBs/TB1.pdf', 'Tender Bulletin No.1 QAPCO response')
        structure = self.outline(data, [source('binder', '02_Tender/02_RFT/TD Drawings.pdf', TENDER_TEXT),
                                        rates, bulletin])
        self.assertEqual(structure['rft_source'], 'binder')
        self.assertEqual({item['key'] for item in correction_sources([rates, bulletin])}, {'rates', 'tb1'})
        loose = source('binder', 'Tender/TD Drawings.pdf', TENDER_TEXT)  # the invitation marks it
        self.assertEqual(self.outline(data, [loose])['rft_source'], 'binder')
        with self.assertRaisesMessage(RFTStructureError, 'No selected governing RFT'):
            self.outline(data, [rates, bulletin])

    def test_sub_parts_and_handlers_of_the_qapco_rows(self):
        def make(number, text):
            return _submission_row(str(number), text, {'source_key': 'b', 'source_path': 'b.pdf'}, 'Page 18')

        item17 = make(17, 'Bidder to submit the following documents: a) Verification of existing capacity, company '
                          'sizes, resources, tools and supports b) AVEVA & digitalization expertise references in oil, '
                          'gas & petrochemicals c) Qualified samples of different drawings established by the '
                          'Contractor d) Project execution plan, master schedule, assumption list, project '
                          'deliverables and ICS security check list e) Submission of manpower resumes for Type 2 '
                          '(SOW Item 2.2 Part-2- site Manpower) and results of interviews. f) Manpower histogram for '
                          'Contractor inhouse office work for Type 1 (SOW Item 2.1) and results of interviews.')
        self.assertEqual([(p['label'], p['handler']) for p in _sub_parts(item17)],
                         [('a', 'bid_input'), ('b', 'experience'), ('c', 'drawing_samples'), ('d', 'execution'),
                          ('e', 'personnel'), ('f', 'bid_input')])
        item24 = make(24, 'Bidder is required to fill the attached HSE Questionnaires // mandatory requirement. To '
                          'provide Company HSE plan procedure adopted within the company as well as project specific '
                          'HSE plan for this contract // mandatory requirement.')
        self.assertEqual([p['title'] for p in _sub_parts(item24)],
                         ['HSE questionnaire', 'Company HSE plan and procedures', 'Project-specific HSE plan'])
        item27 = make(27, 'Comply with the project management requirements: (SOW: 8;11;12 Submission of project '
                          'execution plan, Master schedule, Assumption list, project deliverables and compliance to '
                          'ICS security check list)')
        self.assertEqual([p['handler'] for p in _sub_parts(item27)],
                         ['execution', 'schedule', 'bid_input', 'deliverables', 'tender_forms'])
        self.assertEqual(make(27, item27['source_title'])['title'], 'Comply with the project management requirements')
        handlers = {number: _classify(make(number, text)['title']) for number, text in {
            8: 'To confirm compliance with QAPCO standard HSE procedures - Mandatory requirement.',
            15: 'Confirmation letter stating full compliance with QAPCO scope of work (Appendix A) as per the given specs.',
            20: 'Compliance with quality requirements: Quality Assurance & Control (SOW:13-Submission of ISO 9001:2015).',
            21: 'QAPCO dedicated technical and HSE team will visit the Bidder offices & facilities to verify the capacity.',
            22: 'Confirm compliance with contract terms and conditions (QAPCO Standard Services CONTRACT).',
            23: "Written confirmation on full Compliance with QAPCO's Contractor Safety Rules and Regulations.",
        }.items()}
        self.assertEqual(handlers, {8: 'confirmation', 15: 'confirmation', 20: 'quality', 21: 'office_visit',
                                    22: 'confirmation', 23: 'confirmation'})

    def test_assembly_plan_shares_repeated_submissions_and_marks_unsigned_and_blocking_items(self):
        from proposal_engine.authored import load_authored_config

        src = {'source_key': 'b', 'source_path': 'b.pdf'}

        def make(number, text):
            row = _submission_row(str(number), text, src, 'Page 18')
            row['sub_parts'] = _sub_parts(row)
            row['handler'] = 'parts' if row['sub_parts'] else _classify(row['title'])
            return row

        rows = [
            make(1, 'Copy of valid Tax Card (for local companies)'),
            make(2, 'Bidder to submit the following documents: a) Qualified samples of different drawings established '
                    'by the Contractor b) Project execution plan, master schedule, assumption list, project '
                    'deliverables and ICS security check list'),
            make(3, 'Confirm compliance with contract terms and conditions (QAPCO Standard Services CONTRACT).'),
            make(4, 'Comply with the project management requirements: (SOW: 8;11;12 Submission of project execution '
                    'plan, Master schedule, Assumption list, project deliverables and compliance to ICS security check list)'),
            make(5, 'Submission of qualified samples of different drawings established by the Contractor [SOW 5;5.1]'),
            make(6, 'Local office in Qatar - is mandatory'),
        ]
        front = [{'number': 'F1', 'key': 'nda', 'title': 'Signed NDA', 'instructions': 'IT.12 b) Signed copy of NDA',
                  'source_key': 'b', 'source': 'b.pdf', 'location': 'Page 6', 'handler': 'tender_forms'}]
        cfg = structure_config(load_authored_config(), {'form': 'submission_order', 'rft_source': 'b',
                                                        'sections': rows, 'front': front})
        by_key = {section['key']: section for section in cfg['sections']}
        self.assertEqual([s['number'] for s in cfg['sections'][3:]],
                         ['F1', '1', '2', '2.a', '2.b', '3', '4', '4.a', '4.b', '4.c', '4.d', '4.e', '5', '6'])
        self.assertEqual(by_key['rft-2-a']['shared_from'], ['rft-5'])
        self.assertEqual(by_key['rft-2-b']['shared_from'], ['rft-4-a', 'rft-4-b', 'rft-4-c', 'rft-4-d', 'rft-4-e'])
        self.assertEqual(by_key['rft-2-b']['parts'], [])          # drafted once, at item 4
        execution = by_key['rft-4-a']
        self.assertEqual(len(execution['parts']), 1)               # written new for this tender's scope
        self.assertNotIn('position', execution['parts'][0]['rft_row'])   # no fixed text for one project
        self.assertNotIn('blocking', execution)
        from apps.sales.deterministic_authoring import applicability_part
        blocks, _, _ = applicability_part(execution['parts'][0], [], {'rft_number': 'X-00-001', 'rft_kind': 'RFQ'})
        self.assertTrue(blocks[0]['text'].startswith('Item 4 of the technical submission table of RFQ X-00-001 requires'))
        self.assertTrue(blocks[1]['text'].startswith("[Insert Rejlers' response"))
        self.assertNotIn('shared_from', by_key['rft-5'])          # the standalone item owns it
        self.assertTrue(by_key['rft-3']['unsigned'])
        self.assertEqual(by_key['rft-3']['approval'], 'management')
        self.assertIn('blocking', by_key['rft-6'])
        self.assertEqual(by_key['rft-1']['kind'], 'evidence')
        self.assertTrue(cfg['submission_form'] and cfg['rft_driven'])

        # A required section without content is reported missing (blocking), never printed empty.
        from proposal_engine.authored import missing_sections, print_shared_sections
        enclosed = {'rft-front-nda': ['nda.pdf'], 'rft-1': ['tax.pdf'], 'rft-5': ['samples.pdf']}
        produced = {'cover': 'c.pdf', 'letter': 'l.pdf', **enclosed, 'rft-3': 's3.docx', 'rft-6': 's6.docx'}
        print_shared_sections(cfg, produced)
        self.assertEqual(produced['rft-2-a'], ['samples.pdf'])  # printed in full at 2.a as well
        missing = {entry['key']: entry for entry in missing_sections(cfg, produced, {**enclosed,
                                                                                     'rft-2-a': ['samples.pdf']})}
        self.assertNotIn('rft-1', missing)                       # enclosed
        self.assertNotIn('rft-2-a', missing)                     # shared from item 5
        self.assertNotIn('rft-2', missing)                       # a divider is not a submission
        # The drafted statement is printed unsigned; it blocks until the signed copy replaces it.
        self.assertEqual(missing['rft-3']['reason'], 'printed unsigned; upload the signed copy')
        self.assertEqual(by_key['rft-3']['evidence_mode'], 'replace')
        signed = {entry['key'] for entry in missing_sections(cfg, produced, {**enclosed, 'rft-3': ['signed.pdf']})}
        self.assertNotIn('rft-3', signed)
        self.assertEqual(missing['rft-4-a']['reason'], 'no content')
        self.assertEqual(missing['rft-6']['reason'], 'required documents not enclosed')   # text alone is not enough
        self.assertIn('blocks publication', missing['rft-6']['blocking'])
        self.assertEqual(missing_sections({**cfg, 'submission_form': False}, produced), [])   # ADNOC unchanged

    def test_reviewed_correction_may_carry_the_printed_bid_number(self):
        from apps.sales.rft_structure import validate_correction

        row = {'number': '1', 'title': 'Signed tender forms', 'instructions': 'x', 'source_key': 'b', 'location': 'Page 17'}
        base = {'snapshot': 's', 'governing_source_key': 'b', 'reason': 'Reviewed titles', 'sections': [row]}
        self.assertEqual(validate_correction({**base, 'display_reference': 'Q-101932'}, 's')['display_reference'],
                         'Q-101932')
        self.assertEqual(validate_correction(dict(base), 's'), base)        # optional
        for bad in ('101932', 'Q-1', 'Q-101932; DROP', 7):
            with self.assertRaises(RFTStructureError):
                validate_correction({**base, 'display_reference': bad}, 's')

    def test_reviewed_correction_may_carry_printed_titles_and_the_tender_reference(self):
        from apps.sales.rft_structure import validate_correction

        row = {'number': '1', 'title': 'Signed tender forms', 'instructions': 'x', 'source_key': 'b', 'location': 'Page 17'}
        base = {'snapshot': 's', 'governing_source_key': 'b', 'reason': 'Reviewed titles', 'sections': [row]}
        good = {**base, 'tender_reference': 'RFQ-0001', 'printed_titles': {'F1': 'Signed Form', '17.a': 'Capacity'}}
        self.assertEqual(validate_correction(good, 's')['printed_titles']['17.a'], 'Capacity')
        for bad in ({'tender_reference': ''}, {'tender_reference': 'x' * 81}, {'printed_titles': ['F1']},
                    {'printed_titles': {'not a number': 'Title'}}, {'printed_titles': {'1': ''}},
                    {'printed_titles': {'1': 'x' * 201}}):
            with self.subTest(bad=bad), self.assertRaises(RFTStructureError):
                validate_correction({**base, **bad}, 's')

    def test_technical_envelope_scan_blocks_prices_and_unfilled_fields(self):
        import tempfile
        from pathlib import Path

        from proposal_engine.authored import client_profile, other_client_names
        from proposal_engine.client_content import scan_technical_files

        cfg = {'submission_form': True, 'sections': [
            {'key': 'rft-14', 'number': '14', 'title': 'Mobilization Plan'},
            {'key': 'rft-6', 'number': '6', 'title': 'Bank Details Letter'},
            {'key': 'rft-12', 'number': '12', 'title': 'Reference List: Petrochemical, Oil and Gas'},
            {'key': 'rft-16', 'number': '16', 'title': 'Software, Tools, Printers and Plotters'}]}
        pages = ['Mobilisation within 3 weeks. Rate QAR 1,200 per drawing.', 'Account balance USD 25,000',
                 'Project value 4.5 M AED', 'AutoCAD 2022 [Insert number of licences]', 'Drafted [Insert date]']
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'binder.pdf'
            doc = pymupdf.open()
            for text in pages:
                doc.new_page().insert_text((72, 72), text)
            doc.save(str(path))
            doc.close()
            page_map = [{'section': 'rft-14', 'page': 1}, {'section': 'rft-6', 'page': 2},
                        {'section': 'rft-12', 'page': 3}, {'section': 'rft-16', 'page': 4},
                        {'section': 'rft-14', 'page': 5, 'editable': True}]
            findings = []
            scan_technical_files(path, page_map, cfg, findings)
            self.assertEqual([(severity, code) for severity, code, _ in findings],
                             [('ERROR', 'PRICE_IN_TECHNICAL_ENVELOPE'), ('ERROR', 'UNRESOLVED_PROPOSAL_FIELD')])
            self.assertIn('14 Mobilization Plan', findings[0][2])
            self.assertIn('QAR 1,200', findings[0][2])
            self.assertIn('16 Software', findings[1][2])        # drafted pages are checked by validate_outputs
            ignored = []
            scan_technical_files(path, page_map, {**cfg, 'submission_form': False}, ignored)
            self.assertEqual(ignored, [])                          # ADNOC unchanged

            doc = pymupdf.open()
            for text in ('Comply with ADNOC/COMPANY specifications', 'ADNOC Onshore, Asab FEED (reference)'):
                doc.new_page().insert_text((72, 72), text)
            path2 = Path(folder) / 'hse.pdf'
            doc.save(str(path2))
            doc.close()
            cfg['sections'].append({'key': 'rft-24-c', 'number': '24.c', 'title': 'Project-specific HSE plan'})
            pages2 = [{'section': 'rft-24-c', 'page': 1, 'editable': True},
                      {'section': 'rft-12', 'page': 2, 'editable': True}]
            # Any configured client other than this tender's is wrong-client text (settings, not code).
            other = []
            scan_technical_files(path2, pages2, cfg, other, other_clients=other_client_names({'client': 'TAQA'}))
            self.assertEqual([(code, text.split(':')[0]) for _, code, text in other],
                             [('OTHER_CLIENT_TEXT', '24.c Project-specific HSE plan')])   # references may name others
            own = []
            scan_technical_files(path2, pages2, cfg, own, other_clients=other_client_names({'client': 'ADNOC Onshore'}))
            self.assertEqual(own, [])
        self.assertEqual(client_profile({'company_name': 'ADNOC Onshore'})['name'], 'ADNOC')
        self.assertEqual(client_profile({'client': 'Abu Dhabi National Oil Company'})['name'], 'ADNOC')
        self.assertEqual(client_profile({'client': 'Unlisted Client Ltd'}), {})
        self.assertIsNotNone(other_client_names({'client': 'Unlisted Client Ltd'}).search('TAQA'))

    def test_sections_archive_has_one_file_per_item_and_leaves_out_missing_ones(self):
        import io
        import tempfile
        import zipfile
        from pathlib import Path

        from apps.sales.proposal_sections_archive import INTERNAL_MARK, build_archive, missing_report, stamp_internal

        cfg = {'sections': [
            {'key': 'cover', 'kind': 'cover', 'title': 'Cover'}, {'key': 'letter', 'kind': 'letter', 'title': 'Letter'},
            {'key': 'toc', 'kind': 'toc', 'title': 'Contents'},
            {'key': 'rft-front-nda', 'kind': 'evidence', 'number': 'F1', 'title': 'Signed NDA'},
            {'key': 'rft-2', 'kind': 'evidence', 'number': '2', 'title': 'Commercial Registration Certificate'},
            {'key': 'rft-17', 'kind': 'divider', 'number': '17', 'title': 'Technical Capability and Execution'},
            {'key': 'rft-17-a', 'kind': 'evidence', 'number': '17.a', 'title': 'Drawing samples', 'parent': 'rft-17'},
            {'key': 'rft-17-b', 'kind': 'authored', 'number': '17.b', 'title': 'Project execution plan',
             'parent': 'rft-17'},
            {'key': 'rft-25', 'kind': 'evidence', 'number': '25', 'title': 'Unpriced Commercial Proposal'}]}
        pages = {'cover': [1, 1], 'letter': [2, 2], 'toc': [3, 3], 'rft-front-nda': [4, 4], 'rft-2': [5, 6],
                 'rft-17-a': [7, 7], 'rft-17-b': [8, 9]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'binder.pdf'
            doc = pymupdf.open()
            for number in range(1, 10):
                doc.new_page().insert_text((72, 72), f'page {number}')
            doc.save(str(path))
            doc.close()
            data, manifest = build_archive(cfg, path, pages)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()
                with pymupdf.open(stream=archive.read('02 Commercial Registration Certificate.pdf')) as part:
                    self.assertEqual([p.get_text().strip() for p in part], ['page 5', 'page 6'])
            self.assertEqual(names, ['00 Covering Letter.pdf', 'F1 Signed NDA.pdf',
                                     '02 Commercial Registration Certificate.pdf',
                                     '17 Technical Capability and Execution/17.a Drawing samples.pdf',
                                     '17 Technical Capability and Execution/17.b Project execution plan.pdf'])
            self.assertFalse(any('25' in name or 'Contents' in name for name in names))   # missing, TOC
            self.assertEqual(sum(item['pages'] for item in manifest), 7)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                with pymupdf.open(stream=archive.read('00 Covering Letter.pdf')) as letter:
                    self.assertEqual([p.get_text().strip() for p in letter], ['page 2'])   # letter only
            stamp_internal(path)
            with pymupdf.open(str(path)) as stamped:
                self.assertTrue(all(INTERNAL_MARK in page.get_text() for page in stamped))
        report = missing_report('Q-101932', 'Q-102145', [
            {'number': '25', 'title': 'Unpriced Commercial Proposal', 'reason': 'no content',
             'evidence': ['Unpriced commercial proposal']}],
            [{'severity': 'ERROR', 'code': 'PRICE_IN_TECHNICAL_ENVELOPE', 'message': '14 Mobilization Plan: QAR 1,200'},
             {'severity': 'WARN', 'code': 'X', 'message': 'not blocking'}])
        self.assertIn('25       Unpriced Commercial Proposal (no content)\n           [ ] Unpriced commercial proposal', report)
        self.assertIn('PRICE_IN_TECHNICAL_ENVELOPE', report)
        self.assertNotIn('not blocking', report)

    def test_hse_questionnaire_evidence_folders_in_the_outline_and_the_zip(self):
        import io
        import tempfile
        import zipfile
        from pathlib import Path

        from apps.sales.proposal_sections_archive import build_archive
        from proposal_engine.authored import load_authored_config

        row = _submission_row('24', 'Submission of HSE Questionnaire, company HSE plan and procedures and '
                                    'project specific HSE plan', {'source_key': 'b'}, 'Page 19')
        row['title'] = 'HSE Questionnaire and HSE Plans'
        row['sub_parts'] = _sub_parts(row)
        row['handler'] = 'parts'
        # Without folders in the tender data the questionnaire is one enclosed document.
        plain = structure_config(load_authored_config(), {'form': 'submission_order', 'sections': [row], 'front': []})
        plain_children = [s for s in plain['sections'] if s.get('parent') == 'rft-24']
        self.assertEqual([s['number'] for s in plain_children], ['24.a', '24.b', '24.c'])
        self.assertNotIn('hse_folder', plain_children[-1])
        # The folders the tender's questionnaire lists (recorded in the reviewed correction).
        folders = [{'name': 'Policy', 'items': ['A. Policy statement']},
                   {'name': 'Organisation', 'items': ['A. Organisation chart', 'B. CVs']},
                   {'name': 'Incident Reporting', 'items': ['A. Investigation procedure', 'B. Sample reports']}]
        cfg = structure_config(load_authored_config(), {'form': 'submission_order', 'sections': [row], 'front': [],
                                                        'hse_folders': folders})
        children = [s for s in cfg['sections'] if s.get('parent') == 'rft-24']
        self.assertEqual([s['number'] for s in children], ['24.a', '24.a.1', '24.a.2', '24.a.3', '24.b', '24.c'])
        self.assertEqual(children[3]['title'], 'HSE Folder 03 - Incident Reporting')
        self.assertEqual(children[3]['checklist'][1], 'B. Sample reports')
        self.assertEqual(children[-1]['hse_folder'], [4, 'Preliminary HSE Plan'])
        from proposal_engine.authored import missing_sections
        procedure_only = missing_sections(cfg, {'rft-24-a-folder-03': ['p.pdf']}, {'rft-24-a-folder-03': ['p.pdf']})
        folder3 = next(m for m in procedure_only if m['key'] == 'rft-24-a-folder-03')
        self.assertEqual(folder3['reason'], 'enclosed documents still to be checked against every listed requirement')
        self.assertEqual(folder3['enclosed'], ['p.pdf'])
        pages = {'rft-24-a': [1, 1], 'rft-24-a-folder-03': [2, 3], 'rft-24-c': [4, 5]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'binder.pdf'
            doc = pymupdf.open()
            for _ in range(5):
                doc.new_page()
            doc.save(str(path))
            doc.close()
            data, _ = build_archive(cfg, path, pages)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()
        top = '24 HSE Questionnaire and HSE Plans'
        self.assertIn(f'{top}/Folder 03 Incident Reporting/24.a.3 HSE Folder 03 - Incident Reporting.pdf', names)
        self.assertIn(f"{top}/Folder 04 Preliminary HSE Plan/24.c {children[-1]['title']}.pdf", names)
        self.assertIn(f"{top}/24.c {children[-1]['title']}.pdf", names)       # printed in both places
        self.assertFalse(any('Folder 01' in name for name in names))          # empty folders left out

    def test_missing_documents_print_the_client_form_or_an_upload_page(self):
        import tempfile
        from pathlib import Path

        from apps.sales.rft_structure import form_pages, validate_correction
        from proposal_engine.authored import (build_plan, load_authored_config, missing_sections,
                                              place_missing_documents, print_shared_sections)

        self.assertEqual(form_pages('14-15,13'), [14, 15, 13])
        row = {'number': '1', 'title': 'Forms', 'instructions': 'x', 'source_key': 'b', 'location': 'Page 17'}
        base = {'snapshot': 's', 'governing_source_key': 'b', 'reason': 'r', 'sections': [row]}
        validate_correction({**base, 'tender_forms': [{'number': 'F1', 'pages': '266'},
                                                      {'number': '27.e', 'pages': '194-199'}]}, 's')
        with self.assertRaises(RFTStructureError):
            validate_correction({**base, 'tender_forms': [{'number': 'F1', 'pages': 'all'}]}, 's')

        def make(number, text):
            r = _submission_row(str(number), text, {'source_key': 'b'}, 'Page 18')
            r['sub_parts'] = _sub_parts(r)
            r['handler'] = 'parts' if r['sub_parts'] else _classify(r['title'])
            return r

        rows = [make(1, 'Copy of valid Tax Card (for local companies)'),
                make(2, 'Bidder to submit the following documents: a) Qualified samples of different drawings '
                        'established by the Contractor b) Project execution plan, master schedule, assumption list, '
                        'project deliverables and ICS security check list'),
                make(4, 'Comply with the project management requirements: (SOW: 8;11;12 Submission of project '
                        'execution plan, Master schedule, Assumption list, project deliverables and compliance to '
                        'ICS security check list)'),
                make(5, 'Submission of qualified samples of different drawings established by the Contractor')]
        cfg = structure_config(load_authored_config(), {'form': 'submission_order', 'sections': rows, 'front': []})
        with tempfile.TemporaryDirectory() as folder:
            files = {'letter': 'l.pdf', 'rft-4-a': 'pep.docx'}
            kinds = place_missing_documents(cfg, files, {'rft-1': ['tax-form.pdf']}, 'Q-101932', Path(folder))
            print_shared_sections(cfg, files)
            self.assertEqual(kinds['rft-1'], 'form')
            self.assertEqual(files['rft-1'], ['tax-form.pdf'])
            self.assertEqual(kinds['rft-5'], 'upload')
            self.assertEqual(kinds['rft-2-a'], 'upload')            # its only owner (5) is an upload page
            self.assertNotIn('rft-2-b', kinds)                       # prints 4.a-4.e in full
            self.assertEqual(len(files['rft-2-b']), 5)
            self.assertTrue(Path(files['rft-5']).exists())
            missing = {m['key']: m for m in missing_sections(cfg, files, {}, [], kinds)}
            self.assertIn('blank form', missing['rft-1']['reason'])
            self.assertIn('Upload the', missing['rft-5']['reason'])
            self.assertIn('4.b', missing['rft-2-b']['reason'])       # shared item open while its owners are
            plan = {entry['key']: entry for entry in build_plan(cfg, files)}
            self.assertTrue(plan['rft-5']['divider'])                # the Rejlers divider precedes every item
            self.assertTrue(plan['rft-1']['divider'])
            self.assertFalse(plan['rft-2-b']['toc'])                 # sub-items stay out of the contents
            self.assertTrue(plan['rft-2']['toc'])

    def test_template_guard_cover_logos_toc_pages_and_client_neutral_text(self):
        import tempfile
        from pathlib import Path

        from docx import Document

        from apps.sales.deterministic_authoring import CALL_OFF_SCHEDULE_ITEMS, _client_neutral, bid_input_part
        from proposal_engine.authored import (TemplateChanged, cover_document, load_authored_config, uae_tender,
                                              verify_template)
        from proposal_engine.docxkit import build_frontmatter, toc_lines

        config = load_authored_config()
        verify_template(config)                                     # the committed template is the approved one
        with tempfile.TemporaryDirectory() as folder:
            changed = Path(folder) / 'cover.docx'
            changed.write_bytes(Path(config['templates']['cover']).read_bytes() + b'x')
            with self.assertRaises(TemplateChanged):
                verify_template({**config, 'templates': {**config['templates'], 'cover': str(changed)}})

            # ICV logo: UAE tenders only (ADNOC, or a UAE client); an unknown country keeps it.
            self.assertTrue(uae_tender({'client': 'ADNOC Onshore'}))
            self.assertTrue(uae_tender({'client': 'Borouge', 'client_country': 'United Arab Emirates'}))
            self.assertTrue(uae_tender({'client': 'Borouge'}))
            self.assertFalse(uae_tender({'client': 'QAPCO', 'client_country': 'Qatar'}))
            facts = {'quote_ref': 'Q-101932', 'tender_title': '3 Years Contract for Provision of Design & Drafting',
                     'rft_number': 'P05-01-216', 'revision_line': 'REV 5, 15th DECEMBER 2026'}

            def pictures(client, country):
                path = Path(folder) / f'cover-{country}.docx'
                cover_document(config, {**facts, 'client': client, 'client_country': country}, path)
                return {pr.get('name') for pr in Document(path).element.body.iter(
                    '{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr')}
            qatar, uae = pictures('QAPCO', 'Qatar'), pictures('ADNOC Onshore', 'United Arab Emirates')
            self.assertNotIn(config['templates']['cover_icv_picture'], qatar)
            self.assertEqual(uae - qatar, {config['templates']['cover_icv_picture']})   # nothing else changes

            # Contents: every entry inside the frame; a full page repeats the template's title block.
            entries = [(f'F{n}', 'Signed form') for n in range(1, 5)] + [(str(n), 'Item title') for n in range(1, 30)]
            out = build_frontmatter(config['templates']['divider'], entries, [], Path(folder) / 'toc.docx',
                                    exact_case=True, toc_pages={number: 5 for number, _ in entries})
            text = [p.text for p in Document(out).paragraphs]
            self.assertEqual(sum('TABLE OF CONTENTS' in line for line in text), 3)   # 33 one-line entries, 14 a page
            self.assertEqual(toc_lines('F3', 'Delegation letter / Power of Attorney for the authorised signatory'), 2)
            small = build_frontmatter(config['templates']['divider'], entries[:10], [], Path(folder) / 'toc2.docx',
                                      exact_case=True)
            self.assertEqual(sum('TABLE OF CONTENTS' in p.text for p in Document(small).paragraphs), 1)

        # Standard text and schedule rows for another client: no ADNOC, FEED, EPC or HAZOP wording.
        self.assertEqual(_client_neutral("ADNOC/COMPANY specifications and COP's", {'client': 'QAPCO'}),
                         "COMPANY specifications and COP's")
        self.assertIn('ADNOC/COMPANY', _client_neutral('ADNOC/COMPANY specifications', {'client': 'ADNOC Onshore'}))
        # The schedule rows follow the tender's work type (its title), for any client.
        for client in ('QAPCO', 'ADNOC Onshore'):
            blocks, _, _ = bid_input_part({'key': 'schedule', 'heading': 'MASTER SCHEDULE'}, [],
                                          {'client': client, 'tender_title': 'Provision of Design & Drafting Services'})
            rows = [row[0] for row in blocks[-1]['rows']]
            self.assertEqual(rows, list(CALL_OFF_SCHEDULE_ITEMS))
            self.assertFalse(any(re.search(r'FEED|EPC|HAZ', row) for row in rows))
            study, _, _ = bid_input_part({'key': 'schedule', 'heading': 'WORK SCHEDULE'}, [],
                                         {'client': client, 'tender_title': 'Study & FEED for Miscellaneous Works'})
            self.assertIn('Final study / FEED dossiers and EPC tender packages', [row[0] for row in study[-1]['rows']])

    def test_interview_results_accept_the_reviewer_statement(self):
        from proposal_engine.authored import load_authored_config, missing_sections

        row = _submission_row('18', 'Office manpower histogram (Type 1) and interview results', {'source_key': 'b'},
                              'Page 18')
        row['sub_parts'], row['handler'] = [], 'personnel'
        cfg = structure_config(load_authored_config(), {'form': 'submission_order', 'sections': [row], 'front': []})
        self.assertTrue(next(s for s in cfg['sections'] if s['key'] == 'rft-18')['interview'])
        findings = []
        self.assertEqual(missing_sections(cfg, {'rft-18': 'statement.docx'}, {}, findings), [])
        self.assertEqual([code for _, code, _ in findings], ['INTERVIEW_STATEMENT_ACCEPTED'])
        self.assertEqual([m['key'] for m in missing_sections(cfg, {}, {})], ['rft-18'])

    def test_front_documents_come_from_the_instructions_to_tenderer_only(self):
        binder_source = {'source_key': 'b', 'source_path': 'b.pdf', 'chunks': [
            {'text': 'NON-DISCLOSURE AGREEMENT between QAPCO and NDA counterparty; delegation letter', 'location': 'Page 266'},
            {'text': 'IT.12 SUBMISSION OF TENDERS b) Signed copy of NDA and DPA for Privacy and Confidentiality '
                     'h) Scanned copy of the stamped and signed delegation letter or Power of Attorney.',
             'location': 'Page 6, part 1'},
            {'text': 'IT.3 HSE REQUIREMENTS: sign and submit the acknowledgement of awareness of QAPCO HSE '
                     'procedures', 'location': 'Page 11, part 2'},
        ]}
        front = _front_documents(binder_source)
        self.assertEqual([(item['key'], item['location']) for item in front],
                         [('nda', 'Page 6'), ('dpa', 'Page 6'), ('authority', 'Page 6'),
                          ('hse_acknowledgement', 'Page 11')])
        self.assertEqual([item['number'] for item in front], ['F1', 'F2', 'F3', 'F4'])
