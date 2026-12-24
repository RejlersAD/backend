"""RADAI_PROPOSAL_RULES.md section 14 checks, on synthetic data only (no client or tender text)."""
import re
import tempfile
import unittest
from pathlib import Path

from proposal_engine import rules_check

CONFIG = {'sections': [
    {'key': 'scope', 'number': '2', 'handler': 'narrative'},
    {'key': 'forms', 'number': '9', 'handler': 'tender_forms'},
]}


def _content(blocks, requirements=(), linked=(), matrix=()):
    return {
        'sections': [
            {'key': 'scope', 'title': 'Scope', 'blocks': blocks, 'requirement_ids': list(linked)},
            {'key': 'forms', 'title': 'Forms', 'blocks': [{'type': 'paragraph', 'text': 'Form text ' * 20}]},
        ],
        'requirement_matrix': [{'id': rid, 'requirement_text': f'Requirement {rid}'} for rid in requirements],
        'compliance_matrix': list(matrix),
    }


class RulesCheckTests(unittest.TestCase):
    def test_client_forms_and_open_fields_are_not_drafted_text(self):
        content = _content([{'type': 'paragraph', 'text': 'We will survey the plant.'},
                            {'type': 'paragraph', 'text': '[Insert the start date]'}])
        self.assertEqual(rules_check.drafted_paragraphs(content, CONFIG), [('2 Scope', 'We will survey the plant.')])

    def test_every_requirement_is_answered_flagged_or_confirmed_not_applicable(self):
        content = _content([], requirements=['R1', 'R2', 'R3', 'R4'], linked=['R1'], matrix=[
            {'requirement_id': 'R2', 'compliance_status': 'Open'},
            {'requirement_id': 'R3', 'compliance_status': 'Not applicable', 'reviewed_by': 'A Reviewer'},
        ])
        result = rules_check.content_check(content)
        self.assertFalse(result['pass'])
        self.assertIn('1 answered, 1 flagged for people, 1 confirmed not applicable, 1 unaccounted', result['detail'])
        self.assertTrue(result['items'][0].startswith('R4'))
        # Not applicable without a person's review is not "confirmed".
        content['compliance_matrix'][1].pop('reviewed_by')
        content['requirement_matrix'].pop()
        result = rules_check.content_check(content)
        self.assertTrue(result['pass'])
        self.assertIn('2 flagged', result['detail'])

    def test_facts_need_a_source(self):
        content = {'build_meta': {'facts': {'a': {'value': 'x', 'source': 'Tender p.1'}, 'b': {'value': 'y'}}}}
        result = rules_check.facts_check(content, [])
        self.assertFalse(result['pass'])
        self.assertEqual(result['items'], ['b: no source'])

    def test_language_flags_repetition_filler_other_client_and_wrong_scope(self):
        sentence = 'The team will check every drawing against the site walk-down records before issue to the client.'
        paragraphs = [('2 Scope', sentence + ' We offer world-class delivery.'),
                      ('3 Plan', sentence + ' Acme Oil will review the HAZOP results.')]
        result = rules_check.language_check(paragraphs, 'Drawing update tender for a plant.', re.compile(r'\bAcme Oil\b'))
        text = ' | '.join(result['items'])
        self.assertFalse(result['pass'])
        self.assertIn('filler "world-class"', text)
        self.assertIn('another client named ("Acme Oil")', text)
        self.assertIn('repeated in 2 sections', text)
        self.assertIn('"HAZOP" is not in this tender', text)
        clean = rules_check.language_check([('2 Scope', 'We will update the drawings.')], 'drawing tender', None)
        self.assertTrue(clean['pass'])

    def test_sentences_that_fit_any_tender_are_listed_but_do_not_fail(self):
        method = 'Rejlers plans the work, checks every deliverable and reports progress to the client each month.'
        tender = 'Update the cable schedules of the substation and survey the switchgear rooms.'
        generic = 'Rejlers plans the work carefully and checks every deliverable before it reports progress.'
        specific = 'Rejlers surveys the switchgear rooms and updates the cable schedules of the substation.'
        named = 'Rejlers plans the work carefully and checks every deliverable before it reports to Acme.'
        found = rules_check.generic_sentences([('4 Method', f'{generic} {specific} {named}')], tender, method, 'Acme')
        self.assertEqual(found, [('4 Method', generic)])
        result = rules_check.language_check([('4 Method', generic)], tender, None, method_text=method, client='Acme')
        self.assertTrue(result['pass'])
        self.assertEqual(result['generic_sentences'], 1)

    def test_text_left_out_on_purpose_is_not_reported_as_missing_from_the_pdf(self):
        from proposal_engine.render_check import _wanted

        wanted = _wanted([
            {'type': 'paragraph', 'text': 'Rejlers surveys the switchgear rooms. This draft method needs checking.'},
            {'type': 'paragraph', 'text': 'Reviewer note kept off the page.', 'internal_only': True},
            {'type': 'bullets', 'text': 'Deliverables:', 'items': ['Survey report (scope.pdf)']}])
        self.assertIn('switchgear', wanted)
        for word in ('reviewer', 'checking', 'pdf'):   # internal block, drafting note, file name
            self.assertNotIn(word, wanted)
        # A merged template cell read back into the next row prints once.
        merged = _wanted([{'type': 'table', 'header': False, 'columns': ['', '', ''], 'rows': [
            ['', 'Subject:', 'PIPELINE SURVEY SERVICES'], ['PIPELINE SURVEY SERVICES', '', 'TECHNICAL PROPOSAL']]}])
        self.assertEqual(merged['pipeline'], 1)

    def test_scope_coverage_counts_the_contractor_duties_by_substance(self):
        def requirement(rid, **extra):
            return {'id': rid, 'source_role': 'scope', 'applicability': 'mandatory', **extra}

        content = {'requirement_matrix': [requirement('a'), requirement('b'), requirement('c'),
                                          requirement('d', client_responsibility=True),
                                          requirement('e', applicability='optional')],
                   'compliance_matrix': [{'requirement_id': 'a', 'response_status': 'answered'},
                                         {'requirement_id': 'b', 'response_status': 'partial'},
                                         {'requirement_id': 'c', 'response_status': 'needs_checking'},
                                         {'requirement_id': 'd', 'response_status': 'answered'}]}
        self.assertEqual(rules_check.scope_coverage(content),
                         {'total': 3, 'answered': 1, 'partial': 1, 'needs_checking': 1})

    def test_text_matching_a_reference_is_listed_for_rewriting(self):
        reference = ('the engineering team carries out a structured review of every deliverable with the lead '
                     'engineer before it is issued to the company for comment and approval')
        copied = [('2 Scope', reference.capitalize() + '.')]
        new = [('2 Scope', 'Drawings are compared with the plant as it stands today, and each change is marked '
                           'in red before the lead engineer signs the revision.')]
        self.assertFalse(rules_check.originality_check(copied, [('approved sample', reference)])['pass'])
        self.assertTrue(rules_check.originality_check(new, [('approved sample', reference)])['pass'])
        # Wording the tender itself gives (a title, a requirement) is a fact, not copied text.
        self.assertTrue(rules_check.originality_check(copied, [('approved sample', reference)],
                                                      tender_text=reference)['pass'])
        titled = [('2 Scope', 'Scope 1: ' + reference)]
        self.assertTrue(rules_check.originality_check(titled, [('old proposal', 'Scope 1: ' + reference)],
                                                      tender_text=reference)['pass'])

    def test_company_forms_are_not_drafted_text(self):
        config = {'sections': [{'key': 'qs', 'number': '1', 'parts': [{'mode': 'qualification'}]}]}
        content = {'sections': [{'key': 'qs', 'title': 'Statement',
                                 'blocks': [{'type': 'paragraph', 'text': 'We confirm the following.'}]}]}
        self.assertEqual(rules_check.drafted_paragraphs(content, config), [])

    def test_layout_reads_the_fonts_of_the_generated_pages(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'one.pdf'
            pdf = pymupdf.open()
            pdf.new_page(width=595, height=842).insert_text((72, 100), 'Body text', fontname='helv')
            pdf.save(path)
            pdf.close()
            self.assertTrue(rules_check.layout_check(path, [{'page': 1, 'editable': True}], ['Helvetica'])['pass'])
            failed = rules_check.layout_check(path, [{'page': 1, 'editable': True}], ['Arial Narrow'])
            self.assertFalse(failed['pass'])
            self.assertIn('page 1: text in Helvetica', failed['items'])

    def test_result_is_always_for_review(self):
        result = {'label': rules_check.LABEL, 'passed': True,
                  'checks': {area: {'pass': True, 'detail': 'ok', 'items': []} for area in rules_check.AREAS}}
        findings = rules_check.findings_of(result)
        self.assertEqual(result['label'], 'For Review')
        self.assertEqual(findings[0][1], 'RULES_CHECK')
        self.assertIn('marked "For Review"', findings[0][2])
        self.assertEqual({f[1] for f in findings[1:]}, {f'RULES_{a.upper()}' for a in rules_check.AREAS})
        self.assertNotIn('submission-ready', ' '.join(f[2] for f in findings).casefold())
