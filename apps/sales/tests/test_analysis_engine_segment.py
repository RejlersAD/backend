"""Analysis engine v2, Phase 2: document roles, clauses and clause categories (synthetic data)."""
from io import BytesIO

from django.test import SimpleTestCase

from apps.sales.analysis_engine.ingest import read_document
from apps.sales.analysis_engine.segment import classify_clause, document_role, segment, split_clauses

from . import analysis_engine_fixtures as fx


class DocumentRoleTests(SimpleTestCase):
    def test_own_documents_are_recognised_by_the_opportunity_reference(self):
        self.assertEqual(document_role('OPP-0001-eoi.pdf', 'correspondence', own_reference='OPP-0001'),
                         ('own_document', 'role.own_reference_in_name'))

    def test_roles_from_folder_name_and_format(self):
        cases = {('Proposal draft.docx', 'proposal'): 'own_document',
                 ('Scope of Work Rev 2.pdf', 'tender'): 'scope',
                 ('ITB - Instructions to Bidders.pdf', 'tender'): 'instructions',
                 ('General Conditions of Contract.pdf', 'tender'): 'terms',
                 ('BOQ.xlsx', 'tender'): 'commercial_form',
                 ('Plot plan.dwg', 'tender'): 'drawing',
                 ('FW invitation.msg', 'tender'): 'correspondence',
                 ('Annex 4.pdf', 'tender'): 'tender_document',
                 ('notes.txt', ''): 'other'}
        for (name, folder), role in cases.items():
            with self.subTest(name=name):
                self.assertEqual(document_role(name, folder)[0], role)

    def test_email_saved_as_pdf_is_correspondence(self):
        self.assertEqual(document_role('printout.pdf', 'tender', has_messages=True)[0], 'correspondence')


class ClauseSegmentationTests(SimpleTestCase):
    def test_numbered_clauses_and_lettered_items(self):
        text = ('General\n12. Limitation of Liability\n12.1 Total liability shall not exceed the Contract Price.\n'
                '(a) except for fraud;\n(b) except for wilful misconduct.\n13. Liquidated Damages')
        clauses = split_clauses('Page 3', text)
        self.assertEqual([c.number for c in clauses], ['', '12', '12.1', '12.1(a)', '12.1(b)', '13'])
        self.assertEqual(clauses[2].parent, '12')
        self.assertEqual(clauses[3].parent, '12.1')
        self.assertEqual(clauses[4].parent, '12.1')
        self.assertEqual(clauses[0].rule_id, 'clause.preamble')
        self.assertTrue(all(c.location == 'Page 3' for c in clauses))

    def test_trailing_numbers_from_reversed_layouts(self):
        data = fx.running_header_pdf()
        clauses = split_clauses('Page 1', read_document(BytesIO(data), 'scope.pdf', len(data)).pieces[0][1])
        numbered = [c for c in clauses if c.rule_id == 'clause.trailing_number']
        self.assertEqual([c.number for c in numbered], ['1.1', '1.2'])
        self.assertTrue(numbered[1].text.startswith('Report findings within ten working days'))

    def test_stored_rows_point_into_the_text_instead_of_copying_it(self):
        text = 'Intro line\n12. Payment Terms\nInvoices are paid within 30 days.\n13. Insurance'
        rows = segment('Page 2', text)
        self.assertFalse({'text', 'location'} & set(rows[0]))
        spans = [text[row['start']:row['end']] for row in rows]
        self.assertEqual(spans, ['Intro line', '12. Payment Terms\nInvoices are paid within 30 days.', '13. Insurance'])
        self.assertEqual(rows[1]['categories'][0]['category'], 'payment')

    def test_quantities_and_percentages_are_not_clause_numbers(self):
        clauses = split_clauses('Page 1', 'Rates\n0.5% of the Contract Price per week\n2026 budget approved')
        self.assertEqual([c.number for c in clauses], [''])
        self.assertIn('0.5%', clauses[0].text)

    def test_continuation_lines_join_their_clause(self):
        clauses = split_clauses('Page 1', '3.1 The Contractor shall\nprovide monthly reports.')
        self.assertEqual(clauses[0].text, 'The Contractor shall\nprovide monthly reports.')


class ClauseCategoryTests(SimpleTestCase):
    def test_terms_fixture_categories(self):
        data = fx.terms_docx()
        text = read_document(BytesIO(data), 'terms.docx', len(data)).pieces[0][1]
        rows = segment('Document text', text)
        categories = {row['number']: [c['category'] for c in row['categories']] for row in rows}
        self.assertIn('liability', categories['12'])
        self.assertIn('liability', categories['12.1'])
        self.assertIn('liquidated_damages', categories['13'])
        self.assertIn('liquidated_damages', categories['13.1'])

    def test_heading_match_ranks_first_and_rule_ids_are_kept(self):
        found = classify_clause('Invoices are paid within 30 days; insurance applies.', heading='Payment Terms')
        self.assertEqual(found[0]['category'], 'payment')
        self.assertTrue(found[0]['in_heading'])
        self.assertTrue(all(item['rule_id'].startswith('category.') for item in found))

    def test_unrelated_text_has_no_category(self):
        self.assertEqual(classify_clause('The weather was pleasant.'), [])
