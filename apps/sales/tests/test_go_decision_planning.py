"""DEC-TP-002 amendment (9 December 2026): Planning connected at the Go decision, linked at award."""
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.test import TestCase, override_settings

from apps.core.project_models import Project
from apps.planning_intelligence.models import PlanningAuditEvent, PlanningProject
from apps.sales.bid_preparation import GO_DECISION_ORIGIN, link_enterprise_project
from apps.sales.models import BidPreparation, OpportunityAuditEvent, QuoteTenderScope
from apps.sales.planning_setup import queue_setup
from apps.sales.workflow import record_bid_decision
from .test_bid_preparation import PreparationFixtures

DECISION_ACCESS = 'apps.sales.bid_decision_access.require_bid_decision_access'


@override_settings(ROOT_URLCONF='apps.sales.tests.test_bid_preparation')
@patch(DECISION_ACCESS, return_value='module_rbac')
class GoDecisionPlanningTests(PreparationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.deal.stage, self.deal.bid_decision = 'qualified', 'pending'
        self.deal.save(update_fields=['stage', 'bid_decision'])

    def decide(self, decision='bid', reason=''):
        with transaction.atomic():
            return record_bid_decision(self.deal, self.actor, decision, reason)

    def events(self, event_type):
        return list(OpportunityAuditEvent.objects.filter(opportunity=self.deal, event_type=event_type))

    def test_go_decision_creates_and_connects_planning_from_the_opportunity_duration(self, _):
        deal = self.decide('bid')
        self.assertEqual((deal.stage, deal.bid_decision), ('proposal', 'bid'))
        row = BidPreparation.objects.get(opportunity=self.deal)
        self.assertEqual(row.source_basis['origin'], GO_DECISION_ORIGIN)
        self.assertEqual(row.source_basis['duration_basis'], 'opportunity')
        self.assertEqual(row.planning_project.duration_months, 6)
        self.assertEqual(row.planning_project.name, 'Synthetic bid')
        self.assertIsNone(row.planning_project.enterprise_project_id)   # no enterprise Project before award
        [connected] = self.events('bid_preparation_connected')
        self.assertEqual(connected.data['mode'], GO_DECISION_ORIGIN)
        self.assertFalse(self.events('bid_preparation_auto_skipped'))

    def test_conditional_go_also_connects(self, _):
        self.decide('conditional_bid', reason='Subject to partner confirmation')
        self.assertTrue(BidPreparation.objects.filter(opportunity=self.deal).exists())

    def test_unknown_duration_defers_to_the_tender_scope_and_keeps_the_decision(self, _):
        self.deal.project_duration_months = None
        self.deal.save(update_fields=['project_duration_months'])
        deal = self.decide('bid')
        self.assertEqual(deal.bid_decision, 'bid')
        self.assertFalse(BidPreparation.objects.filter(opportunity=self.deal).exists())
        [skipped] = self.events('bid_preparation_auto_skipped')
        self.assertEqual(skipped.data, {'trigger': 'go_decision', 'reason': 'duration_unknown'})

    def test_no_go_creates_nothing(self, _):
        self.decide('no_bid', reason='Outside strategy')
        self.assertFalse(BidPreparation.objects.filter(opportunity=self.deal).exists())
        self.assertFalse(self.events('bid_preparation_auto_skipped'))

    def test_missing_planning_access_never_blocks_the_decision(self, _):
        with patch('apps.sales.bid_preparation.module_action_allowed',
                   side_effect=lambda user, module, action: module != 'planning_package'):
            deal = self.decide('bid')
        self.assertEqual(deal.bid_decision, 'bid')
        self.assertFalse(BidPreparation.objects.filter(opportunity=self.deal).exists())
        self.assertEqual(self.events('bid_preparation_auto_skipped')[0].data['reason'], 'not_permitted')

    def test_a_failure_rolls_back_only_the_connection(self, _):
        before = PlanningProject.objects.count()
        with patch('apps.sales.bid_preparation._create_project', side_effect=RuntimeError('planning down')):
            deal = self.decide('bid')
        self.deal.refresh_from_db()
        self.assertEqual((deal.bid_decision, self.deal.bid_decision), ('bid', 'bid'))
        self.assertEqual(PlanningProject.objects.count(), before)
        self.assertFalse(BidPreparation.objects.filter(opportunity=self.deal).exists())
        self.assertEqual(self.events('bid_preparation_auto_skipped')[0].data['reason'], 'failed')

    def test_an_existing_connection_is_never_replaced(self, _):
        BidPreparation.objects.create(opportunity=self.deal, planning_project=self.project, created_by=self.actor,
                                      reason='Connected by a reviewer', source_basis={'origin': 'manual'})
        self.decide('bid')
        self.assertEqual(BidPreparation.objects.get(opportunity=self.deal).planning_project, self.project)
        self.assertFalse(self.events('bid_preparation_auto_skipped'))


@override_settings(ROOT_URLCONF='apps.sales.tests.test_bid_preparation')
@patch('apps.sales.planning_setup._dispatch')
class TenderScopeAfterGoTests(PreparationFixtures, TestCase):
    def scope(self):
        return QuoteTenderScope.objects.create(quote=self.quote, version=1, scope_hash=uuid4().hex * 2,
                                               content={'schema': 'tender_scope_v1'}, created_by=self.actor)

    def connect(self, origin):
        BidPreparation.objects.create(opportunity=self.deal, planning_project=self.project, created_by=self.actor,
                                      reason='synthetic', source_basis={'origin': origin})

    def test_tender_scope_setup_adds_files_to_a_project_connected_at_go(self, _):
        self.connect(GO_DECISION_ORIGIN)
        self.assertIsNotNone(queue_setup(self.quote, self.actor, self.scope()))

    def test_a_project_connected_by_hand_is_still_left_alone(self, _):
        self.connect('manual')
        self.assertIsNone(queue_setup(self.quote, self.actor, self.scope()))


@override_settings(ROOT_URLCONF='apps.sales.tests.test_bid_preparation')
class AwardLinkTests(PreparationFixtures, TestCase):
    def enterprise(self, code='AWARD-1'):
        return Project.objects.create(code=code, name='Awarded project', owner=self.actor, client=self.customer)

    def test_award_links_the_connected_planning_project_to_the_new_enterprise_project(self):
        BidPreparation.objects.create(opportunity=self.deal, planning_project=self.project, created_by=self.actor,
                                      reason='synthetic', source_basis={'origin': GO_DECISION_ORIGIN})
        project = self.enterprise()
        with transaction.atomic():
            linked = link_enterprise_project(self.deal, project, self.actor)
        self.assertEqual(linked, self.project)
        self.project.refresh_from_db()
        self.assertEqual(self.project.enterprise_project_id, project.pk)
        self.assertTrue(PlanningAuditEvent.objects.filter(project=self.project, action='enterprise_project.linked').exists())

    def test_nothing_is_linked_without_a_connection_or_over_an_existing_link(self):
        project = self.enterprise()
        with transaction.atomic():
            self.assertIsNone(link_enterprise_project(self.deal, project, self.actor))
        BidPreparation.objects.create(opportunity=self.deal, planning_project=self.project, created_by=self.actor,
                                      reason='synthetic', source_basis={'origin': 'manual'})
        self.project.enterprise_project = self.enterprise('OTHER-1')
        self.project.save()
        with transaction.atomic():
            self.assertIsNone(link_enterprise_project(self.deal, project, self.actor))
        self.project.refresh_from_db()
        self.assertEqual(self.project.enterprise_project.code, 'OTHER-1')
