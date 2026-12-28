"""Possible-duplicate check before a VF number is issued (synthetic data only)."""

from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path
from rest_framework.routers import DefaultRouter
from rest_framework.test import APIClient

from apps.rbac.route_guard import secure_module_endpoints
from apps.sales.models import Client, Deal, OpportunityAuditEvent, OpportunityNumberSequence
from apps.sales.opportunity_duplicates import (
    OpportunityMayExist, find_possible_duplicates, normalize_reference,
)
from apps.sales.opportunity_registration import create_registered_opportunity
from apps.sales.serializers import DealCreateSerializer, DealDetailSerializer
from apps.sales.views import DealViewSet

from .access_fixtures import deny_sales_action, grant_sales_actions

router = DefaultRouter()
router.register('deals', DealViewSet, basename='dup-deals')
urlpatterns = [path('api/v1/sales/', include(router.urls))]
secure_module_endpoints(urlpatterns)


class DuplicateFixture(TestCase):
    def setUp(self):
        user = get_user_model()
        self.actor = user.objects.create_user(username='dup-actor', email='dup-actor@example.test', first_name='Dup')
        grant_sales_actions(self.actor, 'sales', 'sales_opportunities', 'sales_clients')
        self.buyer = Client.objects.create(client_code='DUP-A', company_name='Synthetic buyer A',
                                           industry_type='other', account_manager=self.actor)
        self.other_buyer = Client.objects.create(client_code='DUP-B', company_name='Synthetic buyer B',
                                                 industry_type='other', account_manager=self.actor)
        OpportunityNumberSequence.objects.create(pk=1)

    def register(self, check=None, **overrides):
        payload = {'deal_name': 'Synthetic gas plant FEED', 'client': str(self.buyer.pk), **overrides}
        context = {'actor': self.actor}
        if check is not None:
            context['duplicate_check'] = check
        serializer = DealCreateSerializer(data=payload, context=context)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer.save()


class MatchingTests(DuplicateFixture):
    def test_reference_normalization(self):
        self.assertEqual(normalize_reference('RFQ-123/2026'), normalize_reference(' rfq 123 2026 '))
        self.assertEqual(normalize_reference('RFQ_123.2026'), 'rfq1232026')
        self.assertEqual(normalize_reference('TBA'), '')
        self.assertEqual(normalize_reference(None), '')

    def test_each_kind(self):
        open_deal = self.register(client_reference='RFQ-123/2026')
        closed = self.register(client_reference='rfq 555', deal_name='Old synthetic tender')
        Deal.objects.filter(pk=closed.pk).update(stage='lost')
        other = self.register(client=str(self.other_buyer.pk), client_reference='RFQ 123 2026')
        similar = self.register(deal_name='Synthetic Gas Plant - FEED', client_reference='')

        kinds = {deal.pk: kind for kind, deal in find_possible_duplicates(
            client=self.buyer, client_reference='rfq-123-2026', deal_name='Synthetic gas plant FEED.',
        )}
        self.assertEqual(kinds[open_deal.pk], 'exact_open')
        self.assertEqual(kinds[other.pk], 'related_other_client')
        self.assertEqual(kinds[similar.pk], 'similar_name')
        self.assertNotIn(closed.pk, kinds)
        retender = find_possible_duplicates(client=self.buyer, client_reference='RFQ-555')
        self.assertEqual([(kind, deal.pk) for kind, deal in retender], [('retender_candidate', closed.pk)])

    def test_awarded_same_tender_counts_as_existing(self):
        won = self.register(client_reference='RFQ-900')
        Deal.objects.filter(pk=won.pk).update(stage='awarded')
        matches = find_possible_duplicates(client=self.buyer, client_reference='rfq900')
        self.assertEqual(matches[0][0], 'exact_open')

    def test_soft_deleted_deals_are_ignored(self):
        deal = self.register(client_reference='RFQ-321')
        Deal.objects.filter(pk=deal.pk).update(is_deleted=True)
        self.assertEqual(find_possible_duplicates(client=self.buyer, client_reference='RFQ-321',
                                                  deal_name='Synthetic gas plant FEED'), [])


class RegistrationTests(DuplicateFixture):
    def test_exact_open_needs_reason_and_consumes_no_number(self):
        first = self.register(check={}, client_reference='RFQ-123')
        self.assertEqual(first.deal_code, 'Q-102101')
        with self.assertRaises(OpportunityMayExist) as raised:
            self.register(check={'override_reason': 'short'}, client_reference='rfq 123')
        self.assertEqual([deal.pk for _, deal in raised.exception.matches], [first.pk])
        self.assertEqual(OpportunityNumberSequence.objects.get(pk=1).next_number, 102102)
        second = self.register(check={'override_reason': 'Separate package under the same RFQ'},
                               client_reference='rfq 123')
        self.assertEqual(second.deal_code, 'Q-102102')
        self.assertEqual(second.registration_audit['duplicate_override'],
                         {'reason': 'Separate package under the same RFQ', 'matched': ['Q-102101']})

    def test_other_client_and_closed_matches_do_not_block(self):
        lost = self.register(check={}, client_reference='RFQ-77')
        Deal.objects.filter(pk=lost.pk).update(stage='lost')
        self.register(check={}, client_reference='RFQ-77')
        self.register(check={}, client=str(self.other_buyer.pk), client_reference='RFQ-77')

    def test_without_check_registration_is_unchanged(self):
        # Email paths do not pass duplicate_check; they keep prevent_duplicate_tender.
        self.register(client_reference='RFQ-5')
        self.assertEqual(self.register(client_reference='RFQ-5').registration_audit, {})

    def test_retender_link_rules(self):
        old = self.register(check={}, client_reference='RFQ-42')
        bad = DealCreateSerializer(data={'deal_name': 'Re-issue', 'client': str(self.buyer.pk),
                                         'previous_opportunity': str(old.pk)}, context={'actor': self.actor})
        self.assertFalse(bad.is_valid())
        self.assertIn('previous_opportunity', bad.errors)
        Deal.objects.filter(pk=old.pk).update(stage='cancelled')
        other_client = DealCreateSerializer(data={'deal_name': 'Re-issue', 'client': str(self.other_buyer.pk),
                                                  'previous_opportunity': str(old.pk)}, context={'actor': self.actor})
        self.assertFalse(other_client.is_valid())
        new = self.register(check={}, client_reference='RFQ-42', previous_opportunity=str(old.pk))
        self.assertEqual(new.previous_opportunity_id, old.pk)
        self.assertEqual(new.registration_audit['retender_of'], old.deal_code)
        self.assertEqual(DealDetailSerializer(new).data['previous_opportunity_code'], old.deal_code)
        change = DealCreateSerializer(new, data={'previous_opportunity': None}, partial=True,
                                      context={'actor': self.actor})
        self.assertFalse(change.is_valid())

    def test_detail_lists_other_client_with_same_reference(self):
        mine = self.register(client_reference='RFQ-8080')
        theirs = self.register(client=str(self.other_buyer.pk), client_reference='rfq 8080')
        related = DealDetailSerializer(mine).data['related_opportunities']
        self.assertEqual([row['deal_code'] for row in related], [theirs.deal_code])


@override_settings(ROOT_URLCONF=__name__)
class DuplicateApiTests(DuplicateFixture):
    def setUp(self):
        super().setUp()
        self.api = APIClient()
        self.api.force_authenticate(self.actor)

    def post(self, **extra):
        return self.api.post('/api/v1/sales/deals/', {
            'registration_request_id': str(uuid4()), 'deal_name': 'Synthetic API tender',
            'client': str(self.buyer.pk), 'client_reference': 'RFQ-2026-01', **extra,
        }, format='json')

    def test_conflict_then_override_is_audited(self):
        self.assertEqual(self.post().status_code, 201)
        conflict = self.post(deal_name='Another synthetic name')
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(conflict.data['code'], 'opportunity_may_exist')
        self.assertEqual(conflict.data['matches'][0]['deal_code'], 'Q-102101')
        self.assertEqual(conflict.data['matches'][0]['kind'], 'exact_open')
        self.assertNotIn('estimated_value', conflict.data['matches'][0])
        self.assertEqual(OpportunityNumberSequence.objects.get(pk=1).next_number, 102102)

        accepted = self.post(deal_name='Another synthetic name',
                             duplicate_override_reason='Client asked for a split package')
        self.assertEqual(accepted.status_code, 201, accepted.data)
        event = OpportunityAuditEvent.objects.get(opportunity_id=accepted.data['id'], event_type='opportunity_created')
        self.assertEqual(event.data['duplicate_override']['matched'], ['Q-102101'])

    def test_possible_duplicates_endpoint(self):
        self.post()
        response = self.api.get('/api/v1/sales/deals/possible-duplicates/', {
            'client': str(self.buyer.pk), 'client_reference': 'rfq 2026 01', 'deal_name': 'x',
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(row['kind'], row['deal_code']) for row in response.data['matches']],
                         [('exact_open', 'Q-102101')])
        self.assertTrue(response.data['matches'][0]['can_open'])

    def test_possible_duplicates_requires_create_access(self):
        deny_sales_action(self.actor, 'sales_opportunities', 'create')
        response = self.api.get('/api/v1/sales/deals/possible-duplicates/', {'client_reference': 'RFQ-1'})
        self.assertEqual(response.status_code, 403)

    def test_possible_duplicates_rejects_unknown_client(self):
        response = self.api.get('/api/v1/sales/deals/possible-duplicates/', {'client': str(uuid4())})
        self.assertEqual(response.status_code, 400)
