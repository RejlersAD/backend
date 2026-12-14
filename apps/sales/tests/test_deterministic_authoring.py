"""Technical proposal drafting without AI (DEC-TP-001, author mode "deterministic")."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skip
from unittest.mock import patch

from django.test import SimpleTestCase
from docx import Document

from apps.sales.deterministic_authoring import _package_title, deliverable_rows, draft_part_deterministic, find_clause
from apps.sales.technical_proposal_authoring import draft_part, excerpt_pool, proposal_facts
from proposal_engine.authored import load_authored_config, section_document

TOR = ('1.0 INTRODUCTION\nThe Company operates the Asab field firewater network.\n'
       '2.0 OBJECTIVES\nThe objective is to replace the corroded firewater lines.\n'
       '3.0 SCOPE OF WORK\nThe Consultant shall perform the FEED for the new network.\n'
       '• Site survey of the existing lines\n• Hydraulic analysis\n'
       '4.0 DELIVERABLES\n'
       '1. Process Design Basis\n2. Hydraulic study report\n3. HAZOP report\n4. Piping plot plan\n'
       '5. Cost estimate (+/-15%)\n'
       '5.0 SCHEDULE\nThe services shall be completed within 26 weeks.\n')


def tender_source(pk, path, text):
    return {'source_id': pk, 'source_identity': f'id-{pk}', 'source_name': path.rsplit('/', 1)[-1], 'source_path': path,
            'folder': 'tender', 'parse_status': 'ready', 'chunks': [{'location': 'page 1', 'text': text}]}


def pool():
    from apps.sales.tender_requirements import extract_tender_requirements
    from proposal_engine.precedence import apply_precedence

    sources = [tender_source(1, '02_RFT/Doc/8. SOW - P14462/P14462-14-99-93-0601-1 TOR.pdf', TOR),
               tender_source(2, '02_RFT/Request for Tender.pdf',
                             '1. DEFINITIONS\nCOMPANY means ADNOC Onshore.\n2. GENERAL\nThe bid shall be valid for 120 days.\n')]
    requirements, amendments, _ = extract_tender_requirements(sources)
    active = apply_precedence(requirements, amendments, sources)['active']
    return excerpt_pool(active, sources, 1400)


def part(key):
    config = load_authored_config()
    return config, next(p for section in config['sections'] for p in section.get('parts') or [] if p['key'] == key)


def no_ai(*args, **kwargs):
    raise AssertionError('the deterministic author must not call the AI provider')


@patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=no_ai)
class DeterministicAuthoringTests(SimpleTestCase):
    def draft(self, key):
        config, configured = part(key)
        config['author']['mode'] = 'deterministic'
        from apps.sales.technical_proposal_authoring import draft_part, standard_pool
        return draft_part(configured, pool(), standard_pool(config['templates']['standard_content']), {}, config)

    def test_clause_is_found_by_heading_and_cited(self, _):
        items = [item for item in pool() if not item['requirement'] and 'TOR' in item['source']]
        title, body, citations = find_clause(items, 'OBJECTIVES?')
        self.assertEqual(title, '2.0 OBJECTIVES')
        self.assertEqual(body, 'The objective is to replace the corroded firewater lines.')
        self.assertEqual(citations, [items[0]['id']])
        self.assertIsNone(find_clause(items, 'WARRANTY'))

    def test_a_clause_keeps_its_sub_clauses_and_ends_at_the_next_sibling(self, _):
        items = [{'id': 'T1', 'text': '3.0 SCOPE OF WORK\nGeneral scope text.\n3.1 Process\nProcess scope.\n'
                                     '3.2 Piping\nPiping scope.\n4.0 DELIVERABLES\nReports.'}]
        title, body, _ = find_clause(items, 'SCOPE OF WORK')
        self.assertEqual(title, '3.0 SCOPE OF WORK')
        self.assertIn('3.2 Piping', body)
        self.assertNotIn('DELIVERABLES', body)

    def test_scope_packages_quote_each_package_tor(self, _):
        outcome = self.draft('scope')
        texts = [block.get('text') for block in outcome['blocks']]
        self.assertIn('SCOPE 1: P14462 – P14462-14-99-93-0601-1 TOR', texts)
        self.assertIn('The Company operates the Asab field firewater network.', texts)
        bullets = next(block for block in outcome['blocks'] if block['type'] == 'bullets')
        self.assertEqual(bullets['items'], ['Site survey of the existing lines', 'Hydraulic analysis'])
        self.assertTrue(all(block.get('citations') for block in outcome['blocks'] if block['type'] != 'heading'))
        codes = [f['code'] for f in outcome['findings']]
        self.assertIn('DRAFTED_WITHOUT_AI', codes)
        self.assertIn('EDITORIAL_REVIEW_REQUIRED', codes)

    def test_deliverables_are_grouped_by_discipline_in_register_format(self, _):
        outcome = self.draft('deliverables')
        table = next(block for block in outcome['blocks'] if block['type'] == 'table')
        self.assertEqual(table['columns'], ['Sr. No', 'Deliverable Title', 'Remarks'])
        self.assertEqual(table['rows'][:3], [['A.', 'Process', ''], ['1', 'Process Design Basis', ''],
                                             ['2', 'Hydraulic study report', '']])
        self.assertIn(['B.', 'HSE', ''], table['rows'])
        self.assertIn(['1', 'Cost estimate (+/-15%)', ''], table['rows'])

    def test_standard_text_is_used_verbatim_with_the_tender_requirements_quoted(self, _):
        outcome = self.draft('quality')
        self.assertTrue(any(block['type'] == 'paragraph' and block['citations'][0].startswith('STD-')
                            for block in outcome['blocks']))
        engineering = self.draft('engineering_execution')
        headings = [block['text'] for block in engineering['blocks'] if block['type'] == 'heading']
        self.assertIn('DESIGN GUIDELINES', headings)
        self.assertNotIn('MOBILIZATION', headings)          # belongs to the execution overview part

    def test_missing_clause_gives_a_placeholder_and_never_invented_text(self, _):
        from apps.sales.technical_proposal_authoring import standard_pool
        config, configured = part('statement')     # no tender clause answers a qualification statement
        configured = {key: value for key, value in configured.items() if key != 'mode'}
        outcome = draft_part_deterministic(configured, pool(), standard_pool(config['templates']['standard_content']),
                                           {}, config)
        self.assertEqual(outcome['blocks'][0]['citations'], [])
        self.assertTrue(outcome['blocks'][0]['text'].startswith('[To be written by the proposal engineer'))
        self.assertIn('TENDER_CLAUSE_NOT_FOUND', [f['code'] for f in outcome['findings']])

    @skip('Integration merge kept the sales qualification_statement layout (rule-based rows without AI); '
          'covered by test_qualification_statement.')
    def test_qualification_statement_without_ai_keeps_the_baseline_layout(self, _):
        outcome = self.draft('statement')
        tables = [block for block in outcome['blocks'] if block['type'] == 'table']
        self.assertEqual([table['rows'] for table in tables], [[['-', '-', 'None', '-']]] * 2)
        self.assertEqual([f['code'] for f in outcome['findings']], ['OPEN_POINT'])

    def test_definitions_come_from_the_rft(self, _):
        outcome = self.draft('definitions')
        self.assertIn('COMPANY means ADNOC Onshore.', [block.get('text') for block in outcome['blocks']])

    def test_rft_driven_definitions_use_current_identity_and_borderless_company_form(self, _):
        config, configured = part('definitions')
        config['rft_driven'] = True
        facts = {'client': 'Current Client', 'company': 'Rejlers International Engineering Solutions AB',
                 'rft_number': 'RFT-0099', 'tender_title': 'Study & FEED for current facilities'}
        block, = draft_part(configured, pool(), [], facts, config)['blocks']
        self.assertEqual(block['rows'], [['COMPANY', ':', 'CURRENT CLIENT'],
                                        ['ENGINEERING CONTRACTOR (EC)', ':', facts['company']],
                                        ['RFT NO.', ':', 'RFT-0099'],
                                        ['PROJECT', ':', 'STUDY & FEED FOR CURRENT FACILITIES'],
                                        ['SERVICES', ':', 'Study & FEED Services']])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'methodology.docx'
            section_document(config, {'numbered_headings': True}, {'blocks': [block]}, 'Q-CURRENT', path)
            form, = Document(path).tables
            self.assertEqual(form.style.name, 'Normal Table')
            self.assertEqual([cell.text for cell in form.rows[0].cells], block['rows'][0])

    def test_rft_driven_scope_keeps_sources_in_review_and_drafts_governing_actions(self, _):
        config, configured = part('scope')
        config['rft_driven'] = True
        requirement = {'id': 'REQ-SURVEY', 'candidate_outcome': 'validated', 'governing_source': True,
                       'applicability': 'mandatory', 'kind': 'technical', 'package_keys': ['P14462'],
                       'requirement_text': 'The Consultant shall verify the site conditions.'}
        expired = {**requirement, 'id': 'REQ-OLD', 'requirement_text': 'The Consultant shall prepare the old survey.',
                   'amended_by_authority': True}
        outcome = draft_part_deterministic(configured, pool(), [], {'_requirements': [requirement, expired]}, config)
        texts = [block['text'] for block in outcome['blocks']]
        items = [entry for block in outcome['blocks'] for entry in block.get('items') or []]
        self.assertNotIn('REQ-OLD', outcome['cited'])
        self.assertFalse(any('The tender (' in text or 'old survey' in text for text in texts + items))
        # Q-102142 Rev 26 review: the package's scope clause is copied as the TOR states it, not reworded.
        self.assertIn('The Consultant shall perform the FEED for the new network.', texts)
        self.assertEqual(items, ['Site survey of the existing lines', 'Hydraulic analysis'])

    def test_intro_lists_the_package_cover_title_instead_of_the_filename(self, _):
        config, configured = part('introduction')
        config['rft_driven'] = True
        package = tender_source(1, '3. SOW - P11111/YYY-0612 signed (old title).pdf',
                                'TECHNICAL CENTER (ENGINEERING)\nENGINEERING PROJECTS\nTerms of Reference for\n'
                                'Upgrading the firewater network\nat the coastal terminal\nProject No. :\nP11111')
        outcome = draft_part_deterministic(configured, excerpt_pool([], [package], 1400), [], {}, config)
        self.assertEqual(outcome['blocks'][-1]['items'], ['Upgrading the firewater network at the coastal terminal'])
        self.assertEqual(outcome['blocks'][-1]['citations'], ['T1.1.1'])

    def test_package_cover_can_come_from_the_other_governing_copy(self, _):
        title = 'Technical Center (Engineering)\nEngineering for laboratory modification\nProject No. :\nP11111'
        items = [{'source_path': 'RFT/TOR Laboratory.pdf', 'location': 'page 3', 'id': 'T1'},
                 {'source_path': 'TB-01/TOR Laboratory.pdf', 'location': 'Page 1, part 1', 'id': 'T2', 'text': title}]
        self.assertEqual(_package_title({'items': items}, 1), ('Engineering for laboratory modification', 'T2', True))

    def test_bid_identity_prefers_the_governing_title_and_explicit_operator(self, _):
        config = load_authored_config()
        config.update(rft_driven=True, governing_rft_source='current-rft')
        quote = SimpleNamespace(client=SimpleNamespace(company_name='ADNOC'), deal=SimpleNamespace(
            deal_code='Q-CURRENT', deal_name='CRM shorthand', project_duration_months=None))
        sources = [tender_source(1, 'Request for Tender old.pdf', 'RFT Title: [OLD PROJECT] RFT No: [111111]'),
                   {**tender_source(2, 'Request for Tender current.pdf',
                                    'RFT Title: [Study & FEED for\ncurrent facilities]\nRFT No: [222222]\nADNOC ADNOC\n'
                                    'Commercial Bid is valid for [60] days. Technical Bid is valid for [180] calendar days.'),
                    'source_key': 'current-rft'},
                   tender_source(3, '1. SOW - P12345/SOW for current facilities.pdf',
                                 'This document is intended for use by ADNOC Onshore and its nominated contractors.')]
        letterhead = dict.fromkeys(('recipient_name', 'recipient_title', 'recipient_company',
                                    'recipient_address', 'recipient_email', 'adnoc_unified_code'), '')
        with patch('apps.sales.letter_context.build_letterhead', return_value=letterhead):
            facts, provenance = proposal_facts(quote, excerpt_pool([], sources, 1400), config, 1)
        self.assertEqual(facts['tender_title'], 'Study & FEED for current facilities')
        self.assertEqual(facts['rft_number'], '222222')
        self.assertEqual(facts['validity_days'], '180')
        self.assertEqual(facts['client'], 'ADNOC Onshore')
        self.assertEqual(provenance['client']['source'], sources[2]['source_name'])
        bulletin = {**tender_source(4, 'TB-02/Tender Bulletin 02.pdf',
                                    'Technical Bid validity is amended to [150] calendar days.'), 'source_key': 'bulletin'}
        with patch('apps.sales.letter_context.build_letterhead', return_value=letterhead):
            amended, provenance = proposal_facts(quote, excerpt_pool([], sources + [bulletin], 1400), config, 2)
        self.assertEqual(amended['validity_days'], '150')
        self.assertEqual(provenance['validity_days']['supersedes'], '180')


class RealTenderLayoutTests(SimpleTestCase):
    def test_split_headings_contents_entries_page_furniture_and_sentences(self):
        # Layouts found in the Q-102135 ADNOC TORs.
        text = ('5.5 FEED DELIVERABLES ....................... 15\n5.6 FEED SCOPE OF WORK ........ 15\n'
                'The project deliverables as required by COMPANY.\nSecurity Code : 1 - Public\n'
                '5.5\nFEED DELIVERABLES\na)\nHSE Plan\nb)\nPiping plot plan\nPage: 14 of 37\nSecurity Code : 1 - Public\n'
                '5.6\nFEED SCOPE OF WORK\nSecurity Code : 1 - Public\nScope text.\n')
        title, body, _ = find_clause([{'id': 'T1', 'text': text}], '(?:LIST OF )?DELIVERABLES')
        self.assertEqual(title, '5.5 FEED DELIVERABLES')
        self.assertEqual(body, 'a) HSE Plan\nb) Piping plot plan')
        self.assertEqual(deliverable_rows(body, {'HSE': 'HSE', 'Piping': 'piping'}),
                         [['A.', 'HSE', ''], ['1', 'HSE Plan', ''], ['B.', 'Piping', ''], ['1', 'Piping plot plan', '']])


class NumberedClauseFirstTests(SimpleTestCase):
    def test_a_cover_page_title_does_not_hide_the_numbered_clause(self):
        text = ('SCOPE OF WORK\nREV. DATE ORIGINATOR REVIEWED\n1.0 INTRODUCTION\nIntro.\n'
                '3.0 SCOPE OF WORK\nThe Consultant shall perform the FEED.\n4.0 DELIVERABLES\nReports.\n')
        title, body, _ = find_clause([{'id': 'T1', 'text': text}], 'SCOPE OF (?:WORK|SERVICES)')
        self.assertEqual((title, body), ('3.0 SCOPE OF WORK', 'The Consultant shall perform the FEED.'))


class DeliverableRowsTests(SimpleTestCase):
    def test_wrapped_items_are_joined_and_unknown_disciplines_are_general(self):
        rows = deliverable_rows('1. Electrical load list\n2. Final report for the\nengineering study\n3. Kick-off minutes\n',
                                {'Electrical': 'electrical', 'Cost estimate and others': 'report'})
        self.assertEqual(rows, [['A.', 'Electrical', ''], ['1', 'Electrical load list', ''],
                                ['B.', 'Cost estimate and others', ''], ['1', 'Final report for the engineering study', ''],
                                ['C.', 'General', ''], ['1', 'Kick-off minutes', '']])


class GoverningPackageTests(SimpleTestCase):
    def test_objective_includes_only_evidenced_outputs(self):
        from apps.sales.deterministic_authoring import _company_narrative
        items = self.sources('1. SOW - P12345/TOR Cooling.pdf')
        items[0]['text'] += '\nPrepare the EPC package and cost estimate.'
        blocks, cited, _ = _company_narrative({'key': 'objective'}, items, {'tender_title': 'Study & FEED for cooling'})
        self.assertIn('EPC tender packages and cost estimates', blocks[0]['text'])
        self.assertNotIn('recommendations', blocks[0]['text'])
        self.assertIn(items[0]['id'], cited)

    def sources(self, *paths):
        return excerpt_pool([], [dict(tender_source(i, path, TOR), source_key=f'doc-{i}')
                                 for i, path in enumerate(paths)], 1400)

    def test_bulletin_copy_keeps_package_identity_and_original_windows(self):
        from apps.sales.proposal_package_mapping import governing_packages
        items = self.sources('1. SOW - P12345/TOR Cooling.pdf', 'TB-02/TOR Cooling.pdf',
                             '1. SOW - P12345/Document Control Procedure.pdf')
        items.append(dict(items[1], location='Page 2', id='late', text=TOR[:310] + 'Distinct detail.'))
        packages = governing_packages(items)
        self.assertEqual(len(packages), 1)
        self.assertEqual([i['id'] for i in packages[0]['items']], [items[1]['id'], 'late'])

    def test_ambiguous_sows_require_determination_and_stale_notes_cannot_cross_sources(self):
        from apps.sales.proposal_package_mapping import governing_packages, resolve_package_notes
        items = self.sources('1. SOW - P12345/Old SOW.pdf', '1. SOW - P12345/New SOW.pdf',
                             'TB-02/New SOW.pdf')
        items[0]['text'] += ' Original basis.'
        self.assertFalse(governing_packages(items)[0]['items'])
        packages = governing_packages(items, ['doc-2'])
        self.assertEqual(packages[0]['items'], [items[2]])
        row = {'text': 'Draft technical response.', 'anchors': [[1, 'firewater network']]}
        fields = {label: [row] for label in ['Project background', 'Project objectives', 'Project scope', 'Deliverables']}
        self.assertEqual(resolve_package_notes({'doc-2': fields}, packages)['P12345']['Project scope'][0]['citations'],
                         [items[2]['id']])
        with self.assertRaisesRegex(ValueError, 'no longer a governing'):
            resolve_package_notes({'doc-0': fields}, packages)
        row['anchors'] = [[2, 'firewater network']]
        with self.assertRaisesRegex(ValueError, 'anchor missing'):
            resolve_package_notes({'doc-2': fields}, packages)

    def test_document_control_and_geography_are_excluded_from_unmapped_package(self):
        from apps.sales.deterministic_authoring import _package_context, _named_output
        text = ('1.0 PROJECT BACKGROUND\nThe field covers an area of 40 km. '
                'The existing cooling pumps have experienced repeated bearing failures.\n2.0 DEFINITIONS\nEnd.')
        result = _package_context([{'id': 's', 'text': text}], 'Cooling pump replacement', 'Project background', None)
        self.assertEqual(result[0]['text'], 'The existing cooling pumps have experienced repeated bearing failures.')
        self.assertFalse(_named_output('E-Transmittal is a fully automated electronic document workflow'))
        self.assertTrue(_named_output('Pump vibration study report'))
