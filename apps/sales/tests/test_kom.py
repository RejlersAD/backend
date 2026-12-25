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


class AgendaTests(SimpleTestCase):
    def test_agenda_items_keep_their_sources_and_flag_missing_facts(self):
        agenda = build_agenda(EVALUATION, SCOPE)
        self.assertEqual([item['key'] for item in agenda], list(ITEM_KEYS))
        items = {item['key']: item for item in agenda}
        self.assertIn({'text': 'Project: Invented Plant Upgrade', 'source_file': 'ITT.pdf', 'source_page': 'p. 1'},
                      items['overview']['facts'])
        self.assertIn('Scope package: Compressor station FEED', [f['text'] for f in items['scope']['facts']])
        self.assertIn('Disciplines: Process, Mechanical', [f['text'] for f in items['scope']['facts']])
        self.assertIn({'text': 'Completion period: 6 months', 'source_file': 'SOW.pdf', 'source_page': 'p. 9'},
                      items['key_dates']['facts'])
        self.assertIn('Capability gap: Provide subsea pipeline design', [f['text'] for f in items['risks']['facts']])
        self.assertEqual(items['qualification']['facts'][0]['source_page'], 'p. 5')
        self.assertEqual(items['strategy']['facts'], [])
        self.assertEqual(items['strategy']['kind'], 'discussion')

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
        self.assertEqual(items['overview']['facts'],
                         [{'text': 'Opportunity: Invented bid', 'source_file': 'Opportunity record', 'source_page': ''}])
        self.assertEqual(items['scope']['facts'], [{'text': 'The Consultant shall prepare the HAZOP report.',
                                                    'source_file': 'SOW.pdf', 'source_page': 'Page 4'}])

    def test_items_without_facts_say_so_and_notes_survive_a_refresh(self):
        agenda = build_agenda({}, None, previous=[{'key': 'risks', 'notes': 'Discussed'}, {'key': 'gone'}])
        items = {item['key']: item for item in agenda}
        self.assertEqual(items['deliverables']['facts'], [])
        self.assertEqual(items['deliverables']['empty_note'], NOT_FOUND)
        self.assertEqual(items['risks']['notes'], 'Discussed')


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


@override_settings(ROOT_URLCONF=__name__)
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
        self.assertEqual(self.api.post(self.url, {}, format='json').status_code, 409)
        self.assertTrue(OpportunityAuditEvent.objects.filter(opportunity=self.deal,
                                                             event_type='kick_off_started').exists())

    def test_agenda_needs_a_ready_analysis(self):
        with patch('apps.sales.kom._evaluation', return_value=(None, {})):
            response = self.api.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('analysis', response.data)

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
        self.assertEqual(self.approve(draft).status_code, 400)   # no meeting date or attendees yet
        draft = self.patch_draft(draft, meeting_at='2027-01-10T09:00:00',
                                 attendees=[{'name': 'Kim Lead', 'role': 'PM'}]).data['draft']
        deny_sales_action(self.actor, 'sales_opportunities', 'approve')
        cache.clear()
        self.assertEqual(self.approve(draft).status_code, 403)
        self.assertEqual(BidKickOffMeeting.objects.get().status, 'draft')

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


@override_settings(ROOT_URLCONF=__name__)
class MinutesPdfTests(KomFixtures, TestCase):
    def test_minutes_render_as_a_pdf_with_the_meeting_content(self):
        from django.utils import timezone
        from apps.sales import kom_pdf
        from apps.sales.kom import _decisions

        row = BidKickOffMeeting(opportunity=self.deal, revision=1, created_by=self.actor, location='Abu Dhabi office',
                                meeting_at=timezone.now(), attendees=[{'name': 'Kim Lead', 'role': 'Proposal manager'}],
                                agenda=build_agenda(EVALUATION, SCOPE), decisions=_decisions(DECISIONS))
        context = kom_pdf.minutes_context(row, self.deal, approver=self.actor, approved_at=timezone.now())
        self.assertEqual(context['decisions'][0]['category_label'], 'Technical qualification')
        self.assertEqual(context['decisions'][0]['agenda_title'], 'Scope of work and disciplines')
        pdf = real_render_minutes(row, self.deal, approver=self.actor, approved_at=timezone.now())
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertGreater(len(pdf), 3000)
        import os
        target = os.environ.get('KOM_MINUTES_SAMPLE')
        if target:   # visual check: KOM_MINUTES_SAMPLE=/tmp/kom.pdf
            with open(target, 'wb') as handle:
                handle.write(pdf)


class MinutesAreNotTenderSourcesTests(SimpleTestCase):
    def test_issued_minutes_are_outputs_not_tender_evidence(self):
        self.assertTrue(is_generated_output('internal', 'Q-KOM-1-KOM-Minutes-Rev3.pdf'))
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
