"""Internal bid kick-off meeting (KOM) in Sales, decision 2026-12-25. Invented records only."""
import copy
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import include, path
from rest_framework.routers import DefaultRouter
from rest_framework.test import APIClient

from apps.rbac.route_guard import secure_module_endpoints
from apps.sales import qualification_statement as qs
from apps.sales.kom_agenda import ITEM_KEYS, NOT_FOUND, build_agenda
from apps.sales.kom_registers import build_registers, merge_clarifications, suggested_actions, tender_questions
from apps.sales.kom_pdf import render_minutes as real_render_minutes   # the fixtures stub the module attribute
from apps.sales.models import BidKickOffMeeting, Client, Deal, OpportunityAuditEvent, Quote
from apps.sales.proposal_engine_service import config, is_generated_output, kom_excerpts
from apps.sales.views import DealViewSet
from .access_fixtures import deny_sales_action, grant_sales_actions

router = DefaultRouter()
router.register('deals', DealViewSet, basename='kom-deals')
urlpatterns = [path('api/v1/sales/', include(router.urls))]
secure_module_endpoints(urlpatterns)

ANALYSIS_ID = '7f3c2a10-0000-4000-8000-00000000a001'
EVALUATION = {
    'opportunity_summary': {'project_facts': {
        'project_name': [{'finding': 'Invented Plant Upgrade', 'source_file': 'ITT.pdf', 'source_page': 'p. 1'}],
        'client': [{'finding': 'Invented Energy Co', 'source_file': 'ITT.pdf', 'source_page': 'p. 1'}],
        'scope': [{'finding': 'Prepare the FEED for the invented compressor station.', 'source_file': 'SOW.pdf',
                   'source_page': 'p. 3'}],
        'submission_details': [{'finding': 'Bids close on 15 March 2027.', 'source_file': 'ITT.pdf',
                                'source_page': 'p. 2'}],
        'key_risks': [],
    }},
    'scope_analysis': {'special_requirements': ['Submit the technical bid in two sealed envelopes.']},
    'rejlers_review': {'dimensions': [{'key': 'qualification_compliance', 'items': [
        {'label': 'ISO 9001', 'evidence': [{'text': 'Bidder shall hold ISO 9001 certification.',
                                            'source_file': 'ITT.pdf', 'source_page': 'p. 5'}]}]}]},
    'capability_evidence': {'requirements': [
        {'requirement': 'Provide subsea pipeline design', 'status': 'capability_gap', 'source_file': 'SOW.pdf',
         'source_page': 'p. 7'}]},
    'critical_clarifications': [{'question': 'Confirm the completion period.', 'evidence': []}],
}
SCOPE = {'version': 2, 'content': {
    'scope_packages': [{'title': 'Compressor station FEED'}],
    'disciplines': [{'name': 'Process'}, {'name': 'Mechanical'}],
    'deliverables': [{'package': 'Compressor station FEED', 'items': [{'title': 'Process flow diagrams'}]}],
    'completion_period': {'text': '6 months', 'source': 'SOW.pdf', 'location': 'p. 9'},
}}
DECISIONS = [
    {'category': 'technical_qualification', 'text': 'The Bidder assumes the client provides the existing 3D model.',
     'reference': 'SOW clause 4', 'justification': 'Model ownership sits with the client.', 'agenda_key': 'scope'},
    {'category': 'commercial_qualification', 'text': 'Site visits are reimbursable at agreed rates.',
     'justification': 'Number of visits unknown.'},
    {'category': 'win_theme', 'text': 'Local compressor FEED experience.'},
    {'category': 'other', 'text': 'Estimator to issue the costing sheet by Friday.'},
]


TENDER = {
    'job_id': '7f3c2a10-0000-4000-8000-00000000b001', 'updated_at': '2026-12-25T08:00:00+00:00',
    'disciplines': {'TR-1': ['Process'], 'TR-2': ['Process', 'Mechanical'], 'TR-3': ['Mechanical']},
    'analysis': {
        'classification': {'work_type': {'label': 'FEED'}, 'contract_type': {'label': 'Unknown'}},
        'fields': {
            'title': [{'value': 'Invented Compressor FEED', 'source': 'a1b2c3d4e5f6_RFT.pdf', 'page': 1}],
            'standards': [{'value': 'API 617', 'source': 'SOW.pdf', 'page': 6},
                          {'value': 'CODES AND STANDARDS ............ 6', 'source': 'SOW.pdf', 'page': 2}],
            'software': [{'value': 'HYSYS', 'source': 'SOW.pdf', 'page': 8}],
            'sites': [{'value': 'Invented Compressor Station', 'source': 'SOW.pdf', 'page': 3}],
        },
        'parts': [{'source': 'SOW.pdf', 'role': 'scope', 'title': 'Scope Of Work', 'from': 3, 'to': 12}],
        'issues': [{'kind': 'risk', 'title': 'Liquidated damages', 'detail': 'LDs of 10% apply.',
                    'sources': [{'source': 'ITT.pdf', 'page': 9}]},
                   {'kind': 'unclear', 'title': 'Value not fixed', 'detail': '', 'sources': []}],
        'client_questions': [
            {'question': 'Please confirm: BOOKMARK NOT DEFINED.', 'sources': []},
            {'question': 'Please confirm the number of compressor trains to be studied.',
             'sources': [{'source': 'SOW.pdf', 'page': 4}]}],
        'matrix': [
            {'id': 'TR-1', 'kind': 'technical_scope', 'part': 'scope', 'mandatory': True, 'status': 'to_answer',
             'requirement': 'The Consultant shall size the compressor trains for the future flow.',
             'source': 'SOW.pdf', 'page': 4},
            {'id': 'TR-2', 'kind': 'engineering_deliverable', 'part': 'scope', 'mandatory': True,
             'status': 'confirm_compliance', 'source': 'SOW.pdf', 'page': 7,
             'requirement': 'The Consultant shall issue the equipment datasheets for all compressors.'},
            {'id': 'TR-3', 'kind': 'technical_scope', 'part': 'general', 'mandatory': True,
             'status': 'evidence_required', 'source': 'ITT.pdf', 'page': 11,
             'requirement': 'All personnel shall hold a valid site access pass at the gate.'},
            {'id': 'TR-4', 'kind': 'contractual', 'part': 'contract', 'mandatory': True, 'status': 'accept_or_deviate',
             'requirement': 'The Consultant shall carry professional indemnity insurance.', 'source': 'ITT.pdf',
             'page': 20},
        ],
    },
    'narratives': [{'heading': 'Project background', 'document': 'SOW.pdf',
                    'blocks': [{'text': 'The invented station runs two ageing compressors.', 'items': []}],
                    'source': {'source_file': 'SOW.pdf', 'source_page': 'Page 3, part 1'}}],
}


def texts(item):
    return [fact['text'] for fact in item['facts']]


class AgendaTests(SimpleTestCase):
    def test_agenda_items_keep_their_sources_and_flag_missing_facts(self):
        agenda = build_agenda(EVALUATION, SCOPE, registers=build_registers(None, SCOPE))
        self.assertEqual([item['key'] for item in agenda], list(ITEM_KEYS))
        items = {item['key']: item for item in agenda}
        self.assertIn({'text': 'Project: Invented Plant Upgrade', 'source_file': 'ITT.pdf', 'source_page': 'p. 1'},
                      items['basic_info']['facts'])
        self.assertIn('Scope package 1: Compressor station FEED', texts(items['introduction']))
        self.assertIn('Work package: Compressor station FEED', texts(items['scope']))
        self.assertEqual(texts(items['disciplines']), ['Process: named in the tender scope',
                                                       'Mechanical: named in the tender scope'])
        self.assertIn({'text': 'Completion period: 6 months', 'source_file': 'SOW.pdf', 'source_page': 'p. 9'},
                      items['schedule']['facts'])
        self.assertIn('Capability gap: Provide subsea pipeline design', texts(items['inputs']))
        self.assertEqual(items['requirements']['facts'][0]['source_page'], 'p. 5')
        self.assertEqual((items['strategy']['facts'], items['strategy']['kind']), ([], 'discussion'))
        self.assertTrue(items['strategy']['prompt'])
        # The 12 components always stay, saying what was not found; an optional item without facts is left out.
        self.assertEqual((items['background']['included'], items['risks']['included']), (True, False))
        self.assertEqual((items['background']['facts'], items['background']['empty_note']), ([], NOT_FOUND))
        self.assertTrue(all(item['included'] for item in agenda if not item['optional']))

    def test_record_facts_lead_the_overview_and_fragments_are_left_out(self):
        evaluation = {'opportunity_summary': {'project_facts': {
            'scope': [{'finding': 'SCOPE OF WORK (SOW) - REV 0', 'source_file': 'a1b2c3d4e5f6_SOW.pdf'},
                      {'finding': 'to show that all the planned mitigations are in place', 'source_file': 'SOW.pdf'},
                      {'finding': 'The Consultant shall prepare the HAZOP report.',
                       'source_file': 'a1b2c3d4e5f6_SOW.pdf', 'source_page': 'Page 4'}],
            'locations': [{'finding': 'integration shall be based on common parameters', 'source_file': 'SOW.pdf'},
                          {'finding': 'Invented Island ' + 'x' * 200, 'source_file': 'SOW.pdf'}]}}}
        agenda = build_agenda(evaluation, None, record=(('Opportunity', 'Invented bid'), ('Client reference', '')))
        items = {item['key']: item for item in agenda}
        self.assertEqual(items['basic_info']['facts'],
                         [{'text': 'Opportunity: Invented bid', 'source_file': 'Opportunity record', 'source_page': ''}])
        self.assertEqual(items['scope']['facts'], [{'text': 'The Consultant shall prepare the HAZOP report.',
                                                    'source_file': 'SOW.pdf', 'source_page': 'Page 4'}])

    def test_the_location_is_a_place_or_is_marked_to_confirm(self):
        sentence = 'The CONTRACTOR shall obtain all permits at site before mobilisation.'
        for value, expected in (('Invented Field, Region North', 'Location: Invented Field, Region North'),
                                (sentence, 'Location: To be confirmed (the opportunity value needs review)'),
                                ('', 'Location: Not stated in the opportunity record; confirm in the meeting')):
            with self.subTest(value=value):
                items = {item['key']: item for item in build_agenda({}, None, record=(('Location', value),))}
                self.assertEqual([fact['text'] for fact in items['basic_info']['facts']], [expected])

    def test_items_without_facts_say_so_and_notes_survive_a_refresh(self):
        previous = [{'key': 'risks', 'notes': 'Discussed'}, {'key': 'gone'}, {'key': 'overview', 'notes': 'Old'},
                    {'key': 'facilities', 'included': True, 'include_set': True}]
        agenda = build_agenda({}, None, previous=previous)
        items = {item['key']: item for item in agenda}
        self.assertEqual(items['deliverables']['facts'], [])
        self.assertEqual(items['deliverables']['empty_note'], NOT_FOUND)
        self.assertEqual(items['risks']['notes'], 'Discussed')
        self.assertEqual(items['basic_info']['notes'], 'Old')          # an earlier agenda version's key
        self.assertTrue(items['facilities']['included'])               # the team's choice is kept

    def test_the_proposal_tender_analysis_adapts_the_sections_to_the_tender(self):
        registers = build_registers(TENDER, None)
        items = {item['key']: item for item in build_agenda({}, None, tender=TENDER, registers=registers)}
        self.assertEqual(items['background']['facts'], [{'text': 'The invented station runs two ageing compressors.',
                                                         'source_file': 'SOW.pdf', 'source_page': 'Page 3, part 1'}])
        self.assertTrue(items['background']['included'])
        # The tender states no objectives: the component stays and says so; nothing is filled in.
        self.assertEqual((items['objectives']['included'], items['objectives']['facts'],
                          items['objectives']['empty_note']), (True, [], NOT_FOUND))
        self.assertTrue(items['facilities']['included'])
        self.assertIn({'text': 'Site: Invented Compressor Station', 'source_file': 'SOW.pdf', 'source_page': 'p. 3'},
                      items['facilities']['facts'])
        self.assertIn('Standard: API 617', texts(items['requirements']))
        self.assertIn('Software: HYSYS', texts(items['requirements']))
        self.assertFalse(any('......' in text for text in texts(items['requirements'])))
        self.assertIn('Type of work: FEED', texts(items['basic_info']))
        self.assertNotIn('Contract type: Unknown', texts(items['basic_info']))
        self.assertIn({'text': 'Tender title: Invented Compressor FEED', 'source_file': 'RFT.pdf',
                       'source_page': 'p. 1'}, items['introduction']['facts'])
        self.assertEqual(texts(items['risks']), ['Liquidated damages: LDs of 10% apply.'])
        # Each discipline line shows its scope activities from the tender (a general-part line is not one).
        self.assertEqual(texts(items['disciplines']), [
            'Process: The Consultant shall size the compressor trains for the future flow.; '
            'The Consultant shall issue the equipment datasheets for all compressors.',
            'Mechanical: The Consultant shall issue the equipment datasheets for all compressors.'])

    def test_portal_mail_cut_sentences_form_titles_and_file_formats_are_left_out(self):
        evaluation = {'opportunity_summary': {'project_facts': {
            'scope': [{'finding': 'Subject: Invented Co has invited you to participate in an event.'},
                      {'finding': 'Invented Co sourcing site, Event Doc 123, Realm: invented-prod'},
                      {'finding': 'New CAD: The Consultant shall visit the site and update'},
                      {'finding': 'All the work should be carried out at'},
                      {'finding': 'Please let us know how to count the model scope.'},
                      {'finding': 'The Consultant shall prepare the layout drawings.', 'source_file': 'SOW.pdf'}],
            'timeline': [{'finding': 'But the section 3 indicates two months on site.'},
                         {'finding': 'Six months from the award.'}]}}}
        tender = copy.deepcopy(TENDER)
        fields = tender['analysis']['fields']
        fields['standards'] += [{'value': 'ACKNOWLEDGEMENT OF AWARENESS OF THE INVENTED PROCEDURE', 'source': 'F.pdf'},
                                {'value': 'In case we are awarded we will follow it.', 'source': 'F.pdf'},
                                {'value': 'Scale and size as per the client standards.', 'source': 'F.pdf'}]
        fields['software'] += [{'value': 'PDF', 'source': 'SOW.pdf'}]
        fields['manpower'] = [{'value': 'The term BIDDER for the purpose of this declaration shall include all staff.',
                               'source': 'F.pdf'}]
        tender['analysis']['issues'] += [
            {'kind': 'risk', 'title': 'Bonds', 'detail': 'k) The bond shall be handed over at the address:',
             'sources': []},
            {'kind': 'risk', 'title': 'Insurance', 'detail': 'b) Professional indemnity is required.', 'sources': []}]
        items = {item['key']: item for item in build_agenda(evaluation, None, tender=tender)}
        self.assertEqual(texts(items['scope']), ['The Consultant shall prepare the layout drawings.'])
        self.assertEqual(texts(items['schedule']), ['Timeline: Six months from the award.'])
        self.assertEqual([text for text in texts(items['requirements']) if text.startswith(('Standard', 'Software'))],
                         ['Standard: API 617', 'Software: HYSYS'])
        self.assertEqual(texts(items['inputs']), [])
        self.assertEqual(texts(items['risks']), ['Liquidated damages: LDs of 10% apply.',
                                                 'Insurance: Professional indemnity is required.'])


class RegisterTests(SimpleTestCase):
    def test_checklist_steps_and_column_headings_are_not_deliverables(self):
        scope = copy.deepcopy(SCOPE)
        scope['content']['deliverables'][0]['items'] += [{'title': 'Verify that USB drives are blocked.'},
                                                          {'title': 'Description'}, {'title': 'Line list'}]
        registers = build_registers(TENDER, scope)
        # Fewer than five listed deliverables: the tender's deliverable statements follow them.
        self.assertEqual([row['title'] for row in registers['deliverables']],
                         ['Process flow diagrams', 'Line list',
                          'The Consultant shall issue the equipment datasheets for all compressors.'])

    def test_registers_come_from_the_tender_and_compliance_is_left_to_people(self):
        registers = build_registers(TENDER, None)
        self.assertEqual([row['name'] for row in registers['disciplines']], ['Process', 'Mechanical'])
        self.assertEqual(registers['disciplines'][0]['activities'][0]['source_page'], 'p. 4')
        self.assertEqual([row['id'] for row in registers['deliverables']], ['TR-2'])
        items = registers['requirements']['items']
        # Scope requirements first; contractual terms are not in the compliance summary.
        self.assertEqual([row['id'] for row in items], ['TR-2', 'TR-1', 'TR-3'])
        self.assertTrue(all('compliance' not in row for row in items))
        self.assertEqual(registers['requirements']['counts']['mandatory'], 4)

    def test_the_tender_scope_names_the_disciplines_and_deliverables_when_it_exists(self):
        registers = build_registers(TENDER, SCOPE)
        self.assertEqual([row['name'] for row in registers['disciplines']], ['Process', 'Mechanical'])
        self.assertEqual([(row['title'], row['origin']) for row in registers['deliverables']],
                         [('Process flow diagrams', 'tender_scope'),
                          ('The Consultant shall issue the equipment datasheets for all compressors.', 'tender_statement')])

    def test_placeholder_questions_are_dropped_and_the_team_keeps_its_wording(self):
        questions = tender_questions(TENDER, EVALUATION)
        self.assertEqual([row['question'] for row in questions],
                         ['Please confirm the number of compressor trains to be studied.',
                          'Confirm the completion period.'])
        edited = [{**questions[0], 'question': 'Team wording', 'include': False, 'origin': 'tender'}]
        merged = merge_clarifications(edited, questions)
        self.assertEqual([(row['question'], row['include']) for row in merged],
                         [('Team wording', False), ('Confirm the completion period.', True)])

    def test_suggested_actions_have_no_owner_and_only_the_record_date(self):
        actions = suggested_actions(build_registers(TENDER, None), '2027-03-15', 1)
        self.assertTrue(all(row['owner'] == '' and row['origin'] == 'suggested' for row in actions))
        dated = [(row['task'], row['due']) for row in actions if row['due']]
        self.assertEqual(dated, [('Submit the proposal', '2027-03-15')])
        self.assertIn('Process: confirm scope, deliverables and man-hours input', [row['task'] for row in actions])


HEADER = 'Invented Energy Co – Scope of Work for the Invented Station'


def invented_summary(pages, parts=None, name='SOW.pdf'):
    """A proposal tender analysis summary whose scope document has these pages (lists of lines)."""
    total = len(pages)
    return {'analysis': {'parts': parts or [{'source': name, 'role': 'scope', 'from': 1, 'to': total}]},
            'read_sources': [{'source_name': name, 'chunks': [
                {'location': f'Page {number}, part 1', 'text': '\n'.join([HEADER, *lines, f'Page {number} of {total}'])}
                for number, lines in enumerate(pages, 1)]}]}


DESIGN_PAGES = [
    ['TABLE OF CONTENTS', '1 INTRODUCTION ........ 2', '2 OBJECTIVES ........ 2', '3 SCOPE OF WORK ........ 2',
     '4 DISCIPLINE SCOPE ........ 3', '5 DELIVERABLES ........ 4'],
    ['1 INTRODUCTION',
     'Invented Energy Co intends to award an engineering contract for the invented compressor station upgrade.',
     'The station operates two ageing gas compressors at the invented field.',
     '2 OBJECTIVES',
     'The objective of the work is to restore the design capacity of the invented station.',
     '3 SCOPE OF WORK',
     'The work is split into the following packages:',
     'Package 1: Replacement of the invented compressor trains.',
     'Package 2: This Package number is not used.',
     'Package 3: Upgrade of the invented fuel gas system.'],
    ['4 DISCIPLINE SCOPE',
     '4.1 Process',
     '• Production profiles.',
     '• Fluid composition.',
     '• The CONTRACTOR shall carry out the hydraulic analysis of the invented gathering network.',
     'The following equipment is included:',
     '1 Compressor skid',
     '2 Lube oil console',
     '4.2 Mechanical',
     '• The CONTRACTOR shall prepare the compressor datasheets for the invented trains.',
     '• Key personnel falling under Category-1 :'],
    ['5 DELIVERABLES',
     '• Monthly progress report',
     '• Guest Account is disabled',
     '• Compressor datasheets',
     '6 SCHEDULE',
     'The work shall be completed within 6 months of the award.',
     '7 DEFINITIONS AND ABBREVIATIONS',
     'COMPANY means Invented Energy Co.'],
]


class OutlineTests(SimpleTestCase):
    """The tender outline reader on invented scope documents."""

    def outline(self, pages=DESIGN_PAGES, **kwargs):
        from apps.sales.kom_outline import build_outline
        return build_outline(invented_summary(pages, **kwargs))

    def test_sections_follow_the_numbering_without_headers_contents_or_list_items(self):
        outline = self.outline()
        self.assertEqual([(section['number'], section['title']) for section in outline], [
            ('1', 'INTRODUCTION'), ('2', 'OBJECTIVES'), ('3', 'SCOPE OF WORK'), ('4', 'DISCIPLINE SCOPE'),
            ('4.1', 'Process'), ('4.2', 'Mechanical'), ('5', 'DELIVERABLES'), ('6', 'SCHEDULE'),
            ('7', 'DEFINITIONS AND ABBREVIATIONS')])
        texts = [unit['text'] for section in outline for unit in section['units']]
        self.assertFalse(any(HEADER in text or 'Page 2 of' in text or '........' in text for text in texts))
        self.assertIn('excluded', outline[-1]['topics'])
        self.assertEqual((outline[4]['page'], outline[4]['source_file']), (3, 'SOW.pdf'))

    def test_only_the_scope_pages_of_a_mixed_document_are_read(self):
        parts = [{'source': 'SOW.pdf', 'role': 'commercial', 'from': 1, 'to': 1},
                 {'source': 'SOW.pdf', 'role': 'scope', 'from': 2, 'to': 4}]
        outline = self.outline(parts=parts)
        self.assertEqual(outline[0]['title'], 'INTRODUCTION')
        self.assertEqual(min(section['page'] for section in outline), 2)

    def test_readers_take_the_tenders_own_words_and_skip_unused_packages(self):
        from apps.sales import kom_outline as reader
        outline = self.outline()
        self.assertEqual([text for text, _, _ in reader.packages(outline)],
                         ['Package 1: Replacement of the invented compressor trains.',
                          'Package 3: Upgrade of the invented fuel gas system.'])
        self.assertIn('The objective of the work is to restore the design capacity of the invented station.',
                      [text for text, _, _ in reader.objectives(outline)])
        self.assertEqual([text for text, _, _ in reader.schedule(outline)],
                         ['The work shall be completed within 6 months of the award.'])
        # A line that only opens a list is no manpower fact; a setting is no deliverable.
        self.assertEqual(reader.manpower(outline), [])
        self.assertEqual([row['title'] for row in reader.deliverables(outline)],
                         ['Monthly progress report', 'Compressor datasheets'])
        for text, source, page in reader.introduction(outline):
            self.assertEqual((source, page), ('SOW.pdf', 2))

    def test_design_work_gets_discipline_rows_that_state_work_not_design_inputs(self):
        from apps.sales.kom_outline import discipline_rows
        rows = discipline_rows(self.outline(), {'detailed_design'})
        self.assertEqual([row['name'] for row in rows], ['Process', 'Mechanical'])
        self.assertEqual(rows[0]['activities'][0]['text'],
                         'Carry out the hydraulic analysis of the invented gathering network')
        self.assertEqual(rows[0]['source'], 'Tender scope §4.1 Process')

    def test_study_work_gets_its_packages_as_rows(self):
        pages = [
            ['1 INTRODUCTION', 'Invented Energy Co requires HSE studies for its invented assets.',
             '2 SCOPE OF WORK', '2.1 PACKAGE A – HAZARD STUDIES', '2.1.1 HAZID Studies', '2.1.2 HAZOP Studies'],
            ['2.2 PACKAGE B – EMERGENCY RESPONSE STUDIES', 'The CONSULTANT shall prepare the emergency response plan.',
             '3 PROCESS SAFETY REQUIREMENTS', 'The CONSULTANT shall follow the invented process safety manual.'],
            ['4 TEAM', 'The Principal Consultant shall have minimum 15 years of relevant experience.'],
        ]
        from apps.sales.kom_outline import discipline_rows
        rows = discipline_rows(self.outline(pages), {'hse_studies'})
        self.assertEqual([row['name'] for row in rows],
                         ['Package A – HAZARD STUDIES', 'Package B – EMERGENCY RESPONSE STUDIES'])
        self.assertEqual(rows[0]['activities'][0]['text'], 'HAZID Studies; HAZOP Studies')

    def test_drafting_work_reads_a_table_of_document_types_by_discipline(self):
        pages = [
            ['1 INTRODUCTION', 'The CONTRACTOR shall prepare as-built drawings for the invented plant.'],
            ['2 DRAWING TYPES', 'No. Discipline Drawing Type Size Color',
             '• Process P&ID', '• BW',
             '• Electrical drawings and documents Single Line Diagram', '• BW Cable Layouts 120',
             '• Mechanical drawings and documents GA Layout', '• BW Isometrics 900 N/A Supports',
             '• Civil/Structural drawings and documents Civil Layouts', '• BW Structural Layouts'],
            ['3 PROVISION OF MANPOWER', 'The CONTRACTOR shall provide qualified designers.'],
        ]
        from apps.sales.kom_outline import discipline_rows
        rows = discipline_rows(self.outline(pages), {'drafting'})
        self.assertEqual([(row['name'], row['activities'][0]['text']) for row in rows], [
            ('Process', 'P&ID'), ('Electrical', 'Single Line Diagram; Cable Layouts'),
            ('Mechanical', 'GA Layout; Isometrics; Supports'), ('Civil & Structural', 'Civil Layouts; Structural Layouts')])


class KickOffContentTests(SimpleTestCase):
    """Agenda and register rules that keep the kick-off to tender facts."""

    def test_record_milestones_lead_and_a_repeated_duration_is_shown_once(self):
        tender = copy.deepcopy(TENDER)
        tender['analysis']['fields']['duration'] = [{'value': '6 months', 'source': 'SOW.pdf', 'page': 9}]
        milestones = [('Bid submission due', '15 Mar 2027', 'Opportunity record')]
        items = {item['key']: item for item in build_agenda({}, SCOPE, tender=tender, milestones=milestones)}
        self.assertEqual(texts(items['schedule']), ['Bid submission due: 15 Mar 2027', 'Contract duration: 6 months'])

    def test_misread_risks_are_left_out(self):
        tender = copy.deepcopy(TENDER)
        tender['analysis']['issues'] += [
            {'kind': 'risk', 'title': 'Liability or indemnity', 'sources': [],
             'detail': '“CONSEQUENTIAL LOSS” has the meaning given to that term in Article 23.'},
            {'kind': 'risk', 'title': 'Retention or payment terms', 'sources': [],
             'detail': 'All such documents shall be made available to the Company.'},
            {'kind': 'risk', 'title': 'Site access, shutdown or permit constraints', 'sources': [],
             'detail': 'The shutdown commands are sent by the control system to each valve.'},
            {'kind': 'risk', 'title': 'Site access, shutdown or permit constraints', 'sources': [],
             'detail': 'Work during plant shutdown needs a permit to work.'},
            # Cut by the reader at its end: a long clause with no closing mark.
            {'kind': 'risk', 'title': 'Liability or indemnity', 'sources': [],
             'detail': 'CONTRACTOR shall release, protect, indemnify, defend and hold harmless the invented company, '
                       'its affiliates and their officers from all claims, losses, damages, costs and expenses of '
                       'every kind resulting from personal injury, including fatal injury, to any person em'}]
        items = {item['key']: item for item in build_agenda({}, None, tender=tender)}
        self.assertEqual(texts(items['risks']), [
            'Liquidated damages: LDs of 10% apply.',
            'Site access, shutdown or permit constraints: Work during plant shutdown needs a permit to work.'])

    def test_list_entries_are_no_scope_or_risk_and_tender_risks_come_first(self):
        evaluation = {'opportunity_summary': {'project_facts': {
            'scope': [{'finding': 'Inherently Safer Design (ISD)', 'source_file': 'SOW.pdf'},
                      {'finding': 'The Consultant shall review the invented flare study.', 'source_file': 'SOW.pdf'}],
            'key_risks': [{'finding': 'HSE Risk Management', 'source_file': 'SOW.pdf'},
                          {'finding': 'The site works are planned during the plant turnaround.',
                           'source_file': 'SOW.pdf'}]}}}
        items = {item['key']: item for item in build_agenda(evaluation, None, tender=TENDER)}
        self.assertEqual(texts(items['scope']), ['The Consultant shall review the invented flare study.'])
        self.assertEqual(texts(items['risks']), ['Liquidated damages: LDs of 10% apply.',
                                                 'Risk: The site works are planned during the plant turnaround.'])

    def test_questions_on_contract_terms_known_facts_and_mixed_units_are_left_out(self):
        tender = copy.deepcopy(TENDER)
        tender['analysis']['client_questions'] = [
            {'question': 'Please confirm the payment terms for the invented work.', 'sources': []},
            {'question': 'Please confirm the closing date of this tender.', 'sources': []},
            {'question': 'Please confirm which value governs: The tender states different values: 5 years; 15 days.',
             'sources': []},
            {'question': 'Please confirm: Technical margin to be agreed with COMPANY ▪ The analysis shall cover',
             'sources': []}]
        questions = tender_questions(tender, {}, known=('closing_date',))
        self.assertEqual([row['question'] for row in questions],
                         ['Please confirm: Technical margin to be agreed with COMPANY'])


class KomFixtures:
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        users = get_user_model().objects
        self.actor = users.create_user(username='kom-lead', email='kom@example.test', first_name='Kim', last_name='Lead')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_proposals', 'sales_clients')
        self.customer = Client.objects.create(client_code='KOM-CLIENT', company_name='Invented KOM Client',
                                              industry_type='other', account_manager=self.actor, status='active',
                                              new_proposals_permitted=True)
        self.deal = Deal.objects.create(deal_code='Q-KOM-1', deal_name='Invented KOM bid', client=self.customer,
                                        owner=self.actor, stage='proposal', bid_decision='bid', currency='AED',
                                        submission_due_date=date(2027, 3, 15))
        self.quote = Quote.objects.create(quote_number='KOM-Q1', deal=self.deal, client=self.customer,
                                          prepared_by=self.actor, subtotal='1.00', total_amount='1.00',
                                          tax_amount='0.00', currency='AED', valid_until=date(2027, 6, 1))
        self.api = APIClient()
        self.api.force_authenticate(self.actor)
        self.url = f'/api/v1/sales/deals/{self.deal.pk}/kick-off/'
        evaluation = patch('apps.sales.kom._evaluation',
                           return_value=(EVALUATION, {'id': ANALYSIS_ID, 'updated_at': '2026-12-25T08:00:00+00:00'}))
        evaluation.start()
        self.addCleanup(evaluation.stop)
        tender = patch('apps.sales.kom._tender', return_value=copy.deepcopy(TENDER))
        tender.start()
        self.addCleanup(tender.stop)
        pdf = patch('apps.sales.kom_pdf.render_minutes', return_value=b'%PDF-1.4 invented minutes')
        pdf.start()
        self.addCleanup(pdf.stop)

    def start(self):
        response = self.api.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['draft']

    def patch_draft(self, draft, **data):
        return self.api.patch(f"{self.url}{draft['id']}/", {'row_version': draft['row_version'], **data},
                              format='json')

    def ready_draft(self):
        draft = self.start()
        response = self.patch_draft(draft, meeting_at='2027-01-10T09:00:00', location='Abu Dhabi office',
                                    attendees=[{'name': 'Kim Lead', 'role': 'Proposal manager'}],
                                    agenda_notes={'scope': 'Scope split agreed.'}, decisions=DECISIONS)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['draft']

    def approve(self, draft):
        return self.api.post(f"{self.url}{draft['id']}/approve/", {'row_version': draft['row_version']},
                             format='json')


@override_settings(ROOT_URLCONF=__name__, SALES_EMAIL_AI_ENABLED=False)   # no AI request from a test
class KickOffApiTests(KomFixtures, TestCase):
    def test_kick_off_is_available_only_after_the_go_decision(self):
        Deal.objects.filter(pk=self.deal.pk).update(bid_decision='pending', stage='qualified')
        state = self.api.get(self.url)
        self.assertEqual(state.status_code, 200, state.data)
        self.assertFalse(state.data['go_decision'])
        self.assertFalse(state.data['can_edit'])
        self.assertEqual(self.api.post(self.url, {}, format='json').status_code, 400)
        self.assertFalse(BidKickOffMeeting.objects.exists())

    def test_start_builds_the_agenda_and_allows_one_draft(self):
        draft = self.start()
        self.assertEqual((draft['revision'], draft['status']), (1, 'draft'))
        self.assertEqual([item['key'] for item in draft['agenda']], list(ITEM_KEYS))
        row = BidKickOffMeeting.objects.get()
        self.assertEqual(row.agenda_basis['analysis_id'], ANALYSIS_ID)
        self.assertTrue(draft['agenda_outdated'])   # that analysis no longer exists
        self.assertEqual(row.agenda_basis['quote_id'], str(self.quote.pk))
        self.assertEqual(draft['location'], 'Abu Dhabi')   # the default meeting place, editable
        self.assertEqual(self.api.post(self.url, {}, format='json').status_code, 409)
        self.assertTrue(OpportunityAuditEvent.objects.filter(opportunity=self.deal,
                                                             event_type='kick_off_started').exists())

    def test_agenda_needs_a_ready_analysis(self):
        with patch('apps.sales.kom._evaluation', return_value=(None, {})), \
                patch('apps.sales.kom._tender', return_value=None):
            response = self.api.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('analysis', response.data)
        with patch('apps.sales.kom._evaluation', return_value=(None, {})):   # the proposal's analysis is enough
            draft = self.start()
        self.assertEqual(draft['registers']['requirements']['items'][0]['id'], 'TR-2')

    def test_start_seeds_the_registers_questions_and_suggested_actions(self):
        draft = self.start()
        self.assertEqual([row['name'] for row in draft['registers']['disciplines']], ['Process', 'Mechanical'])
        self.assertEqual([row['question'] for row in draft['clarifications']],
                         ['Please confirm the number of compressor trains to be studied.',
                          'Confirm the completion period.'])
        self.assertEqual(draft['compliance'], {})
        submit = next(row for row in draft['actions'] if row['task'] == 'Submit the proposal')
        self.assertEqual((submit['due'], submit['owner']), ('2027-03-15', ''))
        self.assertEqual(BidKickOffMeeting.objects.get().agenda_basis['tender_job_id'], TENDER['job_id'])

    def test_team_entries_are_validated_and_survive_a_refresh(self):
        draft = self.start()
        self.assertEqual(self.patch_draft(draft, compliance={'TR-9': {'status': 'comply'}}).status_code, 400)
        self.assertEqual(self.patch_draft(draft, actions=[{'task': 'Estimate', 'due': '2027-02-30'}]).status_code, 400)
        self.assertEqual(self.patch_draft(draft, agenda_included={'scope': False}).status_code, 400)
        # The 12 components are always shown; objectives is one of them now, so it cannot be left out.
        self.assertEqual(self.patch_draft(draft, agenda_included={'objectives': False}).status_code, 400)
        questions = draft['clarifications']
        saved = self.patch_draft(
            draft, compliance={'TR-2': {'status': 'comply', 'note': 'Datasheets in scope.'}, 'TR-1': {'status': 'open'}},
            actions=[{'task': 'Process estimate', 'owner': 'Kim Lead', 'due': '2027-02-01', 'agenda_key': 'disciplines'}],
            agenda_included={'risks': False},
            clarifications=[{**questions[0], 'question': 'How many compressor trains are in scope?', 'include': False},
                            {'question': 'Is a site survey required?'}])
        self.assertEqual(saved.status_code, 200, saved.data)
        data = saved.data['draft']
        self.assertEqual(data['compliance'], {'TR-2': {'status': 'comply', 'note': 'Datasheets in scope.'}})
        self.assertEqual(data['actions'][0]['owner'], 'Kim Lead')
        self.assertEqual([(row['origin'], row['include']) for row in data['clarifications']],
                         [('tender', False), ('team', True)])
        refreshed = self.api.post(f"{self.url}{data['id']}/refresh-agenda/", {'row_version': data['row_version']},
                                  format='json')
        self.assertEqual(refreshed.status_code, 200, refreshed.data)
        data = refreshed.data['draft']
        agenda = {item['key']: item for item in data['agenda']}
        self.assertFalse(agenda['risks']['included'])                 # the team's choice survives the refresh
        self.assertTrue(agenda['objectives']['included'])
        self.assertEqual([row['question'] for row in data['clarifications']],
                         ['How many compressor trains are in scope?', 'Is a site survey required?',
                          'Confirm the completion period.'])
        self.assertEqual(data['compliance'], {'TR-2': {'status': 'comply', 'note': 'Datasheets in scope.'}})

    def test_a_revision_of_an_earlier_agenda_version_moves_to_the_current_items(self):
        BidKickOffMeeting.objects.create(
            opportunity=self.deal, revision=1, status='approved', created_by=self.actor, approved_by=self.actor,
            agenda=[{'key': 'key_dates', 'title': 'Key dates', 'notes': 'Dates agreed.'}],
            decisions=[{'id': 'd1', 'category': 'schedule', 'text': 'Six months', 'agenda_key': 'key_dates'}])
        draft = self.start()
        self.assertEqual(draft['decisions'][0]['agenda_key'], 'schedule')
        self.assertEqual({item['key']: item for item in draft['agenda']}['schedule']['notes'], 'Dates agreed.')
        self.assertTrue(draft['actions'])   # an earlier revision without actions gets the suggestions
        self.assertEqual(self.patch_draft(draft, location='Office').status_code, 200)

    def test_a_draft_built_before_the_sections_keeps_working_and_refreshes_to_them(self):
        row = BidKickOffMeeting.objects.create(
            opportunity=self.deal, revision=1, created_by=self.actor,
            agenda=[{'key': 'overview', 'title': 'Tender overview', 'kind': 'tender', 'facts': [], 'notes': ''},
                    {'key': 'key_dates', 'title': 'Key dates', 'kind': 'tender', 'facts': [], 'notes': ''}])
        draft = self.api.get(self.url).data['draft']
        saved = self.patch_draft(draft, agenda_notes={'overview': 'Old item note'},
                                 decisions=[{'category': 'schedule', 'text': 'Six months', 'agenda_key': 'key_dates'}])
        self.assertEqual(saved.status_code, 200, saved.data)
        draft = saved.data['draft']
        self.assertEqual(draft['decisions'][0]['agenda_key'], 'schedule')
        refreshed = self.api.post(f"{self.url}{row.pk}/refresh-agenda/", {'row_version': draft['row_version']},
                                  format='json')
        self.assertEqual(refreshed.status_code, 200, refreshed.data)
        draft = refreshed.data['draft']
        self.assertEqual([item['key'] for item in draft['agenda']], list(ITEM_KEYS))
        self.assertEqual({item['key']: item for item in draft['agenda']}['basic_info']['notes'], 'Old item note')
        self.assertTrue(draft['actions'])   # suggested once, with the first registers
        self.assertTrue(draft['registers']['requirements']['items'])

    def test_presentation_is_filed_for_the_draft_and_the_approved_revision(self):
        draft = self.ready_draft()
        url = f"{self.url}{draft['id']}/presentation/"
        self.assertEqual(self.api.post(url, {'row_version': draft['row_version'] + 3}, format='json').status_code, 409)
        response = self.api.post(url, {'row_version': draft['row_version']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        deck = response.data['draft']['deck_file']
        self.assertEqual((deck['name'], deck['folder'], deck['from_status']),
                         ('Q-KOM-1-KOM-Presentation-Rev1.pptx', 'internal', 'draft'))
        self.assertEqual(response.data['draft']['row_version'], draft['row_version'] + 1)
        approved = self.approve(response.data['draft']).data['approved']
        again = self.api.post(url, {}, format='json')
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data['approved']['deck_file']['from_status'], 'approved')
        self.assertEqual(BidKickOffMeeting.objects.get(pk=approved['id']).status, 'approved')
        self.assertEqual(OpportunityAuditEvent.objects.filter(
            opportunity=self.deal, event_type='kick_off_presentation_created').count(), 2)
        second = self.start()
        self.assertEqual(self.approve(second).status_code, 200)
        self.assertEqual(self.api.post(url, {}, format='json').status_code, 409)   # revision 1 is superseded

    def test_the_presentation_rebuilds_a_stale_draft_and_keeps_the_team_entries(self):
        draft = self.ready_draft()
        saved = self.patch_draft(draft, compliance={'TR-2': {'status': 'comply', 'note': 'Checked.'}},
                                 actions=[{'task': 'Process estimate', 'owner': 'Kim Lead', 'due': '2027-02-01'}])
        self.assertEqual(saved.status_code, 200, saved.data)
        draft = saved.data['draft']
        # A draft saved by older rules: objectives switched off, registers without package quantities.
        row = BidKickOffMeeting.objects.get(pk=draft['id'])
        row.agenda = [dict(item, included=False, include_set=False) if item['key'] == 'objectives' else item
                      for item in row.agenda]
        row.registers = {key: value for key, value in row.registers.items() if key != 'package_quantities'}
        row.save(update_fields=['agenda', 'registers'])
        quantities = {'job_id': TENDER['job_id'], 'status': 'read', 'sheets': [], 'unsupported': [], 'unavailable': []}
        with patch('apps.sales.kom_quantities.package_quantities', return_value=quantities):
            response = self.api.post(f"{self.url}{draft['id']}/presentation/", {'row_version': draft['row_version']},
                                     format='json')
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['draft']
        agenda = {item['key']: item for item in data['agenda']}
        self.assertTrue(agenda['objectives']['included'])                   # rebuilt by the current rules
        self.assertEqual(data['registers']['package_quantities'], quantities)
        self.assertEqual(agenda['scope']['notes'], 'Scope split agreed.')   # the team's entries are kept
        self.assertEqual(len(data['decisions']), len(draft['decisions']))
        self.assertEqual(data['compliance'], {'TR-2': {'status': 'comply', 'note': 'Checked.'}})
        self.assertEqual(data['actions'][0]['owner'], 'Kim Lead')
        self.assertEqual(data['row_version'], draft['row_version'] + 1)
        stored = BidKickOffMeeting.objects.get(pk=draft['id'])
        self.assertEqual(stored.registers['package_quantities'], quantities)   # the deck matches the record
        # An approved revision is rendered as approved: never rebuilt.
        approved = self.approve(data).data['approved']
        frozen = BidKickOffMeeting.objects.get(pk=approved['id'])
        before = (frozen.agenda, frozen.registers)
        with patch('apps.sales.kom._agenda') as rebuild:
            self.assertEqual(self.api.post(f"{self.url}{approved['id']}/presentation/", {}, format='json')
                             .status_code, 200)
            rebuild.assert_not_called()
        frozen.refresh_from_db()
        self.assertEqual((frozen.agenda, frozen.registers), before)

    def test_edits_check_the_row_version_and_validate_decisions(self):
        draft = self.start()
        stale = dict(draft, row_version=draft['row_version'] + 5)
        self.assertEqual(self.patch_draft(stale, location='Elsewhere').status_code, 409)
        bad = self.patch_draft(draft, decisions=[{'category': 'technical_qualification', 'text': 'No reason'}])
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.patch_draft(draft, notes='x').status_code, 400)   # unknown field
        saved = self.patch_draft(draft, decisions=DECISIONS, agenda_notes={'risks': 'Gap to subcontract.'})
        self.assertEqual(saved.status_code, 200, saved.data)
        data = saved.data['draft']
        self.assertEqual(data['row_version'], draft['row_version'] + 1)
        self.assertEqual(len(data['decisions']), 4)
        self.assertTrue(all(item['id'] for item in data['decisions']))
        self.assertEqual({item['key']: item['notes'] for item in data['agenda']}['risks'], 'Gap to subcontract.')

    def test_approval_needs_meeting_details_and_the_approve_right(self):
        draft = self.start()
        refused = self.approve(draft)
        self.assertEqual(refused.status_code, 400)   # no meeting date yet
        self.assertEqual(str(refused.data['detail']), 'Before approval, record the meeting date and time.')
        draft = self.patch_draft(draft, meeting_at='2027-01-10T09:00:00').data['draft']
        deny_sales_action(self.actor, 'sales_opportunities', 'approve')
        cache.clear()
        self.assertEqual(self.approve(draft).status_code, 403)
        self.assertEqual(BidKickOffMeeting.objects.get().status, 'draft')

    def test_attendees_are_optional_and_a_new_revision_keeps_the_location(self):
        draft = self.patch_draft(self.start(), meeting_at='2027-01-10T09:00:00', location='Dubai office').data['draft']
        response = self.approve(draft)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['approved']['attendees'], [])
        self.assertEqual(self.start()['location'], 'Dubai office')

    def test_approval_issues_minutes_freezes_the_revision_and_supersedes_the_previous(self):
        first = self.approve(self.ready_draft())
        self.assertEqual(first.status_code, 200, first.data)
        approved = first.data['approved']
        self.assertEqual((approved['status'], approved['revision'], approved['approved_by']), ('approved', 1, 'Kim Lead'))
        self.assertEqual(approved['minutes_file']['name'], 'Q-KOM-1-KOM-Minutes-Rev1.pdf')
        self.assertEqual(approved['minutes_file']['folder'], 'internal')
        self.assertIsNone(first.data['draft'])
        row = BidKickOffMeeting.objects.get()
        row.location = 'Changed'
        with self.assertRaises(ValueError):
            row.save()
        # A new revision copies the approved content; approving it supersedes revision 1.
        second = self.start()
        self.assertEqual(second['revision'], 2)
        self.assertEqual(len(second['decisions']), 4)
        self.assertEqual({item['key']: item['notes'] for item in second['agenda']}['scope'], 'Scope split agreed.')
        response = self.approve(second)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(dict(BidKickOffMeeting.objects.values_list('revision', 'status')),
                         {1: 'superseded', 2: 'approved'})
        self.assertEqual(OpportunityAuditEvent.objects.filter(opportunity=self.deal,
                                                              event_type='kick_off_approved').count(), 2)

    def test_proposal_reads_only_the_approved_decisions(self):
        self.assertEqual(kom_excerpts(self.quote)[2], 'KOM_NOT_HELD')
        draft = self.ready_draft()
        excerpts, meta, code = kom_excerpts(self.quote)
        self.assertEqual((excerpts, meta, code), ([], None, 'KOM_NOT_APPROVED'))
        self.assertEqual(self.approve(draft).status_code, 200)
        excerpts, meta, code = kom_excerpts(self.quote)
        self.assertEqual(code, 'KOM_DECISIONS_USED')
        self.assertEqual(meta['revision'], 1)
        self.assertEqual([item['id'] for item in excerpts], ['KOM-1', 'KOM-2', 'KOM-3'])   # 'other' is not used
        self.assertEqual(excerpts[0]['categories'], ['qualification', 'technical'])
        self.assertEqual((excerpts[0]['kom_table'], excerpts[1]['kom_table'], excerpts[2]['kom_table']),
                         ('technical', 'commercial', ''))
        self.assertFalse(any(item['requirement'] for item in excerpts))


@override_settings(ROOT_URLCONF=__name__, SALES_EMAIL_AI_ENABLED=False)
class MinutesPdfTests(KomFixtures, TestCase):
    def test_minutes_render_as_a_pdf_with_the_meeting_content(self):
        from django.utils import timezone
        from apps.sales import kom_pdf
        from apps.sales.kom import _decisions

        row = sample_row(self)
        row.decisions = _decisions(DECISIONS)
        context = kom_pdf.minutes_context(row, self.deal, approver=self.actor, approved_at=timezone.now())
        self.assertEqual(context['decisions'][0]['category_label'], 'Technical qualification')
        self.assertEqual(context['decisions'][0]['agenda_title'], 'Scope of work')
        # Not stated in this tender: the minutes keep the component and say so.
        objectives = next(item for item in context['agenda'] if item['key'] == 'objectives')
        self.assertEqual((objectives['facts'], objectives['empty_note']), ([], NOT_FOUND))
        self.assertEqual(context['compliance'], [{'label': 'Open', 'count': 2}, {'label': 'Comply', 'count': 1}])
        self.assertEqual(context['actions'][0]['owner'], 'Kim Lead')
        pdf = real_render_minutes(row, self.deal, approver=self.actor, approved_at=timezone.now())
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertGreater(len(pdf), 3000)
        import os
        target = os.environ.get('KOM_MINUTES_SAMPLE')
        if target:   # visual check: KOM_MINUTES_SAMPLE=/tmp/kom.pdf
            with open(target, 'wb') as handle:
                handle.write(pdf)

    def test_minutes_without_attendees_say_not_recorded(self):
        from django.template.loader import render_to_string
        from django.utils import timezone
        from apps.sales import kom_pdf

        row = sample_row(self)
        row.attendees = []
        html = render_to_string(kom_pdf.TEMPLATE, kom_pdf.minutes_context(row, self.deal, approver=self.actor,
                                                                          approved_at=timezone.now()))
        self.assertIn('Not recorded', html)


def sample_row(case):
    """An unsaved KOM record with tender content, team entries and decisions."""
    from django.utils import timezone
    from apps.sales.kom import _decisions

    registers = build_registers(TENDER, None)
    actions = suggested_actions(registers, '2027-03-15', 2)
    actions[0] = {**actions[0], 'owner': 'Kim Lead', 'due': '2027-02-01'}
    return BidKickOffMeeting(
        opportunity=case.deal, revision=1, created_by=case.actor, location='Abu Dhabi office', meeting_at=timezone.now(),
        attendees=[{'name': 'Kim Lead', 'role': 'Bid manager'}, {'name': 'Ali Process', 'role': 'Process lead'}],
        agenda=build_agenda(EVALUATION, SCOPE, tender=TENDER, registers=registers), registers=registers,
        compliance={'TR-2': {'status': 'comply', 'note': 'Datasheets in scope.'}},
        clarifications=merge_clarifications([], tender_questions(TENDER, EVALUATION)), actions=actions,
        decisions=_decisions(DECISIONS))


@override_settings(ROOT_URLCONF=__name__, SALES_EMAIL_AI_ENABLED=False)
class PresentationTests(KomFixtures, TestCase):
    def test_the_deck_uses_the_company_template_and_only_included_sections(self):
        import io
        import os
        from pptx import Presentation
        from apps.sales.kom_pptx import LAYOUTS, render_deck

        row = sample_row(self)
        data = render_deck(row, self.deal, quote=self.quote)
        target = os.environ.get('KOM_DECK_SAMPLE')
        if target:   # visual check: KOM_DECK_SAMPLE=/tmp/kom.pptx
            with open(target, 'wb') as handle:
                handle.write(data)
        deck = Presentation(io.BytesIO(data))
        layouts = [slide.slide_layout.name for slide in deck.slides]
        self.assertEqual((layouts[0], layouts[-1]), (LAYOUTS['cover'], LAYOUTS['end']))
        self.assertTrue(set(layouts) <= set(LAYOUTS.values()))
        titles = []
        for slide in list(deck.slides)[1:-1]:
            title = next(shape for shape in slide.placeholders if shape.placeholder_format.idx == 12)
            titles.append(title.text_frame.text)
        # The 12 KOM components first, then the four internal meeting sections.
        internal = ['Risks and concerns', 'Clarifications to raise', 'Bid preparation actions', 'KOM decisions']
        self.assertEqual([title for title in titles if title in internal], internal)
        self.assertGreater(titles.index('Risks and concerns'), titles.index('Bid schedule and milestones'))
        for removed in ('Agenda', 'Deliverables register', 'Compliance summary', 'Key mandatory requirements',
                        'Proposal qualifications and strategy'):
            self.assertNotIn(removed, titles)
        # All 12 KOM components, in the Sales order, even where the tender states nothing (objectives here).
        components = ['Basic information', 'Project introduction', 'Project background', 'Project objectives',
                      'Scope of work', 'Technical approach', 'Facilities', 'Discipline activities',
                      'Critical technical requirements', 'Engineering deliverables', 'Inputs required',
                      'Bid schedule and milestones']
        self.assertEqual([title for title in titles if title in components], components)
        text = '\n'.join(shape.text_frame.text for slide in deck.slides for shape in slide.shapes if shape.has_text_frame)
        self.assertIn('Compliance status (bid team): Open: 2; Comply: 1', text)   # merged into the requirements
        self.assertIn('Qualifications and assumptions agreed: 2 (see KOM decisions)', text)
        self.assertIn('Deliverables register (', text)                           # summarised, not a table
        tables = '\n'.join(cell.text for slide in deck.slides for shape in slide.shapes if shape.has_table
                           for row_ in shape.table.rows for cell in row_.cells)
        self.assertIn('Kim Lead', tables)                          # bid manager and action owner
        self.assertIn('Invented KOM Client', text)
        notes = '\n'.join(slide.notes_slide.notes_text_frame.text for slide in deck.slides if slide.has_notes_slide)
        self.assertIn('SOW.pdf', notes)                            # sources stay in the speaker notes
        # Theme fonts only: no font is named in the generated text (RADAI_PROPOSAL_RULES §2).
        self.assertNotIn(b'typeface', b''.join(
            part.blob for part in deck.part.package.iter_parts() if '/slides/slide' in str(part.partname)))

    def test_package_quantities_follow_the_scope_slide_in_one_table(self):
        import io
        from pptx import Presentation
        from apps.sales.kom_pptx import render_deck
        from apps.sales.kom_quantities import read_sheet

        long_title = 'INVENTED Package 3 - Typical Package for the conversion of existing invented producing wells ' \
                     'at the north pad to the new sour service requirements'
        sheet = read_sheet([[long_title, '', ''], ['DESCRIPTION', 'PACKAGE 3', ''],
                            ['', 'Demolition scope', 'Construction scope'], ['', 'Pad', 'Pad'],
                            ['Invented producer well', '2', '3'], ['TOTAL WELLS', '2', '4']],
                           ['1) Total number of Flowlines - 5 nos.'], 'Invented List.pdf', 'p. 7')
        row = sample_row(self)

        def titles_and_cells(registers):
            row.registers = registers
            deck = Presentation(io.BytesIO(render_deck(row, self.deal, quote=self.quote)))
            titles = [next(shape for shape in slide.placeholders if shape.placeholder_format.idx == 12).text_frame.text
                      for slide in list(deck.slides)[1:-1]]
            cells = [cell.text for slide in deck.slides for shape in slide.shapes if shape.has_table
                     for table_row in shape.table.rows for cell in table_row.cells]
            notes = '\n'.join(slide.notes_slide.notes_text_frame.text for slide in deck.slides if slide.has_notes_slide)
            return titles, cells, notes

        base = dict(row.registers)
        titles, cells, notes = titles_and_cells({**base, 'package_quantities': {'sheets': [sheet]}})
        scope_at = max(index for index, title in enumerate(titles) if title.startswith('Scope of work')
                       and 'quantities' not in title)
        self.assertEqual(titles[scope_at + 1], 'Scope of work – package quantities')
        self.assertIn('3: Typical Package for the conversion of existing invented producing wells at the north pad to '
                      'the new sour service requirements', cells)                     # the whole title, no '…'
        self.assertIn('Demolition scope: 2 wells\nConstruction scope: 3 wells\nTotals disagree: see Clarifications '
                      'to raise', cells)                                             # scopes never added together
        self.assertIn('To clarify: Construction scope: the listed rows add to 3 but the sheet states 4', notes)
        self.assertNotIn('package quantities', ' '.join(titles_and_cells({**base, 'package_quantities': {}})[0]))

    def test_internal_sections_without_records_are_left_out(self):
        import io
        from pptx import Presentation
        from apps.sales.kom_pptx import render_deck

        row = sample_row(self)
        row.clarifications, row.actions, row.decisions = [], [], []
        deck = Presentation(io.BytesIO(render_deck(row, self.deal, quote=self.quote)))
        titles = [next(shape for shape in slide.placeholders if shape.placeholder_format.idx == 12).text_frame.text
                  for slide in list(deck.slides)[1:-1]]
        for title in ('Clarifications to raise', 'Bid preparation actions', 'KOM decisions'):
            self.assertNotIn(title, titles)
        self.assertIn('Risks and concerns', titles)            # the tender states a risk

    def preview_url(self, draft):
        return f"{self.url}{draft['id']}/presentation-preview/"

    def test_the_filed_deck_is_previewed_as_pdf_pages_without_filing_anything(self):
        from apps.sales.models import OpportunityWorkspaceUpload

        draft = self.ready_draft()
        self.assertEqual(self.api.get(self.preview_url(draft)).status_code, 404)   # no presentation yet
        response = self.api.post(f"{self.url}{draft['id']}/presentation/", {'row_version': draft['row_version']},
                                 format='json')
        self.assertEqual(response.status_code, 200, response.data)
        uploads = OpportunityWorkspaceUpload.objects.count()
        preview = self.api.get(self.preview_url(draft))   # the real LibreOffice conversion
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview['Content-Type'], 'application/pdf')
        self.assertIn('Q-KOM-1-KOM-Presentation-Rev1.pdf', preview['Content-Disposition'])
        self.assertEqual(preview['Cache-Control'], 'no-store, private')
        pdf = b''.join(preview.streaming_content) if preview.streaming else preview.content
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertEqual(OpportunityWorkspaceUpload.objects.count(), uploads)   # nothing filed
        with patch('proposal_engine.convert.Converter.to_pdf', side_effect=AssertionError('cached')):
            self.assertEqual(self.api.get(self.preview_url(draft)).status_code, 200)   # same deck: from the cache

    def test_the_preview_needs_the_download_right_and_reports_a_failed_conversion(self):
        from proposal_engine.convert import ConversionError

        draft = self.ready_draft()
        self.api.post(f"{self.url}{draft['id']}/presentation/", {'row_version': draft['row_version']}, format='json')
        with patch('proposal_engine.convert.Converter.to_pdf', side_effect=ConversionError('broken')):
            failed = self.api.get(self.preview_url(draft))
        self.assertEqual(failed.status_code, 503)
        deny_sales_action(self.actor, 'sales_opportunities', 'export')
        cache.clear()
        self.assertEqual(self.api.get(self.preview_url(draft)).status_code, 403)

    def test_a_long_cover_title_steps_down_to_stay_above_the_details(self):
        from apps.sales.kom_pptx import _cover_size

        self.assertIsNone(_cover_size('Invented Plant Upgrade', 6.5))   # the layout's own size
        long_size = _cover_size('Three year call-off contract for the design and drafting of as-built drawing '
                                'documents in the invented complex', 6.5)
        self.assertTrue(long_size and long_size < 44)

    def test_a_missing_template_stops_the_presentation(self):
        from pathlib import Path
        from apps.sales.kom_pptx import DeckTemplateError, render_deck

        with patch('apps.sales.kom_pptx.TEMPLATE', Path('/nonexistent/kom_template.pptx')):
            with self.assertRaises(DeckTemplateError):
                render_deck(sample_row(self), self.deal)


class MinutesAreNotTenderSourcesTests(SimpleTestCase):
    def test_issued_minutes_are_outputs_not_tender_evidence(self):
        self.assertTrue(is_generated_output('internal', 'Q-KOM-1-KOM-Minutes-Rev3.pdf'))
        self.assertTrue(is_generated_output('internal', 'Q-KOM-1-KOM-Presentation-Rev2.pptx'))
        self.assertFalse(is_generated_output('internal', 'KOM presentation.pptx'))
        self.assertFalse(is_generated_output('tender', 'Q-KOM-1-KOM-Minutes-Rev3.pdf'))


FACTS = {'rft_number': '600000001', 'rft_title': 'INVENTED FEED', 'client': 'Invented', 'company': 'Rejlers'}
OPEN = {'id': 'R1', 'kind': 'tender', 'requirement': True, 'primary': True, 'categories': ['technical'],
        'source': 'SOW.pdf', 'location': 'p. 4, clause 3.2',
        'text': 'The exact number of wells for the invented package is not known at this stage of the project.'}


def kom_item(number, table, text='The Bidder assumes the client supplies survey data.'):
    return {'id': f'KOM-{number}', 'kind': 'kom', 'primary': True, 'requirement': False,
            'categories': ['qualification', table], 'source': 'Bid kick-off meeting Rev 1', 'location': '',
            'text': f'{text} ({number})', 'kom_table': table, 'reference': f'Ref {number}',
            'justification': 'Agreed at the bid kick-off meeting.'}


def qualification_part():
    cfg = copy.deepcopy(config())
    cfg['author']['mode'] = 'deterministic'
    section = next(item for item in cfg['sections'] if item['key'] == 'qs')
    return section['parts'][0], cfg


def table_rows(result):
    return [block['rows'] for block in result['blocks'] if block['type'] == 'table']


class QualificationFromKickOffTests(SimpleTestCase):
    def test_kick_off_qualifications_come_first_and_rules_fill_the_rest(self):
        part, cfg = qualification_part()
        result = qs.draft_qualification(part, [OPEN, kom_item(1, 'technical'), kom_item(2, 'commercial')], [],
                                        {**FACTS, 'project_duration_months': 6}, cfg)
        technical, commercial = table_rows(result)
        self.assertEqual(technical[0][1:], ['Ref 1', 'The Bidder assumes the client supplies survey data. (1)',
                                            'Agreed at the bid kick-off meeting.'])
        self.assertIn('number of wells', technical[1][2])            # the tender rule still applies
        self.assertEqual(commercial[0][1], 'Ref 2')
        self.assertIn('KOM-1', result['cited'])
        self.assertIn('KOM_QUALIFICATIONS_USED', [item['code'] for item in result['findings']])

    def test_the_one_page_limit_is_kept_and_overflow_is_reported(self):
        part, cfg = qualification_part()
        limit = qs._limits(part)['technical']
        pool = [kom_item(number, 'technical') for number in range(1, limit + 3)]
        result = qs.draft_qualification(part, pool, [], FACTS, cfg)
        technical, _ = table_rows(result)
        self.assertEqual(len(technical), limit)
        self.assertIn('KOM_QUALIFICATIONS_OVER_LIMIT', [item['code'] for item in result['findings']])

    def test_without_a_kick_off_the_statement_is_unchanged(self):
        part, cfg = qualification_part()
        other = {**kom_item(9, 'technical'), 'kom_table': ''}   # a win theme or assumption: not a table row
        plain = qs.draft_qualification(part, [OPEN], [], FACTS, cfg)
        with_theme = qs.draft_qualification(part, [OPEN, other], [], FACTS, cfg)
        self.assertEqual(table_rows(plain), table_rows(with_theme))
        self.assertEqual(plain['findings'], with_theme['findings'])
