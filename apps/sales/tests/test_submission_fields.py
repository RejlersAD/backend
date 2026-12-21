"""Submission-order proposals: fields, uploads, Finalize, outputs and the bid-folder outputs.

Synthetic, client-neutral data only; no database (SimpleTestCase).
"""
import copy
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pymupdf
from django.test import SimpleTestCase

from apps.sales import proposal_engine_service as svc
from apps.sales import proposal_fields
from apps.sales.proposal_sections_archive import _pdf
from apps.sales.rft_structure import same_outline, with_upload_pages
from proposal_engine.rich_blocks import _project_table, fill_blocks, validate_block


def para(text, rpr=None):
    return {'type': 'paragraph', 'text': text, 'rich': {'ppr': None, 'runs': [{'t': text, 'rpr': rpr}]}}


def table(rows):
    block = {'type': 'table', 'rich': {'tblpr': None, 'grid': [2000, 6000], 'rows': [
        {'trpr': None, 'cells': [{'tcpr': None, 'blocks': [para(value)]} for value in row]} for row in rows]}}
    return _project_table(block)


class FillBlocksTests(SimpleTestCase):
    def test_render_time_fields_fill_copies_and_keep_the_stored_text(self):
        stored = [para('Signed: [Insert CEO signature] on [Insert date]'),
                  table([['Signature', '[Insert CEO signature]'], ['Seal', '[Insert company stamp]']])]
        original = copy.deepcopy(stored)
        out = fill_blocks(stored, {'[Insert date]': '16 December 2026'},
                          ('[Insert CEO signature]', '[Insert company stamp]'))
        self.assertEqual(stored, original)
        runs = out[0]['rich']['runs']
        self.assertEqual([r.get('picture') for r in runs], [None, '[Insert CEO signature]', None])
        self.assertEqual(out[0]['text'], 'Signed:  on 16 December 2026')
        cells = [c['blocks'][0]['rich']['runs'] for row in out[1]['rich']['rows'] for c in row['cells']]
        self.assertEqual(cells[1][0]['picture'], '[Insert CEO signature]')
        self.assertEqual(cells[3][0]['picture'], '[Insert company stamp]')

    def test_nothing_to_fill_returns_the_blocks(self):
        blocks = [para('No fields')]
        self.assertIs(fill_blocks(blocks), blocks)


class SigningSettingTests(SimpleTestCase):
    def setUp(self):
        self.cfg = svc.version_config({'sections': []})
        self.places = {'1 Covering Letter': 'Signed [Insert CEO signature] [Insert company stamp]',
                       '5 Declaration Form': 'witness [Insert CEO signature]', '6 Scope': 'No signing here'}

    def findings(self, facts):
        from proposal_engine.submission_document import signing_findings

        return signing_findings(self.cfg, facts, self.places)

    def test_on_lists_the_documents_and_any_asset_not_stored(self):
        self.assertEqual([f[1] for f in self.findings({})],
                         ['SIGNING_REQUIRED', 'SIGNATURE_NOT_STORED', 'STAMP_NOT_STORED'])
        found = self.findings({'signature_image': 's.png', 'stamp_image': 't.png'})
        self.assertEqual([f[1] for f in found], ['SIGNING_REQUIRED'])
        self.assertEqual(found[0][2], 'Documents to be signed or stamped: 1 Covering Letter (signature and company '
                                      'stamp); 5 Declaration Form (signature).')

    def test_off_still_lists_the_documents_without_asking_for_assets(self):
        self.assertEqual([f[1] for f in self.findings({'signing_off': True})], ['SIGNING_REQUIRED', 'SIGNING_OFF'])

    def test_no_signing_places_no_findings(self):
        from proposal_engine.submission_document import signing_findings

        self.assertEqual(signing_findings(self.cfg, {}, {'6 Scope': 'No signing here'}), [])

    def test_the_switch_is_off_by_default_and_records_who_and_when(self):
        from apps.sales.proposal_workspace import _validate_content
        from rest_framework.exceptions import ValidationError

        self.assertFalse(svc.signing_placed({}))
        self.assertFalse(svc.signing_placed({'signing': None}))
        self.assertTrue(svc.signing_placed({'signing': {'place': True, 'by': '7', 'at': '2030-03-01T09:00:00Z'}}))
        with self.assertRaises(ValidationError):
            _validate_content({'signing': {'place': True, 'by': 7, 'at': 'x'}})

    def test_off_lets_finalize_leave_signing_places_for_hand_signing(self):
        content = {'sections': [], 'signing': {'place': False}, 'build_meta': {'open_fields': [
            {'number': '8', 'section': 'Letter', 'field': '[Insert CEO signature]'},
            {'number': '8', 'section': 'Letter', 'field': '[Insert company stamp]'},
            {'number': '9', 'section': 'Form', 'field': '[Insert name]'}]}}
        self.assertEqual(svc.finalize_blockers(content), ['Field 9 Form: [Insert name]'])
        self.assertFalse(svc.signing_placed(content))

    def test_off_signs_no_original_form_copy(self):
        from proposal_engine.submission_document import sign_original_forms

        self.assertEqual(sign_original_forms(self.cfg, {'signing_off': True}, [('Form A', b'%PDF')]), ([], []))

    def test_the_setting_is_a_true_or_false_choice_with_a_reason(self):
        from rest_framework.exceptions import ValidationError

        for payload in ({'expected_version': 1, 'reason': 'x'}, {'expected_version': 1, 'reason': 'x', 'place': 'off'}):
            with self.assertRaises(ValidationError):
                svc.request_signing_setting(None, 'q', payload)


class FieldCatalogueTests(SimpleTestCase):
    def content(self):
        return {'sections': [
            {'key': 'rft-7', 'number': '7', 'title': 'Contacts', 'blocks': [
                table([['Name', '[Insert name]'], ['Position', '[Insert position]'], ['Email', '[Insert email]'],
                       ['Fax', '[Insert fax]']])]},
            {'key': 'rft-8', 'number': '8', 'title': 'Letter', 'blocks': [
                para('[Insert CEO signature]'), para('Dated [Insert date]'), para('Purpose: Please specify here'),
                para('Office: [Insert registered office in Qatar]')]}]}

    def test_fields_are_classified_and_grouped(self):
        fields = {f['label']: f for f in proposal_fields.catalogue(self.content())}
        self.assertEqual(fields['[Insert name]']['kind'], 'person')
        self.assertEqual(fields['[Insert position]']['kind'], 'person')
        self.assertEqual(fields['[Insert email]']['kind'], 'person')
        self.assertEqual(fields['[Insert fax]']['kind'], 'company')
        self.assertEqual(fields['[Insert CEO signature]']['kind'], 'signature')
        self.assertEqual(fields['[Insert date]']['kind'], 'finalize')
        self.assertEqual(fields['Please specify here']['kind'], 'manual')
        self.assertEqual(fields['[Insert registered office in Qatar]']['kind'], 'manual')
        self.assertEqual(len({fields[k]['group'] for k in ('[Insert name]', '[Insert position]', '[Insert email]')}), 1)

    def test_a_filled_table_cell_survives_validation(self):
        content = self.content()
        block = content['sections'][0]['blocks'][0]
        cell = block['rich']['rows'][0]['cells'][1]['blocks'][0]
        settings = proposal_fields._settings(svc.version_config(content))
        filled = proposal_fields._replace_occurrence(cell, settings['pattern'], 0, 'Jane Doe')
        cell.clear()
        cell.update(filled)
        checked = validate_block(proposal_fields._reproject(block))
        self.assertEqual(checked['rich']['rows'][0]['cells'][1]['blocks'][0]['text'], 'Jane Doe')
        self.assertEqual(checked['columns'], ['Name', 'Jane Doe'])

    def test_replacing_keeps_the_run_formatting_around_the_field(self):
        block = {'type': 'paragraph', 'text': 'Tel. [Insert telephone] (office)',
                 'rich': {'ppr': None, 'runs': [{'t': 'Tel. [Insert ', 'rpr': '<w:rPr><w:b/></w:rPr>'},
                                                {'t': 'telephone] (office)', 'rpr': None}]}}
        settings = proposal_fields._settings(svc.version_config({'sections': []}))
        out = proposal_fields._replace_occurrence(block, settings['pattern'], 0, '+00 0 000 0000')
        self.assertEqual(out['text'], 'Tel. +00 0 000 0000 (office)')
        self.assertEqual(out['rich']['runs'][0]['rpr'], '<w:rPr><w:b/></w:rPr>')

    def test_drafted_tailored_blocks_are_listed_and_filled(self):
        # A tailored build stores drafted (plain) blocks: tables of strings, paragraphs and headings.
        content = {'sections': [{'key': 'rft-7', 'number': '7', 'title': 'Contacts', 'blocks': [
            {'type': 'table', 'columns': ['Item', 'Details'],
             'rows': [['Name', '[Insert name]'], ['Position', '[Insert position]'], ['Mobile', '[Insert mobile]']]},
            {'type': 'heading', 'level': 3, 'text': 'This Agreement takes effect from [Insert date]'},
            {'type': 'paragraph', 'text': 'Purpose [Insert purpose] and [Insert purpose]'},
            {'type': 'bullets', 'items': ['Plotter [Insert plotter model]']}]}]}
        fields = proposal_fields.catalogue(content)
        by_label = {f['label']: f for f in fields}
        self.assertEqual(by_label['[Insert name]']['kind'], 'person')
        self.assertEqual(by_label['[Insert position]']['group'], by_label['[Insert name]']['group'])
        self.assertEqual(by_label['[Insert date]']['kind'], 'finalize')
        self.assertEqual(by_label['[Insert plotter model]']['kind'], 'software')
        settings = proposal_fields._settings(svc.version_config(content))
        blocks = copy.deepcopy(content['sections'][0]['blocks'])
        chosen = {by_label['[Insert name]']['id']: 'Jane Doe', by_label['[Insert plotter model]']['id']: 'X-100',
                  next(f['id'] for f in fields if f['label'] == '[Insert purpose]' and f['id'].endswith('|1')): 'Audit'}
        for fid in sorted(chosen, key=lambda fid: (fid.rsplit('|', 1)[0], -int(fid.rsplit('|', 1)[1]))):
            _, path, occurrence = fid.split('|')
            target = proposal_fields._block_at(blocks, tuple(int(i) for i in path.split('.')))
            proposal_fields._replace_plain(target, settings['pattern'], int(occurrence), chosen[fid])
        self.assertEqual(blocks[0]['rows'][0], ['Name', 'Jane Doe'])
        self.assertEqual(blocks[0]['rows'][1], ['Position', '[Insert position]'])
        self.assertEqual(blocks[2]['text'], 'Purpose [Insert purpose] and Audit')
        self.assertEqual(blocks[3]['items'], ['Plotter X-100'])

    def test_values_cannot_hold_another_field(self):
        with self.assertRaises(Exception):
            proposal_fields._check_value('[Insert name]')
        self.assertEqual(proposal_fields._check_value('  Jane   Doe '), 'Jane Doe')


class FinalizeTests(SimpleTestCase):
    def test_missing_reference_claims_are_rechecked_after_an_edit(self):
        content = self.content([], [{'title': 'Company reference list'}])
        content['build_findings'] = []
        with mock.patch('proposal_engine.client_content.file_text', side_effect=[
                'Reference list is attached.', 'Reference list enclosed.', 'Upload Document', 'Upload Document']):
            svc._check_technical_output(content, 'draft.pdf', 'draft.docx')
            self.assertEqual(len(content['build_meta']['technical_issues']), 2)
            svc._check_technical_output(content, 'edit.pdf', 'edit.docx')
        self.assertEqual(content['build_meta']['technical_issues'], [])
        self.assertEqual(content['build_findings'], [])
        self.assertTrue(svc.finalize_blockers(content))

    def test_technical_conflicts_and_pending_decisions_block_finalization(self):
        content = self.content([])
        content['build_meta'].update(tailored=True, technical_issues=['Word: contradictory duration'])
        content['compliance_matrix'] = [{'requirement_id': 'R1', 'release_required': True, 'release_resolved': False},
                                        {'requirement_id': 'R2', 'release_required': True, 'release_resolved': True}]
        self.assertEqual(svc.finalize_blockers(content),
                         ['Word: contradictory duration', 'Review requirement R1: unresolved'])

    def content(self, open_fields, missing=(), forms=()):
        return {'sections': [], 'build_meta': {'open_fields': list(open_fields), 'missing_sections': list(missing),
                                               'open_forms': list(forms)}}

    def test_finalize_stops_on_every_other_open_item(self):
        content = self.content(
            [{'field': '[Insert company stamp]', 'section': 'Letter', 'number': ''},
             {'field': '[Insert date]', 'section': 'Letter', 'number': ''},
             {'field': '[Insert name]', 'section': 'Contacts', 'number': '7'}],
            [{'title': 'Tax Card', 'items': ['4']}], [{'form': 'F1 NDA', 'reason': 'no stored signature'}])
        content['signing'] = {'place': True, 'by': '7', 'at': '2030-03-01T09:00:00Z'}   # switched ON
        with mock.patch.object(svc, '_signatory_artwork', return_value=(None, None)):
            blockers = svc.finalize_blockers(content)
            self.assertEqual(len(blockers), 5, blockers)
            self.assertTrue(any('[Insert name]' in b for b in blockers))
            self.assertTrue(any('Tax Card' in b for b in blockers))
            self.assertTrue(any('F1 NDA' in b for b in blockers))
            self.assertTrue(any('No company stamp' in b for b in blockers))
            self.assertTrue(any('No signature' in b for b in blockers))
            self.assertFalse(any('[Insert date]' in b or '[Insert company stamp]' in b.split(':')[-1] for b in blockers))
            content['signing'] = {'place': False}   # OFF: nothing to place, nothing missing
            self.assertEqual(len(svc.finalize_blockers(content)), 3)

    def test_only_the_fields_finalize_fills_itself_do_not_stop_it(self):
        content = self.content([{'field': '[Insert company stamp]', 'section': 'Letter'},
                                {'field': '[Insert date]', 'section': 'Letter'}])
        content['signing'] = {'place': True}
        with mock.patch.object(svc, '_signatory_artwork', return_value=('/tmp/sign.png', '/tmp/stamp.png')):
            self.assertEqual(svc.finalize_blockers(content), [])

    def test_issue_setting_draft_and_final(self):
        cfg = {'submission_form': True, 'company': {'signatory': 'Mr. A'}}
        with mock.patch.object(svc, '_signatory_artwork', return_value=(None, None)):
            draft = svc._issue_facts(cfg, '/tmp')
            final = svc._issue_facts(cfg, '/tmp', {'stage': 'final', 'revision': 0, 'date': '2026-12-16'})
        self.assertEqual((draft['issue_stage'], draft['status']), ('draft', 'Draft'))
        self.assertEqual((final['status'], final['revision'], final['date']), ('Rev. 0', 0, '16 December 2026'))
        self.assertEqual(svc._issue_facts({'company': {}}, '/tmp'), {})   # binder (ADNOC) builds: unchanged


class UploadPageTests(SimpleTestCase):
    def test_sections_printing_upload_pages_take_those_uploads(self):
        cfg = {'submission_form': True, 'sections': [
            {'key': 'a', 'kind': 'authored'}, {'key': 'b', 'kind': 'evidence', 'evidence': ['Existing']},
            {'key': 'c', 'kind': 'authored'}]}
        upload = {'type': 'upload', 'title': 'Company Brochure', 'text': 'Upload the Company Brochure', 'rich': {}}
        content = {'sections': [{'key': 'a', 'approved_text': {'name': 'x'}, 'blocks': [para('Text'), upload]},
                                {'key': 'b', 'approved_text': {'name': 'x'}, 'blocks': [upload]},
                                {'key': 'c', 'blocks': [upload]}]}
        out = {s['key']: s for s in with_upload_pages(copy.deepcopy(cfg), content)['sections']}
        self.assertEqual((out['a']['evidence'], out['a']['evidence_mode']), (['Company Brochure'], 'append'))
        self.assertEqual(out['b']['evidence'], ['Existing'])
        self.assertNotIn('evidence', out['c'])   # no approved text: not carried by builds

    def test_binder_configs_are_unchanged(self):
        cfg = {'sections': [{'key': 'a', 'kind': 'authored'}]}
        self.assertIs(with_upload_pages(cfg, {'sections': [{'key': 'a', 'approved_text': {}, 'blocks': []}]}), cfg)

    def test_an_upload_does_not_change_the_outline(self):
        first = {'form': 'submission', 'sections': [{'number': '1'}], 'snapshot': 'aaa', 'outline': 3}
        second = dict(first, snapshot='bbb', outline=2)
        self.assertFalse(same_outline(first, second))
        self.assertTrue(same_outline(first, second, ignore_sources=True))
        self.assertFalse(same_outline(first, dict(second, sections=[{'number': '2'}]), ignore_sources=True))


class ApprovedTextVersionTests(SimpleTestCase):
    def version(self, number, approved, structure):
        sections = [{'key': 'x', 'approved_text': {'name': 'r'}}] if approved else [{'key': 'x'}]
        return SimpleNamespace(version=number, content={'template_version': svc.TEMPLATE_VERSION, 'sections': sections,
                                                        'build_meta': {'rft_structure': structure}})

    def test_a_version_without_approved_text_does_not_lose_it(self):
        structure = {'form': 'submission', 'sections': [1], 'snapshot': 'new'}
        older = self.version(19, True, dict(structure, snapshot='old'))
        latest = self.version(20, False, structure)
        query = mock.MagicMock()
        query.filter.return_value.order_by.return_value = [older]
        with mock.patch.object(svc, 'QuoteTechnicalProposalVersion') as model:
            model.objects = query
            self.assertIs(svc._approved_text_version(None, latest, structure), older)
            self.assertIs(svc._approved_text_version(None, self.version(21, True, structure), structure).version, 21)
            changed = dict(structure, sections=[2])
            self.assertIsNone(svc._approved_text_version(None, latest, changed))


class SectionSplitTests(SimpleTestCase):
    def test_a_section_file_carries_only_its_own_images(self):
        """A LibreOffice PDF shares one resource dictionary across its pages."""
        from PIL import Image

        picture = io.BytesIO()
        Image.effect_noise((900, 900), 120).convert('RGB').save(picture, 'PNG')
        doc = pymupdf.open()
        doc.new_page().insert_image(pymupdf.Rect(50, 50, 500, 500), stream=picture.getvalue())
        doc.new_page().insert_text((72, 72), 'Text only')
        first, second = doc[0], doc[1]
        resources = doc.xref_get_key(first.xref, 'Resources')
        shared = doc.get_new_xref()
        doc.update_object(shared, resources[1] if resources[0] == 'dict' else doc.xref_object(int(resources[1].split()[0])))
        for page in (first, second):
            doc.xref_set_key(page.xref, 'Resources', f'{shared} 0 R')
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'binder.pdf'
            doc.save(str(path))
            with pymupdf.open(str(path)) as source:
                text_only, with_image = _pdf(source, [2]), _pdf(source, [1, 2])
                self.assertLess(len(text_only), 20_000)
                self.assertGreater(len(with_image), 200_000)
                part = pymupdf.open(stream=with_image, filetype='pdf')
                self.assertEqual(part.page_count, 2)
                self.assertEqual(part[0].get_pixmap(dpi=40).samples, source[0].get_pixmap(dpi=40).samples)


class FolderOutputTests(SimpleTestCase):
    def test_the_build_outputs_under_both_numbers_are_outputs(self):
        from apps.sales import proposal_folder_update as folder

        deal = SimpleNamespace(deal_code='Q-100001')
        with mock.patch.object(folder, 'printed_references', return_value={'Q-100001', 'Q-200002'}):
            names = folder.build_output_names(deal)
        for ref in ('Q-100001', 'Q-200002'):
            for suffix in ('Technical Proposal.pdf', 'Technical Proposal.docx', 'Technical Proposal - Sections.zip',
                           'Technical Proposal - Missing Items.txt', 'Technical Proposal - INTERNAL REVIEW ONLY.pdf'):
                self.assertIn(f'{ref} {suffix}', names)

    def test_the_printed_bid_number_is_this_bids_own(self):
        from docx import Document

        from proposal_engine.pipeline import consistency_findings

        with tempfile.TemporaryDirectory() as work:
            document = Document()
            document.add_paragraph('Our Ref. No. Q-200002 Technical Proposal')
            document.save(str(Path(work) / 'letter.docx'))
            results = [SimpleNamespace(status='updated', output='letter.docx', path='letter.docx')]
            new = {'quote_ref': 'Q-100001', 'rft_number': ''}
            self.assertTrue(consistency_findings(results, Path(work), {}, new))
            self.assertFalse(consistency_findings(results, Path(work), {}, dict(new, display_reference='Q-200002')))
