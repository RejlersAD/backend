"""Routing an opportunity to the preparation workflow its request needs (synthetic data only)."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.routers import DefaultRouter
from rest_framework.test import APIClient

from apps.rbac.route_guard import secure_module_endpoints
from apps.sales.models import Client, Deal, OpportunityAuditEvent
from apps.sales.proposal_readiness import _creation_blocker
from apps.sales.request_routing import (
    change_request_type, detect_request, preparation_workflow, projection, require_technical_proposal,
    suggest_progress,
)
from apps.sales.views import DealViewSet

from .access_fixtures import deny_sales_action, grant_sales_actions

router = DefaultRouter()
router.register('deals', DealViewSet, basename='routing-deals')
urlpatterns = [path('api/v1/sales/', include(router.urls))]
secure_module_endpoints(urlpatterns)


class DetectionTests(TestCase):
    def test_requested_deliverables_decide_not_the_subject(self):
        result = detect_request(subject='RFQ 2026-01', body='Please submit your technical and commercial proposal '
                                'for the request for quotation attached.', classification='rfq')
        self.assertEqual((result['type'], result['technical_required']), ('rfq', True))
        quotation = detect_request(subject='RFQ 2026-02', body='Kindly submit your best quotation.')
        self.assertEqual((quotation['type'], quotation['technical_required']), ('rfq', False))

    def test_each_request_type_from_content(self):
        cases = {
            'eoi': 'We invite your Expression of Interest for the upcoming FEED.',
            'pqq': 'Complete the attached prequalification questionnaire.',
            'rfi': 'This is a request for information about your capabilities.',
            'itt': 'Invitation to Tender for the gas compression package.',
            'rfp': 'Request for Proposal: engineering services.',
            'rft': 'Request for Tender for the pipeline works.',
        }
        for expected, body in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(detect_request(body=body)['type'], expected)

    def test_attachment_text_counts_and_conflicts_ask_for_review(self):
        result = detect_request(subject='Enquiry', body='See attached.',
                                attachment_texts=['Prequalification questionnaire for vendors'])
        self.assertEqual((result['type'], result['needs_review']), ('pqq', False))
        mixed = detect_request(body='Expression of interest now; a request for tender follows later.')
        self.assertTrue(mixed['needs_review'])
        agreed = detect_request(body='Expression of interest now; a request for tender follows later.',
                                classification='eoi')
        self.assertEqual((agreed['type'], agreed['needs_review']), ('eoi', False))
        self.assertEqual(detect_request(subject='Hello', body='Thanks for the meeting.')['type'], '')


class WorkflowTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user(username='route-actor', email='route@example.test')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_clients')
        self.client_record = Client.objects.create(client_code='ROUTE-A', company_name='Synthetic buyer',
                                                   industry_type='other', account_manager=self.actor)

    def deal(self, kind, code='Q-102190', **extra):
        return Deal.objects.create(deal_code=code, deal_name='Synthetic package', client=self.client_record,
                                   owner=self.actor, opportunity_type=kind, **extra)

    def test_workflow_for_each_type_and_legacy_values(self):
        expected = {
            'eoi': 'eoi_letter', 'eio': 'eoi_letter', 'rft': 'proposal', 'rfp': 'proposal', 'itt': 'proposal',
            'tender': 'proposal', 'rfq': 'quotation', 'rfi': 'information_response', 'pqq': 'prequalification',
            'technical': 'proposal', '': 'unconfirmed', 'other': 'unconfirmed', 'direct_enquiry': 'unconfirmed',
        }
        for index, (kind, workflow) in enumerate(expected.items()):
            with self.subTest(kind=kind):
                self.assertEqual(preparation_workflow(self.deal(kind, code=f'Q-1021{index:02d}')), workflow)
        rfq = self.deal('rfq', code='Q-102199', custom_fields={'request_routing': {'technical_required': True}})
        self.assertEqual(preparation_workflow(rfq), 'proposal')

    def test_non_proposal_requests_cannot_start_or_build_a_proposal(self):
        go = {'stage': 'proposal', 'bid_decision': 'bid'}
        flags = {'can_create': True, 'client_visible': True, 'internal_notified': True, 'ceo_approved': True}
        for index, kind in enumerate(('eoi', 'rfi', 'pqq')):
            with self.subTest(kind=kind):
                deal = self.deal(kind, code=f'Q-10218{index}', **go)
                self.assertEqual(_creation_blocker(deal, **flags)[0], 'opportunity_type')
                with self.assertRaises(ValidationError):
                    require_technical_proposal(deal)
        rfq = self.deal('rfq', code='Q-102185', **go)
        self.assertNotEqual(_creation_blocker(rfq, **flags)[0], 'opportunity_type')  # quotation draft allowed
        with self.assertRaises(ValidationError):
            require_technical_proposal(rfq)  # but no technical proposal unless required
        require_technical_proposal(self.deal('rft', code='Q-102186', **go))

    def test_eoi_followed_by_rft_is_suggested_then_progressed_on_the_same_vf(self):
        eoi = self.deal('eoi', stage='proposal', bid_decision='bid')
        self.assertTrue(suggest_progress(eoi, {'type': 'rft', 'technical_required': True},
                                         source_email_intake_id='intake-1'))
        self.assertEqual(eoi.opportunity_type, 'eoi')  # nothing changes without a person
        self.assertEqual(projection(eoi)['progress_suggestion']['to'], 'rft')
        change_request_type(eoi, self.actor, opportunity_type='rft', reason='Client issued the RFT')
        eoi.refresh_from_db()
        self.assertEqual((eoi.deal_code, eoi.opportunity_type, preparation_workflow(eoi)),
                         ('Q-102190', 'rft', 'proposal'))
        self.assertIsNone(projection(eoi)['progress_suggestion'])
        event = OpportunityAuditEvent.objects.get(opportunity=eoi, event_type='request_type_changed')
        self.assertEqual((event.data['progressed_from_eoi'], event.data['accepted_suggestion']['to']), (True, 'rft'))
        self.assertFalse(suggest_progress(eoi, {'type': 'rft'}, source_email_intake_id='intake-2'))

    def test_eoi_to_tender_keeps_the_vf_data_and_go_and_routes_at_once(self):
        flags = {'can_create': True, 'client_visible': True, 'internal_notified': True, 'ceo_approved': True}
        expected = {'rft': 'proposal', 'rfp': 'proposal', 'itt': 'proposal', 'rfq': 'quotation'}
        for index, (kind, workflow) in enumerate(expected.items()):
            with self.subTest(kind=kind):
                decided = timezone.now()
                eoi = self.deal('eoi', code=f'Q-10217{index}', stage='proposal', bid_decision='bid',
                                bid_decision_reason='Strategic client', bid_decided_by=self.actor,
                                bid_decided_at=decided, client_reference=f'REF-{index}',
                                custom_fields={'region': 'North'})
                self.assertEqual(_creation_blocker(eoi, **flags)[0], 'opportunity_type')  # EOI: letter only
                change_request_type(eoi, self.actor, opportunity_type=kind, reason='Client issued the tender')
                eoi.refresh_from_db()
                self.assertEqual((eoi.deal_code, eoi.client_reference, eoi.stage, eoi.bid_decision,
                                  eoi.bid_decided_by_id, eoi.bid_decided_at, eoi.custom_fields['region']),
                                 (f'Q-10217{index}', f'REF-{index}', 'proposal', 'bid', self.actor.pk, decided,
                                  'North'))
                self.assertEqual(projection(eoi)['workflow'], workflow)
                self.assertNotEqual(_creation_blocker(eoi, **flags)[0], 'opportunity_type')
                event = OpportunityAuditEvent.objects.get(opportunity=eoi, event_type='request_type_changed')
                self.assertEqual((event.actor_id, event.data['from'], event.data['to'], event.data['workflow']),
                                 (self.actor.pk, 'eoi', kind, workflow))
                self.assertIsNotNone(event.occurred_at)


@override_settings(ROOT_URLCONF=__name__)
class RequestTypeAPITests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user(username='route-api', email='route-api@example.test')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_clients')
        client_record = Client.objects.create(client_code='ROUTE-B', company_name='Synthetic buyer B',
                                              industry_type='other', account_manager=self.actor)
        self.deal = Deal.objects.create(deal_code='Q-102191', deal_name='Synthetic RFQ', client=client_record,
                                        owner=self.actor, opportunity_type='rfq')
        self.api = APIClient()
        self.api.force_authenticate(self.actor)
        self.url = f'/api/v1/sales/deals/{self.deal.pk}/'

    def test_manager_marks_technical_required_and_detail_shows_the_workflow(self):
        self.assertEqual(self.api.get(self.url).data['request_routing']['workflow'], 'quotation')
        result = self.api.post(self.url + 'request-type/', {'opportunity_type': 'rfq', 'technical_required': True,
                                                             'reason': 'Client asks for a methodology'},
                               format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual((result.data['request_routing']['workflow'],
                          result.data['request_routing']['technical_required']), ('proposal', True))

    def test_edit_of_the_type_is_audited_and_invalid_or_unauthorized_changes_fail(self):
        self.assertEqual(self.api.patch(self.url, {'opportunity_type': 'rfi'}, format='json').status_code, 200)
        event = OpportunityAuditEvent.objects.get(opportunity=self.deal, event_type='request_type_changed')
        self.assertEqual((event.data['from'], event.data['to'], event.data['method']), ('rfq', 'rfi', 'edit'))
        self.assertEqual(self.api.post(self.url + 'request-type/', {'opportunity_type': 'bogus'},
                                       format='json').status_code, 400)
        deny_sales_action(self.actor, 'sales_opportunities', 'update')
        self.assertEqual(self.api.post(self.url + 'request-type/', {'opportunity_type': 'rft'},
                                       format='json').status_code, 403)

    def test_authorized_user_changes_eoi_to_rft_directly_without_a_new_decision(self):
        Deal.objects.filter(pk=self.deal.pk).update(opportunity_type='eoi', stage='proposal', bid_decision='bid')
        response = self.api.post(self.url + 'request-type/', {'opportunity_type': 'rft', 'reason': 'RFT issued'},
                                 format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['stage'], response.data['bid_decision'],
                          response.data['request_routing']['workflow']), ('proposal', 'bid', 'proposal'))
        event = OpportunityAuditEvent.objects.get(opportunity=self.deal, event_type='request_type_changed')
        self.assertEqual((event.actor_id, event.data['from'], event.data['to'], event.data['progressed_from_eoi']),
                         (self.actor.pk, 'eoi', 'rft', True))
        # The same through the normal edit form.
        response = self.api.patch(self.url, {'opportunity_type': 'rfi'}, format='json')
        self.assertEqual((response.status_code, response.data['stage'], response.data['bid_decision'],
                          response.data['request_routing']['workflow']),
                         (200, 'proposal', 'bid', 'information_response'))
        edit = OpportunityAuditEvent.objects.filter(opportunity=self.deal, event_type='request_type_changed',
                                                    data__method='edit').get()
        self.assertEqual((edit.actor_id, edit.data['from'], edit.data['to']), (self.actor.pk, 'rft', 'rfi'))

    def test_general_edit_cannot_change_or_remove_the_stored_routing(self):
        stored = {'detected_type': 'rfq', 'technical_required': False, 'evidence': ['request for quotation']}
        Deal.objects.filter(pk=self.deal.pk).update(custom_fields={'request_routing': stored, 'region': 'North'})
        forged = {'request_routing': {'detected_type': 'rft', 'technical_required': True}, 'region': 'South',
                  'package': 'B'}
        self.assertEqual(self.api.patch(self.url, {'custom_fields': forged}, format='json').status_code, 200)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.custom_fields, {'request_routing': stored, 'region': 'South', 'package': 'B'})
        self.assertEqual(self.api.patch(self.url, {'custom_fields': {'region': 'East'}},
                                        format='json').status_code, 200)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.custom_fields, {'request_routing': stored, 'region': 'East'})
        self.assertEqual(projection(self.deal)['workflow'], 'quotation')
        # A deal without routing cannot be given one through an edit.
        Deal.objects.filter(pk=self.deal.pk).update(custom_fields={})
        self.api.patch(self.url, {'custom_fields': {'request_routing': {'technical_required': True}}}, format='json')
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.custom_fields, {})
